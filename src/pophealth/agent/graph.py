"""LangGraph graph: plan, generate SQL, guard, execute, synthesize.

Flow:
    plan -> sql_gen -> guard -> execute -> answer
                 ^        |         |
                 +--------+---------+   (on guard/execution failure, retry
                                         sql_gen with the error in context,
                                         up to settings.max_sql_attempts)
"""

from __future__ import annotations

import time
from typing import Annotated, Literal, TypedDict

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from pophealth.agent import prompts
from pophealth.agent.guards import validate_sql
from pophealth.agent.schema_card import allowed_tables, build_schema_card
from pophealth.config import Settings, get_settings
from pophealth.db.connect import Backend

MAX_ERROR_CHARS = 500  # engine errors are fed back to the LLM; keep them bounded
MAX_CELL_CHARS = 200  # result cells are stringified into the answer prompt
MAX_ROWS_TEXT_CHARS = 20_000


def _keep_last(a, b):
    return b


class AgentState(TypedDict, total=False):
    question: str
    schema_card: str
    plan: str
    sql: Annotated[str, _keep_last]
    error: Annotated[str | None, _keep_last]
    attempts: Annotated[int, _keep_last]
    columns: list[str]
    rows: list[tuple]
    answer: str
    latency_s: float
    input_tokens: int
    output_tokens: int


def build_graph(backend: Backend, settings: Settings | None = None):
    settings = settings or get_settings()
    llm = ChatAnthropic(model=settings.model, max_tokens=2000)
    schema_card = build_schema_card(backend)
    table_allowlist = allowed_tables(backend)

    def _track(state: AgentState, response) -> dict:
        usage = getattr(response, "usage_metadata", None) or {}
        return {
            "input_tokens": state.get("input_tokens", 0) + usage.get("input_tokens", 0),
            "output_tokens": state.get("output_tokens", 0) + usage.get("output_tokens", 0),
        }

    def plan_node(state: AgentState) -> dict:
        response = llm.invoke(
            [
                SystemMessage(content=prompts.PLANNER_SYSTEM),
                HumanMessage(
                    content=f"Schema:\n{schema_card}\n\nQuestion: {state['question']}"
                ),
            ]
        )
        return {
            "plan": _content_text(response.content),
            "schema_card": schema_card,
            **_track(state, response),
        }

    def sql_node(state: AgentState) -> dict:
        error_context = ""
        if state.get("error"):
            error_context = prompts.ERROR_CONTEXT.format(
                sql=state.get("sql", ""), error=state["error"]
            )
        response = llm.invoke(
            [
                SystemMessage(content=prompts.SQL_SYSTEM.format(dialect=backend.dialect)),
                HumanMessage(
                    content=prompts.SQL_USER.format(
                        schema_card=schema_card,
                        plan=state.get("plan", ""),
                        question=state["question"],
                        error_context=error_context,
                    )
                ),
            ]
        )
        sql = _strip_fences(_content_text(response.content))
        return {
            "sql": sql,
            "error": None,
            "attempts": state.get("attempts", 0) + 1,
            **_track(state, response),
        }

    def guard_node(state: AgentState) -> dict:
        result = validate_sql(
            state["sql"], backend.dialect, settings.row_limit, allowed_tables=table_allowlist
        )
        if not result.ok:
            return {"error": result.error}
        return {"sql": result.sql, "error": None}

    def execute_node(state: AgentState) -> dict:
        try:
            res = backend.run_query(state["sql"])
        except backend.query_errors as e:
            # SQL-level engine errors feed the retry loop, truncated so a
            # hostile error payload cannot balloon the next prompt.
            # Infrastructure failures (auth, connection loss, bugs) propagate.
            return {"error": f"Execution error: {str(e)[:MAX_ERROR_CHARS]}"}
        return {"columns": res.columns, "rows": res.rows, "error": None}

    def answer_node(state: AgentState) -> dict:
        if state.get("error"):
            return {
                "answer": prompts.FAILURE_ANSWER.format(
                    attempts=state.get("attempts", 0), error=state["error"]
                )
            }
        shown = 50
        rows = state.get("rows", [])
        rendered = []
        budget = MAX_ROWS_TEXT_CHARS
        for row in rows[:shown]:
            cells = tuple(
                (c if len(c) <= MAX_CELL_CHARS else c[:MAX_CELL_CHARS] + "...")
                for c in (str(v) for v in row)
            )
            line = str(cells)
            if budget - len(line) < 0:
                rendered.append("... (row text budget reached)")
                break
            budget -= len(line)
            rendered.append(line)
        rows_text = "\n".join(rendered)
        response = llm.invoke(
            [
                SystemMessage(content=prompts.ANSWER_SYSTEM),
                HumanMessage(
                    content=prompts.ANSWER_USER.format(
                        question=state["question"],
                        sql=state["sql"],
                        columns=state.get("columns", []),
                        row_count=len(rows),
                        shown=min(shown, len(rows)),
                        rows=rows_text,
                    )
                ),
            ]
        )
        return {"answer": _content_text(response.content), **_track(state, response)}

    def after_guard(state: AgentState) -> Literal["execute", "sql_gen", "answer"]:
        if not state.get("error"):
            return "execute"
        if state.get("attempts", 0) >= settings.max_sql_attempts:
            return "answer"
        return "sql_gen"

    def after_execute(state: AgentState) -> Literal["answer", "sql_gen"]:
        if not state.get("error"):
            return "answer"
        if state.get("attempts", 0) >= settings.max_sql_attempts:
            return "answer"
        return "sql_gen"

    graph = StateGraph(AgentState)
    graph.add_node("plan", plan_node)
    graph.add_node("sql_gen", sql_node)
    graph.add_node("guard", guard_node)
    graph.add_node("execute", execute_node)
    graph.add_node("answer", answer_node)

    graph.add_edge(START, "plan")
    graph.add_edge("plan", "sql_gen")
    graph.add_edge("sql_gen", "guard")
    graph.add_conditional_edges("guard", after_guard)
    graph.add_conditional_edges("execute", after_execute)
    graph.add_edge("answer", END)

    return graph.compile(checkpointer=MemorySaver())


def ask(app, question: str, thread_id: str = "cli") -> AgentState:
    start = time.perf_counter()
    # Threads accumulate checkpointed state; reset every per-run field so a
    # previous question's SQL, error, rows, or token counters cannot leak in.
    fresh: AgentState = {
        "question": question,
        "plan": "",
        "sql": "",
        "error": None,
        "attempts": 0,
        "columns": [],
        "rows": [],
        "answer": "",
        "input_tokens": 0,
        "output_tokens": 0,
    }
    state: AgentState = app.invoke(
        fresh,
        config={"configurable": {"thread_id": thread_id}},
    )
    state["latency_s"] = time.perf_counter() - start
    return state


def _content_text(content) -> str:
    """LangChain message content is either a string or a list of content blocks."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "".join(parts)


def _strip_fences(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text
