"""Load Synthea CSV output into the analytics backend.

DuckDB path: single atomic CREATE OR REPLACE TABLE ... AS SELECT with PII
columns excluded in the SELECT itself, so identifiers never exist in the table
even transiently.

Snowflake path: PII is stripped from the CSV before upload, files go to a
session-temporary stage (dropped automatically on disconnect), schema is
inferred with IGNORE_CASE, data lands in a staging table and is swapped in
atomically.

PII hygiene: Synthea data is synthetic, but we still treat direct identifiers
(SSN, DRIVERS, PASSPORT) as if they were real: they never reach the warehouse.
"""

from __future__ import annotations

import csv
import tempfile
from pathlib import Path

from pophealth.db.connect import Backend, DuckDBBackend, SnowflakeBackend

# Core clinical tables worth loading for analytics. Synthea emits more
# (claims, payer_transitions, supplies); add them when a question needs them.
# This list is also the agent-facing allowlist: schema card and SQL guard
# only expose these tables.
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


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _resolve_tables(tables: list[str] | None) -> list[str]:
    if tables is None:
        return TABLES
    unknown = set(tables) - set(TABLES)
    if unknown:
        raise ValueError(f"Unknown tables requested: {sorted(unknown)}; allowed: {TABLES}")
    return tables


def _csv_path(csv_dir: Path, table: str) -> Path | None:
    path = (csv_dir / f"{table}.csv").resolve()
    if path.parent != csv_dir.resolve():
        raise ValueError(f"CSV path escapes csv_dir: {path}")
    return path if path.exists() else None


def load_duckdb(
    backend: DuckDBBackend, csv_dir: Path, tables: list[str] | None = None
) -> list[str]:
    loaded = []
    for table in _resolve_tables(tables):
        csv_path = _csv_path(csv_dir, table)
        if csv_path is None:
            continue
        path_sql = str(csv_path).replace("'", "''")
        described = backend.run_query(
            f"DESCRIBE SELECT * FROM read_csv_auto('{path_sql}', header=true)"
        )
        cols = {row[0] for row in described.rows}
        drop = sorted(PII_COLUMNS & cols)
        select = "*"
        if drop:
            select = "* EXCLUDE (" + ", ".join(quote_ident(c) for c in drop) + ")"
        backend.execute(
            f"CREATE OR REPLACE TABLE {quote_ident(table)} AS "
            f"SELECT {select} FROM read_csv_auto('{path_sql}', header=true)"
        )
        loaded.append(table)
    return loaded


def _strip_pii_csv(csv_path: Path, workdir: Path) -> Path:
    """Write a copy of the CSV without PII columns; returns the sanitized path."""
    out_path = workdir / csv_path.name
    with csv_path.open(newline="") as src, out_path.open("w", newline="") as dst:
        reader = csv.reader(src)
        writer = csv.writer(dst)
        header = next(reader)
        keep = [i for i, name in enumerate(header) if name.upper() not in PII_COLUMNS]
        writer.writerow([header[i] for i in keep])
        for row in reader:
            writer.writerow([row[i] for i in keep])
    return out_path


def load_snowflake(
    backend: SnowflakeBackend, csv_dir: Path, tables: list[str] | None = None
) -> list[str]:
    # OR REPLACE + TEMPORARY: the definition can never be stale from a previous
    # loader version, and it disappears with the session.
    backend.execute(
        "CREATE OR REPLACE TEMPORARY FILE FORMAT synthea_csv TYPE = CSV PARSE_HEADER = TRUE "
        "FIELD_OPTIONALLY_ENCLOSED_BY = '\"'"
    )
    # Temporary stage: exists only for this session, dropped automatically,
    # so raw files never persist in the account.
    backend.execute(
        "CREATE TEMPORARY STAGE IF NOT EXISTS synthea_stage "
        "FILE_FORMAT = (FORMAT_NAME = 'synthea_csv')"
    )
    loaded = []
    with tempfile.TemporaryDirectory(prefix="pophealth_sanitized_") as tmp:
        workdir = Path(tmp)
        for table in _resolve_tables(tables):
            csv_path = _csv_path(csv_dir, table)
            if csv_path is None:
                continue
            upload = _strip_pii_csv(csv_path, workdir)
            file_uri = upload.resolve().as_posix().replace("'", "''")
            backend.execute(
                f"PUT 'file://{file_uri}' @synthea_stage AUTO_COMPRESS = TRUE OVERWRITE = TRUE"
            )
            target = table.upper()
            staging = f"_STG_{target}"
            backend.execute(
                f"CREATE OR REPLACE TABLE {quote_ident(staging)} USING TEMPLATE ("
                "SELECT ARRAY_AGG(OBJECT_CONSTRUCT(*)) FROM TABLE("
                f"INFER_SCHEMA(LOCATION => '@synthea_stage/{table}.csv.gz', "
                "FILE_FORMAT => 'synthea_csv', IGNORE_CASE => TRUE)))"
            )
            backend.execute(
                f"COPY INTO {quote_ident(staging)} FROM @synthea_stage/{table}.csv.gz "
                "FILE_FORMAT = (FORMAT_NAME = 'synthea_csv') "
                "MATCH_BY_COLUMN_NAME = CASE_INSENSITIVE"
            )
            _drop_pii(backend, staging)  # belt and braces; upload was pre-stripped
            backend.execute(
                f"CREATE TABLE IF NOT EXISTS {quote_ident(target)} LIKE {quote_ident(staging)}"
            )
            backend.execute(
                f"ALTER TABLE {quote_ident(staging)} SWAP WITH {quote_ident(target)}"
            )
            backend.execute(f"DROP TABLE IF EXISTS {quote_ident(staging)}")
            loaded.append(target)
    return loaded


def _drop_pii(backend: Backend, table: str) -> None:
    cols = {c for c, _ in backend.describe_table(table)}
    for col in sorted(PII_COLUMNS & cols):
        backend.execute(f"ALTER TABLE {quote_ident(table)} DROP COLUMN {quote_ident(col)}")


def load(backend: Backend, csv_dir: Path) -> list[str]:
    if not csv_dir.is_dir():
        raise FileNotFoundError(f"CSV directory not found: {csv_dir}")
    if isinstance(backend, SnowflakeBackend):
        loaded = load_snowflake(backend, csv_dir)
    elif isinstance(backend, DuckDBBackend):
        loaded = load_duckdb(backend, csv_dir)
    else:
        raise TypeError(f"Unsupported backend: {type(backend)!r}")
    if not loaded:
        raise FileNotFoundError(f"No Synthea CSV files found in {csv_dir}")
    return loaded
