# opspilot-ai-engine

The intelligence layer of [OpsPilotAI](../README.md): a FastAPI microservice that turns a natural-language question into a safe, read-only SQL query for your database (PostgreSQL today; see [Dialects](#dialects)).

It owns **schema retrieval** and **LLM orchestration**. It does **not** authenticate end users, rate limit, or execute generated SQL. The OpsPilotAI .NET gateway handles those, and it is the only intended caller.

```
.NET gateway ──X-Engine-Key──▶ opspilot-ai-engine
                               ├─ schema_catalog  the dialect reads tables and FKs → inferred *_id links → semantic docs
                               ├─ retrieval       embeddings (OpenAI-compatible) → local state file (cosine scan) → top-K
                               ├─ generation      prompt → LLM JSON output → validate → self-correct retry
                               ├─ dialects/       everything database specific: connection, introspection, SQL guard, statistics, EXPLAIN
                               └─ sql_safety      what every guard shares: SqlPolicy, GuardResult, masking helpers
```

## How generation works

1. Embed the question and fetch the top-K most similar table documents from the schema index.
2. Build a prompt with the rules and the retrieved schema.
3. Ask the LLM for structured JSON (`response_format: json_schema`):
   `sql_query`, `tables_used`, `confidence_score`, `clarification_needed`, `clarification_question`.
4. Validate the draft (`SqlDraft`):
   - SQL is stripped of fences and newlines, must be a single `SELECT`/`WITH`, and must not contain write keywords.
   - `confidence_score < 0.70` must come with a clarification question.
   - `tables_used` must be tables that were actually retrieved, so hallucinated tables are rejected.
5. If the draft is rejected, send the model its answer plus the reason and retry (up to `LLM_MAX_ATTEMPTS`).
6. Return SQL, or a clarification question with `sql: null`.

## API

All `/v1` routes require `X-Engine-Key`. JSON uses camelCase. Interactive docs are at `/docs`.

| Method | Route | Description |
|--------|-------|-------------|
| `POST` | `/v1/sql/generate` | `{question, topK?, allowedTables?, maskPii?}` → `{sql, tablesUsed, relevantTables, maskedColumns, confidenceScore, clarificationNeeded, clarificationQuestion, attempts, model}`. `allowedTables` (per client, intersected with `ALLOWED_TABLES`; an empty list is a 403) and `maskPii` are sent by the gateway; the SQL is checked with a PostgreSQL parser (single SELECT, function denylist, table and PII policy) |
| `POST` | `/v1/sql/prompt` | Preview the prompt and retrieved tables for a question |
| `POST` | `/v1/schema/index` | Re-introspect the schema and atomically rebuild the embedding index |
| `POST` | `/v1/sql/check` | `{sql, allowedTables?, maskPii?}` → `{sql, tablesUsed, maskedColumns}`: the same guard for SQL not written by the model (saved questions); 422 if refused |
| `POST` / `GET` / `DELETE` | `/v1/examples`, `/v1/examples/{id}` | Verified question → SQL examples (the SQL must pass the guard); used as few-shot hints for similar questions |
| `PUT` / `GET` / `DELETE` | `/v1/glossary`, `/v1/glossary/{term}` | Learned definitions, added to the prompt when the term appears in a question |
| `GET` | `/v1/schema/retrieve?query=&topK=` | Vector retrieval only |
| `GET` | `/v1/schema/{tables,full,relationships,graph,semantic}` | Schema inspection (cached for `SCHEMA_CACHE_SECONDS`) |
| `GET` | `/v1/schema/tables/{table}/columns` | Columns of one table |
| `GET` | `/healthz` | Liveness (no auth) |
| `GET` | `/readyz` | Readiness incl. database (no auth) |

Errors use `{"error": "...", "stage": "SchemaRetrieval|Embedding|SqlGeneration|SqlValidation"}`:
`422` = request can't be satisfied (no index, no valid SQL after retries), `502`/`504` = model server failed or timed out, `503` = database unavailable. The gateway maps `stage` onto its own `PipelineStage`.

## Running

In Docker, the engine is configured from the **root** `.env` via `docker-compose.yml`; `ai-engine/.env` is not used there (and is excluded from the image). The steps below are for running the engine directly:

```bash
# create .env here with ENGINE_API_KEY, DATABASE_URL and the LLM_* / EMBEDDING_* settings (table below)
uv sync
uv run opspilot-ai-engine   # http://127.0.0.1:8000  (HOST / PORT env vars override)
```

On Windows, use `uv run opspilot-ai-engine` rather than `fastapi dev`. psycopg's async driver needs a selector event loop, and the entry point sets one up.

Docker: `docker build -t opspilot-ai-engine .`. The repository root `docker-compose.yml` builds and wires this image automatically.

## Configuration

Environment variables (or `ai-engine/.env` when run outside Docker). In Docker, `DATABASE_URL` and `DB_SCHEMA` are built from the root `.env`'s `TARGET_DB_*` values.

| Variable | Default | Notes |
|----------|---------|-------|
| `ENGINE_API_KEY` | (required) | Shared secret with the gateway (`AiEngine:ApiKey`), min 16 chars |
| `DATABASE_URL` | `postgresql://postgres:your-password@localhost:5432/yourdb` | Your database, **read only** (no extension, nothing created in it): introspection and statistics. URL or `host=... dbname=...` form |
| `STATE_PATH` | `opspilot-state.sqlite` | The engine's own memory: schema index, verified examples, learned definitions. Keep it on a volume (Compose does) so a restart does not pay for embeddings again |
| `DB_SCHEMA` | (the dialect's own: `public`, `dbo`, `main`; for MySQL the database named in the URL) | Schema to introspect |
| `DB_DIALECT` | `postgresql` | `postgresql`, `mysql` (`DATABASE_URL=mysql://user:password@host:3306/database`), `sqlserver` (`mssql://user:password@host:1433/database`) or `sqlite` (a data file: `sqlite:////path/data.sqlite`). `?ssl=true` (MySQL) / `?encrypt=true` (SQL Server) turn TLS on |
| `FILE_IMPORT` / `FILE_IMPORT_MAX_MB` | `false` / `50` | SQLite only: allow `POST /v1/data/import` (CSV / Excel into tables of the file). Switch on only for a file OpsPilot manages: it is the one place the engine writes. An upload is refused for any other file |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | `http://localhost:8080/v1` / `local-dev-key` / `qwen2.5-coder` | Any OpenAI-compatible chat server |
| `LLM_TEMPERATURE` / `LLM_MAX_TOKENS` | `0.0` / `512` | |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_ATTEMPTS` | `300` / `2` | Attempts include self-correction retries |
| `LLM_REASONING_EFFORT` | (unset) | Sent only if set, e.g. `low` for Gemini 3+/4 or OpenAI reasoning models |
| `LLM_FALLBACK_BASE_URL` / `LLM_FALLBACK_API_KEY` / `LLM_FALLBACK_MODEL` | (unset) | Optional second model, used only when the main one returns 429/5xx, is unreachable or times out. Enabled when base URL and model are both set. Self-correction retries stay on whichever model answered. `LLM_REASONING_EFFORT` is never sent to it |
| `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` / `EMBEDDING_MODEL` | `http://localhost:8081/v1` / `local-dev-key` / `nomic-embed-text` | OpenAI-compatible `/embeddings` |
| `EMBEDDING_DIMENSIONS` | `768` | Must match the model; defines the `vector(n)` column |
| `EMBEDDING_BATCH_SIZE` | `16` | Inputs per embeddings request during indexing |
| `RETRIEVAL_TOP_K` | `5` | Default tables per question |
| `EXAMPLES_PER_QUESTION` | `2` | Verified examples shown per question (0 disables) |
| `EXAMPLES_MIN_SCORE` | `0.75` | Minimum cosine similarity for an example to be shown |
| `RETRIEVAL_JOIN_BRIDGES` | `3` | After vector top-k, add up to this many intermediate tables on the foreign-key path between the hits (0 disables) |
| `ALLOWED_TABLES` | (all) | Comma list of tables exposed to every client; others are never retrieved, shown or queryable |
| `HIDDEN_COLUMNS` | (none) | `table.column` entries removed from prompts and refused in SQL |
| `COLUMN_VALUE_HINTS` | `true` | Show the model the distinct values of code-like columns (integer, boolean, short text, at most 12 values) taken from `pg_stats`, never from rows. Keys, personal-data columns, long values and addresses are excluded. `false` disables |
| `SECRET_COLUMNS` | built-in list | Column-name globs removed from prompts and refused in SQL for every client, whatever `maskPii` says (password, secret, token, api_key, cvv, card numbers) |
| `PII_COLUMNS` | built-in list | Column-name globs masked as `***` when the request has `maskPii` (email, phone, password, ssn, token ...) |
| `SCHEMA_NOTES_FILE` | (unset) | JSON with table/column descriptions, hidden columns and a glossary; see `../config/schema-notes.example.json` |
| `SCHEMA_CACHE_SECONDS` | `600` | Schema snapshot cache |
| `MAX_RESULT_ROWS` | `100` | LIMIT the model is told to use |
| `LOG_LEVEL` | `INFO` | |

### Using a hosted API instead of local models

Point the `LLM_*` and/or `EMBEDDING_*` settings at any OpenAI-compatible API, such as OpenAI, Azure OpenAI or OpenRouter. You can mix providers, for example a hosted LLM with local embeddings. Requirements and caveats:

- **LLM**: the provider must support `response_format` with `json_schema` (structured outputs). The engine sends `temperature` and `max_tokens`. Reasoning-only models that reject those parameters won't work as-is.
- **Embeddings**: set `EMBEDDING_DIMENSIONS` to the model's size (e.g. `1536` for `text-embedding-3-small`), then rebuild the index. The engine recreates the vector table automatically when the size changes.
- **Data sent**: table and column names, types, comments and relationships, plus the user's question. Row data never leaves the database, because the engine doesn't execute SQL.
- **Google Gemini**: base URL `https://generativelanguage.googleapis.com/v1beta/openai/` with your AI Studio key in `LLM_API_KEY` / `EMBEDDING_API_KEY`. Gemini 3+ models always reason, so set `LLM_REASONING_EFFORT=low` and raise `LLM_MAX_TOKENS` (e.g. `4096`). `gemini-embedding-2` returns 3072 dimensions (`EMBEDDING_DIMENSIONS=3072`). See the root `.env.example`. Free-tier keys have per-model quotas, and some models have none (`429`, `limit: 0`). Gemini can also return `503` under high demand, so keep `LLM_TIMEOUT_SECONDS` low (e.g. `20`) so a stuck call fails fast.
- Hosted APIs are fast, so lower `LLM_TIMEOUT_SECONDS` (and `AiEngine:TimeoutSeconds` in the gateway) accordingly.

> The index lives in the engine's own SQLite file (`STATE_PATH`), never in your database: one row per table with a unit-length float32 embedding. Search is an exact cosine scan (`math.sumprod`), so recall is always complete and it takes milliseconds up to a few thousand tables. The first question after an install builds the index itself; `POST /v1/schema/index` rebuilds it on demand. Changing `EMBEDDING_DIMENSIONS` drops the old rows and rebuilds.
>
> Earlier versions kept this in your database (`schema_embeddings`, `verified_examples`, `learned_glossary`). On first start the engine copies the learned examples and definitions across by reading only, and leaves the old tables for you to drop.

## Development

```bash
uv run pytest        # unit + API tests with fakes, no database or model server needed
uv run ruff check .
uv run ruff format .
```

The function rules in `dialects/postgres/guard.py` mirror `PostgresSqlValidator` in the .NET gateway (`Infrastructure/Dialects/Postgres/`). Keep the two in sync.

## Dialects

Everything that depends on which database you have sits behind `dialects.base.Dialect`: opening the connection, reading the schema and column statistics, quoting a name, the SQL guard (each database needs its own parser), the model's syntax rule and the "top row with ties" wording, the health and `EXPLAIN` reports, and the one-time legacy import. The rest of the engine takes a `Dialect` and never imports a driver; `tests/test_architecture.py` fails the build if a driver, a SQL parser, a catalog query or a concrete dialect shows up outside `dialects/`.

Set `DB_DIALECT` (`postgresql` by default, `mysql`, `sqlserver` or `sqlite`). `dialects/postgres/` guards with PostgreSQL's own parser (pglast). `dialects/sqlite/`, `dialects/mysql/` and `dialects/mssql/` share one sqlglot-based guard (`dialects/sqlglot_guard.py`: one plain SELECT, scoped CTEs, table and column policy, star expansion, masking) and add what is specific to their database: SQLite re-checks the final text with SQLite's own compiler under an authorizer and has the importer; MySQL refuses text the server reads differently from a parser (`/*! */`, `--x`) and runs in a `READ ONLY` transaction under `max_execution_time`; SQL Server refuses nested comments, data-source and session functions, and (having no read-only transaction) always rolls back. `tests/test_guard_contract.py` runs one guard suite against every dialect; `tests/test_mysql_dialect.py` and `tests/test_mssql_dialect.py` add the dialect's own cases and, with `OPSPILOT_TEST_MYSQL_URL` / `OPSPILOT_TEST_MSSQL_URL` pointing at a throwaway server made from `scripts/e2e/hotel_mysql.sql` / `hotel_mssql.sql`, live ones. A new dialect is a package under `dialects/`, a subclass of `Dialect` and a line in `create_dialect`; `tests/test_dialects.py` shows the contract with a made-up second dialect (different quoting and syntax rule) and checks that nothing PostgreSQL-shaped reaches its prompt.
