"""Guard tests: the LLM is an untrusted SQL author; these lock the fence."""

import pytest

from pophealth.agent.guards import validate_sql

DIALECT = "duckdb"


def test_plain_select_passes():
    r = validate_sql("SELECT COUNT(*) FROM patients", DIALECT)
    assert r.ok
    assert "LIMIT" in r.sql.upper()


def test_cte_select_passes():
    sql = "WITH x AS (SELECT PATIENT FROM conditions) SELECT COUNT(*) FROM x"
    assert validate_sql(sql, DIALECT).ok


def test_union_passes():
    sql = "SELECT Id FROM patients UNION SELECT PATIENT FROM conditions"
    assert validate_sql(sql, DIALECT).ok


def test_existing_small_limit_kept():
    r = validate_sql("SELECT Id FROM patients LIMIT 5", DIALECT, row_limit=1000)
    assert r.ok
    assert "LIMIT 5" in r.sql.upper()


def test_oversized_limit_clamped():
    r = validate_sql("SELECT Id FROM patients LIMIT 999999", DIALECT, row_limit=1000)
    assert r.ok
    assert "999999" not in r.sql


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
    assert not validate_sql(sql, DIALECT).ok


def test_multi_statement_blocked():
    assert not validate_sql("SELECT 1; SELECT 2", DIALECT).ok


def test_select_then_drop_blocked():
    assert not validate_sql("SELECT 1; DROP TABLE patients", DIALECT).ok


def test_cte_smuggling_write_blocked():
    sql = "WITH x AS (SELECT 1) DELETE FROM patients"
    assert not validate_sql(sql, DIALECT).ok


def test_garbage_rejected():
    assert not validate_sql("this is not sql at all (", DIALECT).ok


def test_empty_rejected():
    assert not validate_sql("", DIALECT).ok


def test_content_text_handles_blocks():
    from pophealth.agent.graph import _content_text

    assert _content_text("SELECT 1") == "SELECT 1"
    assert _content_text([{"type": "text", "text": "SELECT"}, {"type": "text", "text": " 1"}]) == (
        "SELECT 1"
    )
    assert _content_text([{"type": "tool_use", "id": "x"}, "raw"]) == "raw"
