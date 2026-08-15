"""SQL safety guards. Deterministic, no LLM involved.

The generated SQL is executed against a database, so we treat the LLM as an
untrusted SQL author: single statement, SELECT-only, no DDL/DML, no side
effects, row limit enforced. sqlglot gives us a real AST instead of regex
guessing.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp

FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.Merge,
    exp.Grant,
    exp.Command,  # catches SET, CALL, COPY, ATTACH and other raw commands
    exp.TruncateTable,
)


@dataclass
class GuardResult:
    ok: bool
    sql: str
    error: str | None = None


def validate_sql(sql: str, dialect: str, row_limit: int = 1000) -> GuardResult:
    """Validate and normalize generated SQL. Returns rewritten SQL with a LIMIT."""
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.ParseError as e:
        return GuardResult(ok=False, sql=sql, error=f"SQL parse error: {e}")

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return GuardResult(
            ok=False, sql=sql, error=f"Expected exactly one statement, got {len(statements)}"
        )

    tree = statements[0]
    root = tree.unnest() if isinstance(tree, exp.Paren) else tree
    if not isinstance(root, (exp.Select, exp.Union)):
        return GuardResult(ok=False, sql=sql, error="Only SELECT queries are allowed")

    for node in root.walk():
        if isinstance(node, FORBIDDEN_NODES):
            return GuardResult(
                ok=False, sql=sql, error=f"Forbidden operation: {type(node).__name__}"
            )

    limited = _ensure_limit(root, row_limit)
    return GuardResult(ok=True, sql=limited.sql(dialect=dialect))


def _ensure_limit(root: exp.Select | exp.Union, row_limit: int) -> exp.Expression:
    existing = root.args.get("limit")
    if existing is not None:
        try:
            current = int(existing.expression.this)
            if current <= row_limit:
                return root
        except (TypeError, ValueError, AttributeError):
            pass
    return root.limit(row_limit)
