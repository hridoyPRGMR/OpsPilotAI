import os

# Settings are read from the environment; provide the required secret before any import.
os.environ.setdefault("ENGINE_API_KEY", "test-engine-key-0123456789")

import pytest  # noqa: E402

from opspilot_ai_engine.dialects.postgres import PostgresDialect  # noqa: E402


@pytest.fixture
def dialect() -> PostgresDialect:
    """A PostgreSQL dialect that never connects: enough for the guard, quoting and prompt wording."""
    return PostgresDialect("postgresql://never-used/none")
