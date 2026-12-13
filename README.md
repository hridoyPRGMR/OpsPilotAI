# OpsPilotAI

## About This Project

**OpsPilotAI** is a production-grade Text-to-SQL platform that converts natural language questions into executable SQL queries using AI. It uses a Retrieval-Augmented Generation (RAG) pipeline backed by PostgreSQL pgvector for semantic schema retrieval, and a local LLM (llama.cpp or any OpenAI-compatible server) for inference. No cloud dependency is required.

<img width="1130" height="700" alt="screenshot" src="https://github.com/user-attachments/assets/d087659e-0a65-4930-be7d-bdf50bc374da" />

### Project Goals

- Enable non-technical users to query databases using natural language
- Provide intelligent, context-aware SQL generation using a local LLM
- Ensure database safety through SQL validation and read-only execution
- Serve as a production-ready reference architecture for text-to-SQL systems in .NET 10 + Python

---

## Architecture

OpsPilotAI is split into two services with a hard boundary between **trust** and **intelligence**:

```
             X-Api-Key                       X-Engine-Key (service secret)
 Client ───────────────▶  OpsPilotAI (.NET 10)  ───────────────────────▶  opspilot-ai-engine (Python / FastAPI)
                          ├─ Authentication (API keys)                    ├─ Schema introspection + relationship graph
                          ├─ Rate limiting (per client)                   ├─ Embeddings + pgvector retrieval
                          ├─ SQL validation (2nd line)                    ├─ Prompt building
                          └─ READ ONLY execution ──┐                      └─ LLM generation + self-correction
                                                   ▼                                 │
                                              PostgreSQL ◀── information_schema + schema_embeddings ┘
```

| Concern | Owner | Why |
|---------|-------|-----|
| Authentication, rate limiting | .NET gateway | Single public entry point; the engine is internal-only |
| Executing SQL against user data | .NET gateway | The component that talks to an LLM never touches user data |
| Schema retrieval, prompts, LLM calls | Python engine | The AI/ML ecosystem lives in Python; it can evolve and scale independently |
| SQL safety | Both | The engine rejects unsafe drafts (and asks the model to correct them); the gateway re-validates and executes inside a `READ ONLY` transaction |

The engine lives in a sibling repository: **[`../opspilot-ai-engine`](../opspilot-ai-engine)**.

---

## Key Features

- **Natural Language to SQL**: Qwen2.5-Coder (or any OpenAI-compatible model) behind the AI engine, with structured JSON output
- **Clarifying questions**: low-confidence or ambiguous questions return a clarification question instead of a guess
- **Self-correcting generation**: unsafe or invalid drafts are fed back to the model with the reason, then retried
- **Schema Intelligence**: tables, columns, FKs and inferred `*_id` relationships turned into AI-readable semantic documents
- **Vector-Based Retrieval**: pgvector cosine similarity finds the most relevant tables for any question
- **Defence-in-depth execution**: keyword/statement validation, enforced `LIMIT`, `READ ONLY` transaction, `statement_timeout`, hard row cap
- **API-key authentication** and **per-client rate limiting** (stricter policy for LLM-backed endpoints)
- **Resilient HTTP**: Polly retry, timeout and circuit breaker on the gateway → engine call
- **Structured Logging**: Serilog with per-request correlation and file rolling
- **Health Checks**: `/healthz` probes PostgreSQL and the AI engine (engine outage = `Degraded`)
- **Containerised**: Docker Compose runs PostgreSQL, the AI engine and the gateway together

---

## Technology Stack

| Component | Technology |
|-----------|------------|
| Gateway | .NET 10 ASP.NET Core Web API |
| AI engine | Python 3.12, FastAPI, OpenAI SDK, psycopg 3 ([opspilot-ai-engine](../opspilot-ai-engine)) |
| Database | PostgreSQL 15 + pgvector extension (768 dimensions) |
| LLM | Qwen2.5-Coder via llama.cpp (any OpenAI-compatible server) |
| Embeddings | nomic-embed-text (768 dimensions) |
| Data access (gateway) | Dapper + Npgsql |
| Logging | Serilog |
| Resilience | Polly v8 via `Microsoft.Extensions.Http.Resilience` |
| Health checks | `AspNetCore.HealthChecks.NpgSql` + AI engine readiness probe |

---

## Project Structure

```
OpsPilotAI/
├── Common/
│   └── Exceptions/
│       └── PipelineException.cs        # Domain failure type (surfaced as 422)
│
├── Features/
│   └── Query/                          # Text-to-SQL request handling
│       ├── Dtos/                       # QueryRequest, QueryResponse
│       ├── Models/                     # TextToSqlResult, ExecutionResult, QueryExecutionOptions
│       └── Services/
│           ├── IQueryOrchestrationService / QueryOrchestrationService  # engine → validate → execute
│           ├── ISqlValidatorService    / SqlValidatorService           # read-only SQL guard
│           └── IQueryExecutionService  / QueryExecutionService         # READ ONLY transaction
│
├── Infrastructure/
│   ├── AiEngine/                       # Typed client for opspilot-ai-engine
│   │   ├── IAiEngineClient / AiEngineClient
│   │   ├── AiEngineContracts.cs        # Wire DTOs (camelCase JSON)
│   │   ├── AiEngineOptions.cs          # BaseUrl, ApiKey, timeouts (validated on start)
│   │   ├── AiEngineException.cs        # Upstream failure → 502/504
│   │   └── AiEngineHealthCheck.cs
│   ├── Security/
│   │   ├── ApiKeyAuthenticationHandler.cs
│   │   ├── ApiKeyAuthOptions.cs
│   │   └── RateLimitingOptions.cs
│   └── Middleware/
│       └── GlobalExceptionHandlingMiddleware.cs
│
├── Controllers/
│   ├── QueryController.cs              # POST /api/query  (production)
│   ├── SchemaController.cs             # GET  /schema/*   (proxied to the engine)
│   └── DiagnosticsController.cs        # /diagnostics/*   (pipeline debug)
│
├── sql/
│   └── 01_init.sql                     # Enables pgvector
├── Dockerfile                          # Multi-stage, non-root user
├── docker-compose.yml                  # db + ai-engine + app
├── .env.example
└── Program.cs
```

---

## Getting Started

### Prerequisites

| Requirement | Version |
|-------------|---------|
| .NET SDK | 10.0+ |
| Python + [uv](https://docs.astral.sh/uv/) | 3.12+ (for running the engine outside Docker) |
| Docker + Docker Compose | Latest |
| LLM + embedding servers | Any OpenAI-compatible build (llama.cpp, Ollama, vLLM) |
| Models | `qwen2.5-coder` (SQL), `nomic-embed-text` (embeddings) |

Clone both repositories side by side:

```
parent/
├── OpsPilotAI/
└── opspilot-ai-engine/
```

---

### Option A: Docker Compose (recommended)

Starts PostgreSQL, the AI engine **and** the gateway. The engine is not published on a host port; only the gateway is reachable.

```bash
# 1. Copy and edit the environment file
cp .env.example .env
#    Set OPSPILOT_API_KEY and ENGINE_API_KEY to long random values,
#    and LLM_BASE_URL / EMBEDDING_BASE_URL to your model servers.

# 2. Start everything
docker compose up -d --build

# 3. Build the schema index (first run, and after schema changes)
curl -X POST http://localhost:5010/diagnostics/populate-vector-db \
     -H "X-Api-Key: <OPSPILOT_API_KEY>"

# 4. Run a query
curl -X POST http://localhost:5010/api/query \
     -H "Content-Type: application/json" \
     -H "X-Api-Key: <OPSPILOT_API_KEY>" \
     -d '{"question": "How many films are in the Action category?"}'
```

---

### Option B: Run locally (development)

1. Start the database:
   ```bash
   cp .env.example .env
   docker compose up -d db
   ```

2. Start the AI engine (see its README for all settings):
   ```bash
   cd ../opspilot-ai-engine
   cp .env.example .env          # ENGINE_API_KEY must match AiEngine:ApiKey below
   uv run opspilot-ai-engine     # http://127.0.0.1:8000
   ```

3. Start the gateway:
   - macOS / Linux:
     ```bash
     ASPNETCORE_URLS=http://localhost:5010 dotnet run --project OpsPilotAI.csproj
     ```
   - PowerShell:
     ```powershell
     $env:ASPNETCORE_URLS='http://localhost:5010'; dotnet run --project OpsPilotAI.csproj
     ```

   `appsettings.Development.json` ships a dev API key (`dev-api-key-change-me-0001`) and a dev engine key (`dev-engine-key-change-me-0001`, matching the engine's `.env.example`).

4. Build the index and query. [OpsPilotAI.http](OpsPilotAI.http) has ready-made requests:
   ```bash
   curl -X POST http://localhost:5010/diagnostics/populate-vector-db -H "X-Api-Key: dev-api-key-change-me-0001"
   curl -X POST http://localhost:5010/api/query \
     -H "Content-Type: application/json" -H "X-Api-Key: dev-api-key-change-me-0001" \
     -d '{"question":"How many films are in the Action category?"}'
   ```

---

### Configuration

All settings live in `appsettings.json` (defaults) and `appsettings.Development.json` (overrides). Every section is validated at startup (`ValidateOnStart()`), so the app refuses to start on missing or invalid values.

```jsonc
{
  "ConnectionStrings": {
    // Used only for executing validated, read-only SQL. Prefer a role with SELECT-only grants.
    "DefaultConnection": "Host=localhost;Port=5433;Database=opspilotdb;Username=opspilot;Password=opspilot_pass"
  },
  "AiEngine": {
    "BaseUrl": "http://127.0.0.1:8000",   // opspilot-ai-engine
    "ApiKey": "",                         // = engine's ENGINE_API_KEY (min 16 chars), required
    "TimeoutSeconds": 600,                // per attempt; > LLM_TIMEOUT_SECONDS × LLM_MAX_ATTEMPTS
    "MaxRetryAttempts": 1
  },
  "Authentication": {
    // At least one client is required. In production use env vars, e.g.
    // Authentication__ApiKeys__0__ClientId / Authentication__ApiKeys__0__Key
    "ApiKeys": [ { "ClientId": "web-app", "Key": "<min 16 chars>" } ]
  },
  "RateLimiting": {
    "ApiPermitLimit": 120, "ApiWindowSeconds": 60,   // inspection / diagnostics endpoints
    "AiPermitLimit": 10,   "AiWindowSeconds": 60     // endpoints that trigger LLM inference
  },
  "QueryExecution": {
    "StatementTimeoutSeconds": 30,
    "MaxRows": 100
  }
}
```

---

## API Endpoints

Every endpoint except `/healthz` (and OpenAPI/Scalar in Development) requires an `X-Api-Key` header.
Missing or invalid key → `401`. Rate limit exceeded → `429` with `Retry-After`.

### Production

| Method | Route | Rate limit | Description |
|--------|-------|------------|-------------|
| `POST` | `/api/query` | `ai` | Run a natural language query end-to-end |
| `GET` | `/healthz` | none | Health check (PostgreSQL + AI engine) |

**POST /api/query: request**
```json
{ "question": "How many films are in the Action category?" }
```

**POST /api/query: response**
```json
{
  "success": true,
  "question": "How many films are in the Action category?",
  "sql": "SELECT COUNT(*) FROM film f JOIN film_category fc ON f.film_id = fc.film_id JOIN category c ON fc.category_id = c.category_id WHERE c.name = 'Action' LIMIT 100;",
  "results": [{ "count": 64 }],
  "rowCount": 1,
  "executionTimeMs": 42,
  "error": null,
  "clarificationNeeded": false,
  "clarificationQuestion": null
}
```

**When the question is ambiguous**, nothing is executed and the response asks the user for more detail:
```json
{
  "success": false,
  "question": "Show me sales",
  "sql": "",
  "results": [],
  "rowCount": 0,
  "executionTimeMs": 0,
  "error": null,
  "clarificationNeeded": true,
  "clarificationQuestion": "Which time period and store should the sales cover?"
}
```

---

### Schema Inspection (served by the AI engine, proxied)

| Method | Route | Description |
|--------|-------|-------------|
| `GET` | `/schema/tables` | List all tables in the configured schema |
| `GET` | `/schema/columns/{table}` | Columns for a specific table |
| `GET` | `/schema/relationships` | All FK relationships |
| `GET` | `/schema/full` | Full extracted schema |
| `GET` | `/schema/semantic` | AI-readable semantic documents |
| `GET` | `/schema/graph` | Relationship graph (including inferred FKs) |

---

### Pipeline Diagnostics

| Method | Route | Served by | Description |
|--------|-------|-----------|-------------|
| `POST` | `/diagnostics/populate-vector-db` | engine | Re-introspect the schema and rebuild the embedding index |
| `GET` | `/diagnostics/retrieve?query=&topK=` | engine | Test vector retrieval for a query |
| `POST` | `/diagnostics/prompt` | engine | Preview the LLM prompt for a question |
| `POST` | `/diagnostics/generate-sql` | engine | Generate SQL without executing it |
| `POST` | `/diagnostics/validate-sql` | gateway | Test SQL safety validation |
| `POST` | `/diagnostics/execute` | gateway | Execute raw SQL (validated, read-only) |

---

## How It Works

```
User Question ──▶ [.NET] authenticate (X-Api-Key) ─▶ rate limit (per client)
    │
    ▼
[1] Generate SQL              IAiEngineClient → POST /v1/sql/generate (Python)
    │   ├─ embed question, pgvector top-K tables
    │   ├─ build prompt with schema context + rules
    │   ├─ LLM → structured JSON {sql_query, tables_used, confidence_score, clarification_*}
    │   └─ reject unsafe / low-confidence / unknown-table drafts → retry with feedback
    ▼
    clarification needed? ──yes──▶ return clarificationQuestion (nothing executed)
    │ no
    ▼
[2] Validate SQL              ISqlValidatorService (single statement, no write keywords)
    │   + enforce LIMIT
    ▼
[3] Execute                   IQueryExecutionService → READ ONLY transaction,
    │                         statement_timeout, MaxRows cap → PostgreSQL
    ▼
JSON response
```

Failures map to clear status codes, and no stack trace leaks in production:

| Situation | Status |
|-----------|--------|
| Pipeline failure (no schema index, unsafe SQL after retries, query rejected by PostgreSQL) | `422` with message |
| AI engine / model server error | `502` |
| AI engine or model server timeout | `504` |
| AI engine unreachable / circuit open | `503` |

---

## Design Decisions

| Decision | Rationale |
|----------|-----------|
| Separate Python AI engine | AI tooling is Python-first; LLM workloads scale and deploy independently of the API |
| Gateway owns auth, rate limits, execution | One trust boundary; the LLM-facing service never reads user data |
| Shared service key (`X-Engine-Key`) + no public port | The engine is reachable only by the gateway |
| Validation on both sides + `READ ONLY` transaction | A missed keyword (e.g. `nextval()`) is still stopped by PostgreSQL |
| Structured LLM output with self-correction | Fewer failed requests; explicit confidence and clarification signals |
| RAG architecture | Keeps LLM prompts small and focused: only relevant tables included |
| pgvector for embeddings | No extra infrastructure; everything stays in PostgreSQL |
| `IOptions<T>` + `ValidateOnStart` | Bad configuration fails at startup, not at first request |
| `PipelineException` + 422 | Clear user-facing errors without exposing internals |
| Polly resilience on the engine client | Retries, per-attempt timeout and circuit breaker; `HttpClient.Timeout` disabled so retries aren't cut off |

---

## Troubleshooting

**App refuses to start: options validation failed**
- `AiEngine:ApiKey` and at least one `Authentication:ApiKeys` entry are required (min 16 characters each).

**`401` from every endpoint**
- Send `X-Api-Key` with a key listed under `Authentication:ApiKeys`.

**`502` "AI engine authentication failed"**
- `AiEngine:ApiKey` (gateway) and `ENGINE_API_KEY` (engine) differ.

**`422` "No relevant schema could be found"**
- Run `POST /diagnostics/populate-vector-db` first; the index is empty on a fresh install.

**`/healthz` reports `Degraded`**
- The gateway is up but the AI engine is unreachable or its database check fails. Check `docker compose logs ai-engine`.

**LLM timeouts**
- Raise the engine's `LLM_TIMEOUT_SECONDS` and the gateway's `AiEngine:TimeoutSeconds` together.

**Need to re-run the SQL init script**
- The init script only runs on a fresh volume. To replay it:
  ```bash
  docker compose down -v   # destroys the opspilot_pgdata volume
  docker compose up -d
  ```

---

## Future Enhancements

- [ ] JWT / OIDC authentication and per-user RBAC on tables
- [ ] Query result caching for repeated questions
- [ ] Streaming SQL generation responses
- [ ] Multi-database support (connection-per-tenant)
- [ ] Result pagination
- [ ] OpenTelemetry traces across gateway and engine
- [ ] SQL formatting before display
- [ ] Admin UI for vector DB management

---

## License

This project is licensed under the **Apache License 2.0**. See the [LICENSE](LICENSE) file for details.

---

**Questions or Issues?** Please file an issue in the repository.
