"""SQL safety guards. Deterministic, no LLM involved.

The generated SQL is executed against a database, so we treat the LLM as an
untrusted SQL author. Defense layers implemented here (the database layer adds
read-only connections and disabled external access on top):

1. Single statement, SELECT/set-operation root only.
2. Reject side-effecting node classes (DDL/DML, ATTACH, COPY, SET, PRAGMA,
   INSTALL, SELECT INTO, ...).
3. Table allowlist: every FROM source must be a plain, unqualified table from
   the clinical allowlist or a CTE defined in the query. Table functions
   (read_csv, read_text, glob, ...) and cross-database references are rejected.
4. Function blocklist for known side-effecting or environment-reading calls.
5. Row limit: kept only when it is a plain integer within the cap, otherwise
   the whole query is wrapped in an absolute outer LIMIT (this also neutralizes
   LIMIT ... PERCENT and WITH TIES).
6. The serialized output is reparsed and revalidated, so serialization
   surprises (e.g. INTO becoming CREATE TABLE AS) cannot slip through.
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

_FORBIDDEN_NAMES = [
    "Insert",
    "Update",
    "Delete",
    "Drop",
    "Create",
    "Alter",
    "Merge",
    "Grant",
    "Command",
    "TruncateTable",
    "Into",
    "Attach",
    "Detach",
    "Copy",
    "Set",
    "Pragma",
    "Use",
    "Install",
    "Analyze",
    "Call",
    "Transaction",
    "Commit",
    "Rollback",
]
# Built with getattr so a sqlglot upgrade that renames a class fails safe(ish)
# instead of crashing import; revalidation still guards the serialized SQL.
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = tuple(
    cls for name in _FORBIDDEN_NAMES if (cls := getattr(exp, name, None)) is not None
)

FORBIDDEN_FUNCTIONS = {
    # side effects / environment
    "nextval",
    "currval",
    "checkpoint",
    "force_checkpoint",
    "enable_logging",
    "disable_logging",
    "write_log",
    "sleep",
    "sleep_ms",
    "getenv",
    "current_setting",
    "set_config",
    "pg_sleep",
    "system$wait",
    # file/external readers (also blocked as table sources; belt and braces)
    "read_text",
    "read_blob",
    "read_csv",
    "read_csv_auto",
    "read_json",
    "read_json_auto",
    "read_json_objects",
    "read_ndjson",
    "read_ndjson_auto",
    "read_parquet",
    "parquet_scan",
    "glob",
    "sniff_csv",
    "duckdb_settings",
    "duckdb_secrets",
    "which_secret",
    "query_table",
    "query",
}

_SET_OP_TYPES: tuple[type[exp.Expression], ...] = tuple(
    cls
    for name in ("SetOperation", "Union", "Intersect", "Except")
    if (cls := getattr(exp, name, None)) is not None
)


@dataclass
class GuardResult:
    ok: bool
    sql: str
    error: str | None = None


def validate_sql(
    sql: str,
    dialect: str,
    row_limit: int = 1000,
    allowed_tables: set[str] | None = None,
) -> GuardResult:
    """Validate and normalize generated SQL. Returns rewritten SQL with a LIMIT."""
    try:
        return _validate_sql_inner(sql, dialect, row_limit, allowed_tables)
    except RecursionError:
        # Parse/serialize of a pathologically deep query: fail closed.
        return GuardResult(ok=False, sql=sql, error="Query is too deeply nested")


def _validate_sql_inner(
    sql: str,
    dialect: str,
    row_limit: int,
    allowed_tables: set[str] | None,
) -> GuardResult:
    checked = _parse_and_check(sql, dialect, allowed_tables)
    if isinstance(checked, GuardResult):
        return checked

    limited = _ensure_limit(checked, row_limit)
    final_sql = limited.sql(dialect=dialect)

    # Revalidate what we will actually execute.
    rechecked = _parse_and_check(final_sql, dialect, allowed_tables)
    if isinstance(rechecked, GuardResult):
        return GuardResult(
            ok=False, sql=final_sql, error=f"Rewritten SQL failed revalidation: {rechecked.error}"
        )
    return GuardResult(ok=True, sql=final_sql)


def _parse_and_check(
    sql: str, dialect: str, allowed_tables: set[str] | None
) -> exp.Expression | GuardResult:
    """Return the root expression, or a failed GuardResult."""
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.ParseError as e:
        return GuardResult(ok=False, sql=sql, error=f"SQL parse error: {e}")

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        return GuardResult(
            ok=False, sql=sql, error=f"Expected exactly one statement, got {len(statements)}"
        )

    root = statements[0]
    while isinstance(root, (exp.Paren, exp.Subquery)):
        inner = root.unnest()
        if inner is root:
            break
        root = inner
    if not isinstance(root, (exp.Select, *_SET_OP_TYPES)):
        return GuardResult(ok=False, sql=sql, error="Only SELECT queries are allowed")

    err = _check_scoped(root, allowed_tables, dialect)
    if err:
        return GuardResult(ok=False, sql=sql, error=err)
    return root


def _check_scoped(
    root: exp.Expression, allowed_tables: set[str] | None, dialect: str
) -> str | None:
    """Iterative walk with lexical CTE scoping (explicit stack: deep but
    parseable expression trees must fail a check, not blow the call stack).

    A CTE alias is visible only after its own definition, or inside it when
    the WITH is RECURSIVE (on Snowflake the keyword is optional, so there a
    CTE may always reference itself). This blocks the shadowing exploit where
    `WITH payroll AS (SELECT * FROM payroll) ...` resolves the inner reference
    to a physical table outside the allowlist.

    Scope keys use dialect identifier normalization, NOT blanket lowercasing:
    on Snowflake, quoted identifiers are case-sensitive, so `WITH "payroll"`
    and physical `PAYROLL` must never be conflated. DuckDB matches all
    identifiers case-insensitively, so keys are casefolded there.
    """
    dialect_obj = Dialect.get_or_raise(dialect)
    case_sensitive = dialect == "snowflake"

    def ident_key(ident: exp.Identifier) -> str:
        name = dialect_obj.normalize_identifier(ident.copy()).name
        return name if case_sensitive else name.lower()

    def name_key(name: str) -> str:
        # Allowlist entries and bare alias strings are treated as unquoted names.
        return ident_key(exp.to_identifier(name, quoted=False))

    allowed = (
        {name_key(t) for t in allowed_tables} if allowed_tables is not None else None
    )
    self_ref_ok_without_keyword = case_sensitive
    stack: list[tuple[exp.Expression, frozenset[str]]] = [(root, frozenset())]
    while stack:
        node, visible = stack.pop()
        if isinstance(node, FORBIDDEN_NODES):
            return f"Forbidden operation: {type(node).__name__}"
        if isinstance(node, exp.Lateral):
            inner = node.this
            if not isinstance(inner, (exp.Select, exp.Subquery, *_SET_OP_TYPES)):
                # LATERAL over a function (query_table & co) sidesteps Table checks
                return f"LATERAL over a non-subquery is not allowed: {node.sql()}"
        if isinstance(node, exp.Table):
            err = _check_table(node, allowed, visible, ident_key)
            if err:
                return err
        if isinstance(node, (exp.Func, exp.Anonymous)):
            name = (node.name or "").lower()
            if name in FORBIDDEN_FUNCTIONS:
                return f"Forbidden function: {name}"

        local = set(visible)
        # sqlglot arg key is "with" in some versions and "with_" in others
        with_node = node.args.get("with") or node.args.get("with_")
        if with_node is not None:
            allow_self = bool(with_node.args.get("recursive")) or self_ref_ok_without_keyword
            for cte in with_node.expressions:
                alias_node = cte.args.get("alias")
                alias_ident = getattr(alias_node, "this", None)
                if isinstance(alias_ident, exp.Identifier):
                    alias = ident_key(alias_ident)
                else:
                    alias = name_key(cte.alias_or_name)
                inner_visible = frozenset(local | {alias}) if allow_self else frozenset(local)
                stack.append((cte.this, inner_visible))
                local.add(alias)

        scoped = frozenset(local)
        for key, child in node.args.items():
            if key in ("with", "with_"):
                continue
            if isinstance(child, exp.Expression):
                stack.append((child, scoped))
            elif isinstance(child, list):
                for item in child:
                    if isinstance(item, exp.Expression):
                        stack.append((item, scoped))
    return None


def _check_table(
    node: exp.Table,
    allowed: set[str] | None,
    cte_names: frozenset[str],
    ident_key,
) -> str | None:
    if node.args.get("db") or node.args.get("catalog"):
        return f"Qualified table reference not allowed: {node.sql()}"
    if not isinstance(node.this, exp.Identifier):
        # read_csv(...), stages, quoted-path shorthand, etc.
        return f"Only plain table references are allowed, got: {node.sql()}"
    name = ident_key(node.this)
    if name in cte_names:
        return None
    if allowed is not None and name not in allowed:
        return f"Table not in allowlist: {node.name}"
    return None


def _ensure_limit(root: exp.Expression, row_limit: int) -> exp.Expression:
    """Keep a plain integer LIMIT within the cap; otherwise wrap in an outer LIMIT."""
    limit_node = root.args.get("limit")
    if limit_node is not None and _is_plain_int_limit(limit_node, row_limit):
        return root
    if limit_node is None:
        fetch = root.args.get("fetch")
        if fetch is not None and not _is_plain_int_limit(fetch, row_limit):
            return _wrap_with_limit(root, row_limit)
        if fetch is not None:
            return root
        try:
            return root.limit(row_limit)
        except AttributeError:
            return _wrap_with_limit(root, row_limit)
    return _wrap_with_limit(root, row_limit)


def _is_plain_int_limit(node: exp.Expression, row_limit: int) -> bool:
    # Any extra modifiers (PERCENT, WITH TIES, expressions) fail this check
    # and force the absolute outer wrap.
    for key, value in node.args.items():
        if key in ("this", "expression"):
            continue
        if value:
            return False
    expression = node.args.get("expression") or node.args.get("this")
    if not isinstance(expression, exp.Literal) or not expression.is_int:
        return False
    try:
        return int(expression.this) <= row_limit
    except (TypeError, ValueError):
        return False


def _wrap_with_limit(root: exp.Expression, row_limit: int) -> exp.Expression:
    return exp.select("*").from_(root.subquery("_pophealth_capped")).limit(row_limit)
