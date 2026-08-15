"""Database backends: DuckDB for local dev, Snowflake for the real deployment.

Both expose the same minimal interface so the agent and the eval harness
do not care which engine answers the query.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from pophealth.config import Settings, get_settings


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]

    def to_dicts(self) -> list[dict[str, Any]]:
        return [dict(zip(self.columns, row, strict=True)) for row in self.rows]


class Backend(Protocol):
    dialect: str

    def run_query(self, sql: str) -> QueryResult: ...

    def execute(self, sql: str) -> None: ...

    def list_tables(self) -> list[str]: ...

    def describe_table(self, table: str) -> list[tuple[str, str]]:
        """Return (column_name, type) pairs."""
        ...

    def close(self) -> None: ...


class DuckDBBackend:
    dialect = "duckdb"

    def __init__(self, path: str | None = None, settings: Settings | None = None):
        import duckdb

        settings = settings or get_settings()
        db_path = path or str(settings.duckdb_path)
        if db_path != ":memory:":
            settings.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = duckdb.connect(db_path)

    def run_query(self, sql: str) -> QueryResult:
        cur = self._conn.execute(sql)
        columns = [d[0] for d in cur.description]
        return QueryResult(columns=columns, rows=cur.fetchall())

    def execute(self, sql: str) -> None:
        self._conn.execute(sql)

    def list_tables(self) -> list[str]:
        res = self._conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' ORDER BY table_name"
        ).fetchall()
        return [r[0] for r in res]

    def describe_table(self, table: str) -> list[tuple[str, str]]:
        res = self._conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = ? ORDER BY ordinal_position",
            [table],
        ).fetchall()
        return [(r[0], r[1]) for r in res]

    def close(self) -> None:
        self._conn.close()


class SnowflakeBackend:
    dialect = "snowflake"

    def __init__(self, settings: Settings | None = None):
        import snowflake.connector

        s = settings or get_settings()
        self._conn = snowflake.connector.connect(
            account=s.sf_account,
            user=s.sf_user,
            password=s.sf_password,
            warehouse=s.sf_warehouse,
            database=s.sf_database,
            schema=s.sf_schema,
            role=s.sf_role,
            session_parameters={"STATEMENT_TIMEOUT_IN_SECONDS": 60},
        )
        self._schema = s.sf_schema

    def run_query(self, sql: str) -> QueryResult:
        with self._conn.cursor() as cur:
            cur.execute(sql)
            columns = [d[0] for d in cur.description]
            return QueryResult(columns=columns, rows=cur.fetchall())

    def execute(self, sql: str) -> None:
        with self._conn.cursor() as cur:
            cur.execute(sql)

    def list_tables(self) -> list[str]:
        res = self.run_query(
            "SELECT table_name FROM information_schema.tables "
            f"WHERE table_schema = '{self._schema}' ORDER BY table_name"
        )
        return [r[0] for r in res.rows]

    def describe_table(self, table: str) -> list[tuple[str, str]]:
        res = self.run_query(
            "SELECT column_name, data_type FROM information_schema.columns "
            f"WHERE table_schema = '{self._schema}' AND table_name = '{table}' "
            "ORDER BY ordinal_position"
        )
        return [(r[0], r[1]) for r in res.rows]

    def close(self) -> None:
        self._conn.close()


def get_backend(settings: Settings | None = None) -> Backend:
    s = settings or get_settings()
    if s.backend == "snowflake":
        return SnowflakeBackend(s)
    return DuckDBBackend(settings=s)
