"""Database backends: DuckDB for local dev, Snowflake for the real deployment.

Both expose the same minimal interface so the agent and the eval harness
do not care which engine answers the query.

Security model: agent queries run on a read-only connection (DuckDB:
read_only=True plus enable_external_access=false so file readers and ATTACH
are dead even if the SQL guard were bypassed; Snowflake: a dedicated
read-only role). The loader uses a separate writable connection.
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
    query_errors: tuple[type[Exception], ...]

    def run_query(self, sql: str) -> QueryResult: ...

    def execute(self, sql: str) -> None: ...

    def list_tables(self) -> list[str]: ...

    def describe_table(self, table: str) -> list[tuple[str, str]]:
        """Return (column_name, type) pairs."""
        ...

    def close(self) -> None: ...


class DuckDBBackend:
    dialect = "duckdb"

    def __init__(
        self,
        path: str | None = None,
        settings: Settings | None = None,
        read_only: bool = False,
    ):
        import duckdb

        settings = settings or get_settings()
        db_path = path or str(settings.duckdb_path)
        if db_path != ":memory:":
            from pathlib import Path

            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        config = {}
        if read_only:
            # Second defense layer behind the SQL guard: no filesystem/network
            # access and no extension loading on the query connection.
            config = {
                "enable_external_access": "false",
                "autoinstall_known_extensions": "false",
                "autoload_known_extensions": "false",
            }
        self._conn = duckdb.connect(db_path, read_only=read_only, config=config)
        self.query_errors: tuple[type[Exception], ...] = (duckdb.Error,)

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


def resolve_snowflake_role(s: Settings, read_only: bool) -> str:
    """Fail closed: a read-only session must have an explicit read-only role.

    Falling back to the loader (or account default) role would silently hand
    the untrusted-SQL session write privileges.
    """
    if read_only:
        if not s.sf_runtime_role:
            raise ValueError(
                "SNOWFLAKE_RUNTIME_ROLE is not set. The agent runtime requires an "
                "explicit read-only role; refusing to fall back to the loader role."
            )
        return s.sf_runtime_role
    if not s.sf_role:
        raise ValueError("SNOWFLAKE_ROLE is not set for the loader connection.")
    return s.sf_role


class SnowflakeBackend:
    dialect = "snowflake"

    def __init__(self, settings: Settings | None = None, read_only: bool = False):
        import snowflake.connector
        from snowflake.connector import errors as sf_errors

        s = settings or get_settings()
        role = resolve_snowflake_role(s, read_only)
        self._conn = snowflake.connector.connect(
            account=s.sf_account,
            user=s.sf_user,
            password=s.sf_password,
            warehouse=s.sf_warehouse,
            database=s.sf_database,
            schema=s.sf_schema,
            role=role,
            session_parameters={"STATEMENT_TIMEOUT_IN_SECONDS": 60},
        )
        self.query_errors: tuple[type[Exception], ...] = (sf_errors.ProgrammingError,)

    def run_query(self, sql: str, params: tuple | None = None) -> QueryResult:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            columns = [d[0] for d in cur.description]
            return QueryResult(columns=columns, rows=cur.fetchall())

    def execute(self, sql: str) -> None:
        with self._conn.cursor() as cur:
            cur.execute(sql)

    def list_tables(self) -> list[str]:
        res = self.run_query(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = CURRENT_SCHEMA() ORDER BY table_name"
        )
        return [r[0] for r in res.rows]

    def describe_table(self, table: str) -> list[tuple[str, str]]:
        res = self.run_query(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = CURRENT_SCHEMA() AND table_name = %s "
            "ORDER BY ordinal_position",
            (table,),
        )
        return [(r[0], r[1]) for r in res.rows]

    def close(self) -> None:
        self._conn.close()


def get_backend(settings: Settings | None = None, read_only: bool = False) -> Backend:
    s = settings or get_settings()
    backend = s.backend.strip().lower()
    if backend == "snowflake":
        return SnowflakeBackend(s, read_only=read_only)
    if backend == "duckdb":
        return DuckDBBackend(settings=s, read_only=read_only)
    raise ValueError(
        f"Unsupported POPHEALTH_BACKEND: {s.backend!r} (expected 'duckdb' or 'snowflake')"
    )
