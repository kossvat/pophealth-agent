"""Load Synthea CSV output into the analytics backend.

DuckDB path: read_csv_auto straight into tables.
Snowflake path: internal stage PUT, then CREATE TABLE ... USING TEMPLATE
(INFER_SCHEMA) and COPY INTO with MATCH_BY_COLUMN_NAME.

PII hygiene: Synthea data is synthetic, but we still drop direct identifiers
(SSN, DRIVERS, PASSPORT) at load time. Treat synthetic data with the same
discipline you would treat the real thing.
"""

from __future__ import annotations

from pathlib import Path

from pophealth.db.connect import Backend, DuckDBBackend, SnowflakeBackend

# Core clinical tables worth loading for analytics. Synthea emits more
# (claims, payer_transitions, supplies); add them when a question needs them.
TABLES = [
    "patients",
    "encounters",
    "conditions",
    "medications",
    "observations",
    "procedures",
    "immunizations",
    "allergies",
    "providers",
    "organizations",
    "payers",
]

PII_COLUMNS = {"SSN", "DRIVERS", "PASSPORT"}


def load_duckdb(
    backend: DuckDBBackend, csv_dir: Path, tables: list[str] | None = None
) -> list[str]:
    loaded = []
    for table in tables or TABLES:
        csv_path = csv_dir / f"{table}.csv"
        if not csv_path.exists():
            continue
        path_sql = str(csv_path).replace("'", "''")
        backend.execute(f'DROP TABLE IF EXISTS "{table}"')
        backend.execute(
            f"CREATE TABLE \"{table}\" AS SELECT * FROM read_csv_auto('{path_sql}', header=true)"
        )
        _drop_pii(backend, table)
        loaded.append(table)
    return loaded


def _drop_pii(backend: Backend, table: str) -> None:
    cols = {c for c, _ in backend.describe_table(table)}
    for col in PII_COLUMNS & cols:
        backend.execute(f'ALTER TABLE "{table}" DROP COLUMN "{col}"')


def load_snowflake(
    backend: SnowflakeBackend, csv_dir: Path, tables: list[str] | None = None
) -> list[str]:
    backend.execute("CREATE FILE FORMAT IF NOT EXISTS synthea_csv TYPE = CSV PARSE_HEADER = TRUE")
    backend.execute("CREATE STAGE IF NOT EXISTS synthea_stage FILE_FORMAT = synthea_csv")
    loaded = []
    for table in tables or TABLES:
        csv_path = csv_dir / f"{table}.csv"
        if not csv_path.exists():
            continue
        backend.execute(f"PUT file://{csv_path} @synthea_stage OVERWRITE = TRUE")
        backend.execute(f'DROP TABLE IF EXISTS "{table.upper()}"')
        backend.execute(
            f'CREATE TABLE "{table.upper()}" USING TEMPLATE ('
            "SELECT ARRAY_AGG(OBJECT_CONSTRUCT(*)) FROM TABLE("
            f"INFER_SCHEMA(LOCATION => '@synthea_stage/{table}.csv.gz', "
            "FILE_FORMAT => 'synthea_csv')))"
        )
        backend.execute(
            f'COPY INTO "{table.upper()}" FROM @synthea_stage/{table}.csv.gz '
            "FILE_FORMAT = synthea_csv MATCH_BY_COLUMN_NAME = CASE_INSENSITIVE"
        )
        _drop_pii(backend, table.upper())
        loaded.append(table)
    return loaded


def load(backend: Backend, csv_dir: Path) -> list[str]:
    if isinstance(backend, SnowflakeBackend):
        return load_snowflake(backend, csv_dir)
    if isinstance(backend, DuckDBBackend):
        return load_duckdb(backend, csv_dir)
    raise TypeError(f"Unsupported backend: {type(backend)!r}")
