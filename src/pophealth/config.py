"""Environment-driven configuration."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Load the project's .env regardless of the caller's working directory
# (uvicorn, CLI, tests), then fall back to cwd-based discovery.
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Settings:
    backend: str = field(default_factory=lambda: _env("POPHEALTH_BACKEND", "duckdb"))
    duckdb_path: Path = field(
        default_factory=lambda: PROJECT_ROOT
        / _env("POPHEALTH_DUCKDB_PATH", "data/pophealth.duckdb")
    )
    model: str = field(default_factory=lambda: _env("POPHEALTH_MODEL", "claude-sonnet-5"))
    max_sql_attempts: int = 3
    row_limit: int = 1000
    # Snowflake
    sf_account: str = field(default_factory=lambda: _env("SNOWFLAKE_ACCOUNT"))
    sf_user: str = field(default_factory=lambda: _env("SNOWFLAKE_USER"))
    sf_password: str = field(default_factory=lambda: _env("SNOWFLAKE_PASSWORD"))
    sf_warehouse: str = field(default_factory=lambda: _env("SNOWFLAKE_WAREHOUSE", "COMPUTE_WH"))
    sf_database: str = field(default_factory=lambda: _env("SNOWFLAKE_DATABASE", "POPHEALTH"))
    sf_schema: str = field(default_factory=lambda: _env("SNOWFLAKE_SCHEMA", "CLINICAL"))
    sf_role: str = field(default_factory=lambda: _env("SNOWFLAKE_ROLE"))
    sf_runtime_role: str = field(default_factory=lambda: _env("SNOWFLAKE_RUNTIME_ROLE"))


def get_settings() -> Settings:
    return Settings()
