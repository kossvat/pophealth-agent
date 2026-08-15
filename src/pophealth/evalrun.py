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
import math
import statistics
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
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


def _normalize_value(value) -> tuple:
    """Type-aware normalization: numbers compare as numbers (with float-noise
    quantization), text as text, NULL as NULL. int 1 != str '1'."""
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and math.isnan(value):
            return ("nan",)
        try:
            d = Decimal(str(value)).quantize(Decimal("1e-9"))
        except InvalidOperation:  # infinities
            return ("inf", str(value))
        return ("num", d.normalize())
    return ("str", str(value))


def _norm_row(row: tuple) -> tuple:
    return tuple(_normalize_value(v) for v in row)


def _compare(match: str, agent_rows: list[tuple], truth_rows: list[tuple]) -> tuple[bool, str]:
    if match == "rowcount":
        ok = len(agent_rows) == len(truth_rows)
        return ok, "" if ok else f"rowcount {len(agent_rows)} != {len(truth_rows)}"
    if match == "scalar":
        if len(agent_rows) != 1 or len(agent_rows[0]) != 1:
            return False, (
                f"expected exactly one row with one column, got "
                f"{len(agent_rows)} rows x {len(agent_rows[0]) if agent_rows else 0} cols"
            )
        if len(truth_rows) != 1 or len(truth_rows[0]) != 1:
            return False, "ground truth is not a 1x1 result; fix the eval case"
        a = _normalize_value(agent_rows[0][0])
        t = _normalize_value(truth_rows[0][0])
        ok = a == t
        return ok, "" if ok else f"scalar {agent_rows[0][0]!r} != {truth_rows[0][0]!r}"
    if match == "set":
        a = Counter(_norm_row(row) for row in agent_rows)
        t = Counter(_norm_row(row) for row in truth_rows)
        ok = a == t
        return ok, (
            ""
            if ok
            else f"multiset mismatch (agent {len(agent_rows)} rows, truth {len(truth_rows)} rows)"
        )
    return False, f"unknown match mode: {match}"


def run_eval(
    questions_file: Path | None = None,
    limit: int | None = None,
    only: str | None = None,
) -> dict:
    settings = get_settings()
    cases_spec = yaml.safe_load((questions_file or DEFAULT_QUESTIONS).read_text())
    _validate_case_ids(cases_spec)
    if only:
        cases_spec = [c for c in cases_spec if c["id"] == only]
    if limit:
        cases_spec = cases_spec[:limit]

    backend = get_backend(read_only=True)
    results: list[dict] = []
    try:
        # Compute every ground truth BEFORE any paid LLM call: this validates
        # the YAML and the truth SQL for free, and a broken case aborts the run
        # before it spends money.
        truths = {}
        for case in cases_spec:
            truth = backend.run_query(case["check_sql"])
            if len(truth.rows) > settings.row_limit:
                raise ValueError(
                    f"eval case {case['id']}: ground truth returns {len(truth.rows)} rows, "
                    f"more than the agent's row cap ({settings.row_limit}); the case "
                    "cannot be passed. Tighten the question."
                )
            truths[case["id"]] = truth

        graph = build_graph(backend)
        aborted: Exception | None = None
        for case in cases_spec:
            try:
                state = ask(graph, case["question"], thread_id=f"eval-{case['id']}")
            except Exception as e:
                # Fail the case, but abort on infrastructure errors: every
                # remaining paid call would fail the same way. Partial results
                # are still written below before the exception propagates.
                state = {"error": f"agent exception: {e}", "attempts": 0}
                fatal = getattr(e, "status_code", None) in (401, 403, 429)
                if fatal or "authentication" in str(e).lower():
                    results.append(_case_result(case, state, False, str(e)))
                    aborted = e
                    break
            reason = ""
            if state.get("error") or not state.get("sql"):
                ok, reason = False, state.get("error") or "no sql produced"
            else:
                ok, reason = _compare(
                    case.get("match", "scalar"), state.get("rows", []), truths[case["id"]].rows
                )
            results.append(_case_result(case, state, ok, reason))
    finally:
        backend.close()

    if not results:
        raise RuntimeError("No eval cases matched the filters")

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
    tmp_path = out_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps({"summary": summary, "cases": results}, indent=2))
    tmp_path.rename(out_path)
    if aborted is not None:
        raise aborted
    return {"summary": summary, "cases": results}


def _validate_case_ids(cases: list[dict]) -> None:
    seen: set[str] = set()
    for case in cases:
        cid = case.get("id")
        if not cid:
            raise ValueError("Every eval case needs a non-empty id")
        if cid in seen:
            raise ValueError(f"Duplicate eval case id: {cid}")
        seen.add(cid)


def _case_result(case: dict, state: dict, ok: bool, reason: str) -> dict:
    return {
        "id": case["id"],
        "ok": ok,
        "reason": reason,
        "sql": state.get("sql", ""),
        "latency_s": state.get("latency_s", 0.0),
        "attempts": state.get("attempts", 0),
        "input_tokens": state.get("input_tokens", 0),
        "output_tokens": state.get("output_tokens", 0),
    }
