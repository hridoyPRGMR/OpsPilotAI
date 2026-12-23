"""Database dialects. ``create_dialect`` is the only place that knows which ones exist."""

from opspilot_ai_engine.dialects.base import Dialect

SUPPORTED = ("postgresql", "sqlite")


def create_dialect(
    name: str, url: str, *, pool_min: int = 1, pool_max: int = 5, file_import: bool = False
) -> Dialect:
    key = name.strip().lower()
    if key in ("postgresql", "postgres"):
        from opspilot_ai_engine.dialects.postgres import PostgresDialect

        return PostgresDialect(url, pool_min=pool_min, pool_max=pool_max)
    if key in ("sqlite", "sqlite3"):
        from opspilot_ai_engine.dialects.sqlite import SqliteDialect

        return SqliteDialect(url, file_import=file_import)
    raise ValueError(f"Unknown DB_DIALECT '{name}'. Supported: {', '.join(SUPPORTED)}.")


__all__ = ["SUPPORTED", "Dialect", "create_dialect"]
