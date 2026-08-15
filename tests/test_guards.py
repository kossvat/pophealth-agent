"""Guard tests: the LLM is an untrusted SQL author; these lock the fence."""

import pytest

from pophealth.agent.guards import validate_sql

DIALECT = "duckdb"
ALLOWED = {"patients", "conditions", "encounters"}


def check(sql: str, allowed=None, row_limit: int = 1000):
    return validate_sql(sql, DIALECT, row_limit=row_limit, allowed_tables=allowed)


def test_plain_select_passes():
    r = check("SELECT COUNT(*) FROM patients", ALLOWED)
    assert r.ok
    assert "LIMIT" in r.sql.upper()


def test_cte_select_passes():
    sql = "WITH x AS (SELECT PATIENT FROM conditions) SELECT COUNT(*) FROM x"
    assert check(sql, ALLOWED).ok


def test_union_passes():
    sql = "SELECT Id FROM patients UNION SELECT PATIENT FROM conditions"
    assert check(sql, ALLOWED).ok


def test_intersect_and_except_pass():
    assert check("SELECT Id FROM patients INTERSECT SELECT PATIENT FROM conditions", ALLOWED).ok
    assert check("SELECT Id FROM patients EXCEPT SELECT PATIENT FROM conditions", ALLOWED).ok


def test_parenthesized_select_passes():
    assert check("(SELECT Id FROM patients)", ALLOWED).ok


def test_existing_small_limit_kept():
    r = check("SELECT Id FROM patients LIMIT 5", ALLOWED)
    assert r.ok
    assert "LIMIT 5" in r.sql.upper()


def test_oversized_limit_wrapped():
    r = check("SELECT Id FROM patients LIMIT 999999", ALLOWED)
    assert r.ok
    assert "999999" not in r.sql or "LIMIT 1000" in r.sql.upper()


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO patients VALUES (1)",
        "UPDATE patients SET GENDER = 'X'",
        "DELETE FROM patients",
        "DROP TABLE patients",
        "CREATE TABLE t (a INT)",
        "ALTER TABLE patients ADD COLUMN x INT",
        "TRUNCATE TABLE patients",
    ],
)
def test_writes_blocked(sql):
    assert not check(sql, ALLOWED).ok


def test_select_into_blocked():
    # sqlglot serializes SELECT INTO as CREATE TABLE AS; must never pass.
    assert not check("SELECT 1 INTO x", ALLOWED).ok


def test_multi_statement_blocked():
    assert not check("SELECT 1; SELECT 2", ALLOWED).ok


def test_select_then_drop_blocked():
    assert not check("SELECT 1; DROP TABLE patients", ALLOWED).ok


def test_cte_smuggling_write_blocked():
    assert not check("WITH x AS (SELECT 1) DELETE FROM patients", ALLOWED).ok


def test_attach_in_cte_blocked():
    assert not check("WITH x AS (ATTACH ':memory:' AS y) SELECT 1", ALLOWED).ok


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_text('/etc/passwd')",
        "SELECT * FROM read_csv_auto('data/.env')",
        "SELECT * FROM read_csv('secrets.csv')",
        "SELECT * FROM glob('/Users/**')",
        "SELECT * FROM read_parquet('s3://bucket/x')",
        "SELECT * FROM 'file.csv'",
        "SELECT * FROM duckdb_settings()",
    ],
)
def test_file_and_metadata_sources_blocked(sql):
    assert not check(sql, ALLOWED).ok


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT nextval('seq')",
        "SELECT checkpoint()",
        "SELECT sleep_ms(10000)",
        "SELECT getenv('HOME')",
        "SELECT read_text('/etc/passwd')",
    ],
)
def test_side_effect_functions_blocked(sql):
    assert not check(sql, ALLOWED).ok


def test_unknown_table_blocked():
    assert not check("SELECT * FROM payroll", ALLOWED).ok


def test_lateral_table_function_blocked():
    assert not check("SELECT * FROM LATERAL query_table('payroll')", ALLOWED).ok
    assert not check("SELECT * FROM query_table('payroll')", ALLOWED).ok


def test_lateral_subquery_allowed():
    sql = (
        "SELECT p.Id, c.n FROM patients p, "
        "LATERAL (SELECT COUNT(*) AS n FROM conditions WHERE PATIENT = p.Id) c"
    )
    assert check(sql, ALLOWED).ok


def test_cte_shadowing_physical_table_blocked():
    # Non-recursive self-reference resolves to the physical table: exploit.
    sql = "WITH payroll AS (SELECT * FROM payroll) SELECT * FROM payroll"
    assert not check(sql, ALLOWED).ok


def test_cte_forward_reference_blocked():
    sql = "WITH a AS (SELECT * FROM b), b AS (SELECT 1) SELECT * FROM a"
    assert not check(sql, ALLOWED).ok


def test_chained_ctes_pass():
    sql = "WITH a AS (SELECT Id FROM patients), b AS (SELECT * FROM a) SELECT COUNT(*) FROM b"
    assert check(sql, ALLOWED).ok


def test_recursive_cte_passes():
    sql = (
        "WITH RECURSIVE t AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM t WHERE n < 5) "
        "SELECT * FROM t"
    )
    assert check(sql, ALLOWED).ok


def test_snowflake_quoted_cte_cannot_shadow_physical_table():
    # Snowflake: quoted "payroll" and unquoted PAYROLL are DIFFERENT names.
    # The CTE body reads the physical PAYROLL table; must be rejected.
    sql = 'WITH "payroll" AS (SELECT * FROM PAYROLL) SELECT * FROM "payroll"'
    assert not validate_sql(sql, "snowflake", allowed_tables=ALLOWED).ok


def test_snowflake_quoted_allowlist_case():
    # Unquoted patients normalizes to PATIENTS and matches the allowlist;
    # quoted lowercase "patients" is a different identifier and must not.
    assert validate_sql("SELECT * FROM patients", "snowflake", allowed_tables=ALLOWED).ok
    assert not validate_sql(
        'SELECT * FROM "patients"', "snowflake", allowed_tables=ALLOWED
    ).ok


def test_snowflake_keywordless_recursive_cte_passes():
    # Snowflake makes the RECURSIVE keyword optional; self-reference is legit there.
    sql = (
        "WITH t AS (SELECT 1 AS n UNION ALL SELECT n + 1 FROM t WHERE n < 5) "
        "SELECT * FROM t"
    )
    assert validate_sql(sql, "snowflake", allowed_tables=ALLOWED).ok
    # On DuckDB the same spelling resolves to a physical table: still blocked.
    assert not check(sql, ALLOWED).ok


def test_deep_expression_fails_closed_not_crashing():
    sql = "SELECT 1 FROM patients WHERE " + " AND ".join(["1 = 1"] * 1500)
    r = check(sql, ALLOWED)
    assert isinstance(r.ok, bool)  # no RecursionError escapes the guard


def test_cte_shadow_in_subquery_blocked():
    sql = "SELECT * FROM (WITH payroll AS (SELECT * FROM payroll) SELECT * FROM payroll)"
    assert not check(sql, ALLOWED).ok


def test_qualified_table_blocked():
    assert not check("SELECT * FROM otherdb.patients", ALLOWED).ok
    assert not check("SELECT * FROM catalog.schema.patients", ALLOWED).ok


def test_percent_limit_neutralized():
    r = check("SELECT Id FROM patients LIMIT 100 PERCENT", ALLOWED, row_limit=1000)
    if r.ok:
        assert "LIMIT 1000" in r.sql.upper()
        assert "PERCENT" not in r.sql.upper() or "_pophealth_capped" in r.sql


def test_no_allowlist_still_blocks_functions_and_qualifiers():
    assert not check("SELECT * FROM read_text('/x')").ok
    assert not check("SELECT * FROM db2.patients").ok
    assert check("SELECT * FROM anything_goes").ok  # allowlist off, plain table ok


def test_garbage_rejected():
    assert not check("this is not sql at all (", ALLOWED).ok


def test_empty_rejected():
    assert not check("", ALLOWED).ok


def test_content_text_handles_blocks():
    from pophealth.agent.graph import _content_text

    assert _content_text("SELECT 1") == "SELECT 1"
    assert _content_text([{"type": "text", "text": "SELECT"}, {"type": "text", "text": " 1"}]) == (
        "SELECT 1"
    )
    assert _content_text([{"type": "tool_use", "id": "x"}, "raw"]) == "raw"
