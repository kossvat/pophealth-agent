"""Pipeline tests against an in-memory DuckDB with tiny Synthea-shaped CSVs."""

import textwrap

import pytest

from pophealth.agent.schema_card import build_schema_card
from pophealth.db.connect import DuckDBBackend
from pophealth.pipeline.load import load_duckdb


@pytest.fixture
def csv_dir(tmp_path):
    (tmp_path / "patients.csv").write_text(
        textwrap.dedent(
            """\
            Id,BIRTHDATE,DEATHDATE,SSN,DRIVERS,PASSPORT,FIRST,LAST,MARITAL,RACE,ETHNICITY,GENDER,CITY,STATE
            p1,1959-03-01,,999-11-1111,S999,X999,Ann,Lee,M,white,nonhispanic,F,Boston,Massachusetts
            p2,1990-07-15,,999-22-2222,S998,X998,Bob,Kim,S,asian,nonhispanic,M,Salem,Massachusetts
            """
        )
    )
    (tmp_path / "conditions.csv").write_text(
        textwrap.dedent(
            """\
            START,STOP,PATIENT,ENCOUNTER,CODE,DESCRIPTION
            2015-01-01,,p1,e1,44054006,Diabetes mellitus type 2
            2018-05-01,2018-06-01,p2,e2,195662009,Acute viral pharyngitis
            """
        )
    )
    return tmp_path


@pytest.fixture
def backend():
    b = DuckDBBackend(path=":memory:")
    yield b
    b.close()


def test_load_creates_tables(backend, csv_dir):
    loaded = load_duckdb(backend, csv_dir)
    assert set(loaded) == {"patients", "conditions"}
    assert backend.run_query("SELECT COUNT(*) FROM patients").rows[0][0] == 2


def test_pii_columns_dropped(backend, csv_dir):
    load_duckdb(backend, csv_dir)
    cols = {c for c, _ in backend.describe_table("patients")}
    assert "SSN" not in cols
    assert "DRIVERS" not in cols
    assert "PASSPORT" not in cols
    assert "BIRTHDATE" in cols


def test_missing_tables_skipped(backend, csv_dir):
    loaded = load_duckdb(backend, csv_dir, tables=["patients", "medications"])
    assert loaded == ["patients"]


def test_unknown_table_rejected(backend, csv_dir):
    with pytest.raises(ValueError, match="Unknown tables"):
        load_duckdb(backend, csv_dir, tables=["patients", "payroll"])


def test_reload_is_idempotent(backend, csv_dir):
    load_duckdb(backend, csv_dir)
    load_duckdb(backend, csv_dir)  # CREATE OR REPLACE: no duplicate-table error
    assert backend.run_query("SELECT COUNT(*) FROM patients").rows[0][0] == 2


def test_custom_duckdb_path_parent_created(tmp_path):
    from pophealth.db.connect import DuckDBBackend

    nested = tmp_path / "deep" / "nested" / "db.duckdb"
    b = DuckDBBackend(path=str(nested))
    try:
        b.execute("CREATE TABLE t (a INT)")
        assert nested.exists()
    finally:
        b.close()


def test_schema_card_reflects_db(backend, csv_dir):
    load_duckdb(backend, csv_dir)
    card = build_schema_card(backend)
    assert "patients" in card
    assert "conditions" in card
    assert "SNOMED" in card  # table hint text made it in
    assert "SSN" not in card


def test_query_result_to_dicts(backend, csv_dir):
    load_duckdb(backend, csv_dir)
    res = backend.run_query("SELECT Id, GENDER FROM patients ORDER BY Id")
    assert res.to_dicts()[0] == {"Id": "p1", "GENDER": "F"}
