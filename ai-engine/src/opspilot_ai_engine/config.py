from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from opspilot_ai_engine.schema_policy import DEFAULT_PII_COLUMNS, DEFAULT_SECRET_COLUMNS


class Settings(BaseSettings):
    """Engine configuration, read from environment variables (or a local .env file).

    Every field maps to an upper-case env var, e.g. ``llm_base_url`` -> ``LLM_BASE_URL``.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── Service ────────────────────────────────────────────────────────────────
    # Shared secret the .NET gateway sends in X-Engine-Key. The engine is an internal
    # service: end-user authentication and rate limiting live in the .NET backend.
    engine_api_key: SecretStr = Field(min_length=16)
    log_level: str = "INFO"

    # ── Database ───────────────────────────────────────────────────────────────
    # YOUR database, read only: schema introspection and statistics. Accepts a postgresql:// URL or a libpq
    # 'host=... dbname=...' string. The engine keeps its own state in STATE_PATH, never in your database.
    # The engine never executes generated SQL; that is the .NET backend's job.
    database_url: str = "postgresql://postgres:your-password@localhost:5432/yourdb"
    # Which database engine the URL points to. One value is supported today: postgresql.
    db_dialect: str = "postgresql"
    # Let the operator upload CSV / Excel files into the data file DATABASE_URL points at (sqlite only). Switch it on only
    # for a file OpsPilot manages itself: it is the one place the engine ever writes, and never into a database you own.
    file_import: bool = False
    file_import_max_mb: int = Field(default=50, ge=1, le=500)
    # Empty means the dialect's own default ("public" for PostgreSQL, "main" for SQLite).
    db_schema: str | None = None
    db_pool_min_size: int = Field(default=1, ge=1)
    db_pool_max_size: int = Field(default=5, ge=1)

    # ── LLM (any OpenAI-compatible server: llama.cpp, Ollama, vLLM, OpenAI) ───
    llm_base_url: str = "http://localhost:8080/v1"
    llm_api_key: SecretStr = SecretStr("local-dev-key")
    llm_model: str = "qwen2.5-coder"
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_max_tokens: int = Field(default=512, ge=64)
    llm_timeout_seconds: float = Field(default=300, gt=0)
    # Attempts include self-correction retries after a rejected (unsafe/invalid) answer.
    llm_max_attempts: int = Field(default=2, ge=1, le=5)
    # Optional, for hosted reasoning models (e.g. "low" for Gemini 3+/4). Unset = not sent.
    llm_reasoning_effort: str | None = None

    # Optional second model, tried only when the primary is overloaded (429/5xx), unreachable or
    # times out; e.g. a second free provider. Enabled when both base URL and model are set.
    llm_fallback_base_url: str | None = None
    llm_fallback_api_key: SecretStr = SecretStr("local-dev-key")
    llm_fallback_model: str | None = None

    # ── Embeddings ─────────────────────────────────────────────────────────────
    embedding_base_url: str = "http://localhost:8081/v1"
    embedding_api_key: SecretStr = SecretStr("local-dev-key")
    embedding_model: str = "nomic-embed-text"
    embedding_dimensions: int = Field(default=768, ge=1)
    embedding_batch_size: int = Field(default=16, ge=1)
    embedding_timeout_seconds: float = Field(default=120, gt=0)

    # ── Retrieval / generation ─────────────────────────────────────────────────
    retrieval_top_k: int = Field(default=5, ge=1, le=20)
    schema_cache_seconds: int = Field(default=600, ge=0)
    # Tables that connect the retrieved ones along foreign keys (e.g. address and city between
    # customer and country) are added to the prompt, up to this many. 0 disables.
    retrieval_join_bridges: int = Field(default=3, ge=0, le=10)
    max_result_rows: int = Field(default=100, ge=1)
    # Verified examples (answers users confirmed) shown to the model as few-shot guidance.
    examples_per_question: int = Field(default=2, ge=0, le=5)
    examples_min_score: float = Field(default=0.75, ge=0.0, le=1.0)

    # ── What may be shown (comma-separated; empty = no restriction) ────────────
    # Only these tables are introspected, embedded, shown to the model and queryable.
    allowed_tables: str = ""
    # Table.Column entries that are never shown to the model or accepted in SQL.
    hidden_columns: str = ""
    # Column-name glob patterns treated as personal data; masked for callers without permission.
    pii_columns: str = DEFAULT_PII_COLUMNS
    # Show the model the few distinct values of code-like columns (integer, boolean, short text with at most
    # 12 values, e.g. Status 0/1/2) taken from the planner statistics, never rows. Personal-data columns,
    # keys and long values are excluded. Switch off to keep even these out of the prompt.
    column_value_hints: bool = True
    # The engine's own memory (schema index, verified examples, glossary): one SQLite file. Your database is only read.
    # Keep it on a volume so a restart does not pay for the embeddings again.
    state_path: str = "opspilot-state.sqlite"
    # Column-name patterns holding secrets (password hashes, tokens, keys, card data): hidden from EVERY client, whatever
    # its CanViewPii. Empty = none.
    secret_columns: str = DEFAULT_SECRET_COLUMNS
    # JSON file with table/column descriptions and a glossary (see schema_policy.py).
    schema_notes_file: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
