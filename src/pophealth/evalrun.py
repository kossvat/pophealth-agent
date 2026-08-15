"""Text-to-SQL eval harness.

Each case in eval/questions.yaml has:
  id: short slug
  question: natural language question
  check_sql: ground-truth SQL whose result must match the agent's result
  match: how to compare (scalar | set | rowcount)

Comparison happens between the agent's executed result and the ground-truth
result, both computed by the database, so grading is deterministic: no
LLM-as-judge for correctness.
"""

from __future__ import annotations

import json
import statistics
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pophealth.agent.graph import ask, build_graph
from pophealth.config import PROJECT_ROOT, get_settings
from pophealth.db.connect import get_backend

DEFAULT_QUESTIONS = PROJECT_ROOT / "eval" / "questions.yaml"
RESULTS_DIR = PROJECT_ROOT / "eval" / "results"

# claude-sonnet-5 API pricing per million tokens (update if the price sheet changes)
PRICE_IN_PER_MTOK = 3.00
PRICE_OUT_PER_MTOK = 15.00


def _normalize_scalar(value) -> str:
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)


def _compare(match: str, agent_rows: list[tuple], truth_rows: list[tuple]) -> tuple[bool, str]:
    if match == "rowcount":
        ok = len(agent_rows) == len(truth_rows)
        return ok, "" if ok else f"rowcount {len(agent_rows)} != {len(truth_rows)}"
    if match == "scalar":
        if not agent_rows or not agent_rows[0]:
            return False, "agent returned no rows"
        if not truth_rows or not truth_rows[0]:
            return False, "ground truth returned no rows"
        a = _normalize_scalar(agent_rows[0][0])
        t = _normalize_scalar(truth_rows[0][0])
        ok = a == t
        return ok, "" if ok else f"scalar {a} != {t}"
    if match == "set":
        a = {tuple(_normalize_scalar(v) for v in row) for row in agent_rows}
        t = {tuple(_normalize_scalar(v) for v in row) for row in truth_rows}
        ok = a == t
        return ok, "" if ok else f"set mismatch (agent {len(a)} rows, truth {len(t)} rows)"
    return False, f"unknown match mode: {match}"


def run_eval(
    questions_file: Path | None = None,
    limit: int | None = None,
    only: str | None = None,
) -> dict:
    settings = get_settings()
    cases_spec = yaml.safe_load((questions_file or DEFAULT_QUESTIONS).read_text())
    if only:
        cases_spec = [c for c in cases_spec if c["id"] == only]
    if limit:
        cases_spec = cases_spec[:limit]

    backend = get_backend()
    results: list[dict] = []
    try:
        graph = build_graph(backend)
        for case in cases_spec:
            try:
                state = ask(graph, case["question"], thread_id=f"eval-{case['id']}")
            except Exception as e:  # one crashed case must not kill the paid run
                state = {"error": f"agent exception: {e}", "attempts": 0}
            reason = ""
            if state.get("error") or not state.get("sql"):
                ok, reason = False, state.get("error") or "no sql produced"
            else:
                truth = backend.run_query(case["check_sql"])
                ok, reason = _compare(
                    case.get("match", "scalar"), state.get("rows", []), truth.rows
                )
            results.append(
                {
                    "id": case["id"],
                    "ok": ok,
                    "reason": reason,
                    "sql": state.get("sql", ""),
                    "latency_s": state.get("latency_s", 0.0),
                    "attempts": state.get("attempts", 0),
                    "input_tokens": state.get("input_tokens", 0),
                    "output_tokens": state.get("output_tokens", 0),
                }
            )
    finally:
        backend.close()

    tin = sum(r["input_tokens"] for r in results)
    tout = sum(r["output_tokens"] for r in results)
    summary = {
        "total": len(results),
        "passed": sum(1 for r in results if r["ok"]),
        "accuracy": (sum(1 for r in results if r["ok"]) / len(results)) if results else 0.0,
        "median_latency_s": statistics.median(r["latency_s"] for r in results) if results else 0.0,
        "input_tokens": tin,
        "output_tokens": tout,
        "est_cost_usd": tin / 1e6 * PRICE_IN_PER_MTOK + tout / 1e6 * PRICE_OUT_PER_MTOK,
        "model": settings.model,
        "backend": settings.backend,
        "ran_at": datetime.now(UTC).isoformat(),
    }
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS_DIR / f"eval-{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
    out_path.write_text(json.dumps({"summary": summary, "cases": results}, indent=2))
    return {"summary": summary, "cases": results}
