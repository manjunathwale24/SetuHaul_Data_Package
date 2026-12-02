"""Database helpers for SetuHaul (SQLite local + Aurora Serverless v2 PostgreSQL)."""

from db.adapter import (
    AuroraDataApiConnectionWrapper,
    DB_INTEGRITY_ERRORS,
    DB_OPERATIONAL_ERRORS,
    PostgresConnectionWrapper,
    is_postgres_dsn,
    open_database,
    resolve_database_target,
    seed_postgres_if_empty,
    translate_sqlite_to_postgres,
)

__all__ = [
    "AuroraDataApiConnectionWrapper",
    "DB_INTEGRITY_ERRORS",
    "DB_OPERATIONAL_ERRORS",
    "PostgresConnectionWrapper",
    "is_postgres_dsn",
    "open_database",
    "resolve_database_target",
    "seed_postgres_if_empty",
    "translate_sqlite_to_postgres",
]
