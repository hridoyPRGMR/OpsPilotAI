# OpsPilotAI

## About This Project

**OpsPilotAI** is a production-grade Text-to-SQL platform that converts natural language questions into executable SQL queries using AI. You point it at **your existing database** (PostgreSQL, MySQL, SQL Server, or a SQLite / CSV / Excel file), and it answers questions about it. It uses a Retrieval-Augmented Generation (RAG) pipeline backed by pgvector for semantic schema retrieval, and any OpenAI-compatible LLM for inference: a local server (llama.cpp, Ollama) or a hosted API (OpenAI, Google Gemini).

<img width="1130" height="700" alt="screenshot" src="https://github.com/user-attachments/assets/d087659e-0a65-4930-be7d-bdf50bc374da" />

### Screenshots

The web chat at `/chat`, on a sample hotel-booking database.

| Start: example questions written from your schema | An answer as a chart, with what was assumed |
|---|---|
| ![Chat start screen with example questions](docs/images/chat-start.png) | ![Bookings per month shown as shares, with the assumption stated](docs/images/chat-trend.png) |

| Follow-up questions keep their context | The SQL is always one click away |
|---|---|
| ![A follow-up narrows the Dhaka hotel count to 5-star hotels](docs/images/chat-follow-up.png) | ![Top 5 cities by bookings as bars, with the SQL open](docs/images/chat-show-sql.png) |

**Is my query fast?** The plan is read, not run:

![A query plan check reporting an index lookup](docs/images/chat-query-plan.png)

### Project Goals

- Enable non-technical users to query databases using natural language
- Provide intelligent, context-aware SQL generation using a local or hosted LLM
- Ensure database safety through SQL validation and read-only execution
- Serve as a production-ready reference architecture for text-to-SQL systems in .NET 10 + Python

---

## Architecture

Diagrams of the full flow, the safety layers and who sees what: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** (kept up to date as the code changes; see [AGENTS.md](AGENTS.md)).

OpsPilotAI is split into two services with a hard boundary between **trust** and **intelligence**:

```
             X-Api-Key                       X-Engine-Key (service secret)
 Client ───────────────▶  OpsPilotAI (.NET 10)  ───────────────────────▶  opspilot-ai-engine (Python / FastAPI)
                          ├─ Authentication (API keys)                    ├─ Schema introspection + relationship graph
                          ├─ Rate limiting (per client)                   ├─ Embeddings + schema retrieval
                          ├─ SQL validation (2nd line)                    ├─ Prompt building
                          └─ READ ONLY execution ──┐                      └─ LLM generation + self-correction
                                                   ▼                                 │
                                              PostgreSQL ◀── information_schema (read only) ───────┘
```

| Concern | Owner | Why |
|---------|-------|-----|
| Authentication, rate limiting | .NET gateway | Single public entry point; the engine is internal-only |
| Executing SQL against user data | .NET gateway | The component that talks to an LLM never touches user data |
| Schema retrieval, prompts, LLM calls | Python engine | The AI/ML ecosystem lives in Python; it can evolve and scale independently |
| SQL safety | Both | The engine rejects unsafe drafts (and asks the model to correct them); the gateway re-validates and executes inside a `READ ONLY` transaction |

The engine lives in this repository under **[`ai-engine/`](ai-engine/)** (see its [README](ai-engine/README.md)).

---

## Key Features

- **Natural Language to SQL**: Qwen2.5-Coder (or any OpenAI-compatible model) behind the AI engine, with structured JSON output
- **Clarifying questions**: low-confidence or ambiguous questions return a clarification question instead of a guess
- **Self-correcting generation**: unsafe or invalid drafts are fed back to the model with the reason, then retried
- **Schema Intelligence**: tables, columns, FKs and inferred `*_id` relationships turned into AI-readable semantic documents
- **Vector-Based Retrieval**: cosine similarity over the schema finds the most relevant tables for any question
- **Defence-in-depth execution**: keyword/statement validation, enforced `LIMIT`, `READ ONLY` transaction, `statement_timeout`, hard row cap
- **API-key authentication** and **per-client rate limiting** (stricter policy for LLM-backed endpoints)
- **Resilient HTTP**: Polly retry, timeout and circuit breaker on the gateway → engine call
- **Structured Logging**: Serilog with per-request correlation and file rolling
- **Health Checks**: `/healthz` probes PostgreSQL and the AI engine (engine outage = `Degraded`)
- **Bring your own database**: connects to an existing PostgreSQL database (local, in Docker, or on a server), configured once in `.env`
- **Containerised**: Docker Compose runs the AI engine and the gateway together
- **Chat UI**: a single-page chat client at `/chat` with live progress, follow-up questions, automatic charts (bar, line, donut, scatter, KPI) with a table toggle, a one-line summary, correct/wrong feedback buttons, a "Show SQL" view and CSV export (see [Chat UI](#chat-ui))
- **Interactive API docs**: Scalar at `/scalar`, with an `X-Api-Key` auth box

---

## Technology Stack

| Component | Technology |
|-----------|------------|
| Gateway | .NET 10 ASP.NET Core Web API |
| AI engine | Python 3.12, FastAPI, OpenAI SDK, psycopg 3 ([ai-engine/](ai-engine/)) |
| Database | Your existing PostgreSQL database. Read only: nothing is installed or created in it |
| LLM | Any OpenAI-compatible chat API: local (Qwen2.5-Coder via llama.cpp) or hosted (OpenAI, Gemini) |
| Embeddings | Any OpenAI-compatible embeddings API, e.g. `nomic-embed-text` (768), `text-embedding-3-small` (1536), `gemini-embedding-2` (3072) |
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
│           ├── ISqlValidatorService                                    # read-only SQL guard (a dialect implements it)
│           └── IQueryExecutionService                                  # READ ONLY transaction (a dialect implements it)
│
├── Infrastructure/
│   ├── AiEngine/                       # Typed client for opspilot-ai-engine
│   │   ├── IAiEngineClient / AiEngineClient
│   │   ├── AiEngineContracts.cs        # Wire DTOs (camelCase JSON)
│   │   ├── AiEngineOptions.cs          # BaseUrl, ApiKey, timeouts (validated on start)
│   │   ├── AiEngineException.cs        # Upstream failure → 502/504
│   │   └── AiEngineHealthCheck.cs
│   ├── Dialects/                       # Everything that depends on WHICH database you have
│   │   ├── IDatabaseDialect.cs         # the contract + DatabaseDialects.Create (Database:Dialect)
│   │   └── Postgres/                   # driver, SQL validator and lexer, executor, privilege probe, setup words
│   ├── Security/
│   │   ├── ApiKeyAuthenticationHandler.cs
│   │   ├── ApiKeyAuthOptions.cs
│   │   └── RateLimitingOptions.cs
│   ├── Middleware/
│   │   └── GlobalExceptionHandlingMiddleware.cs
│   └── Streaming/
│       └── ServerSentEvents.cs         # SSE writer behind POST /api/query/stream
│
├── wwwroot/chat/index.html             # Chat UI (single static file, no build step)
│
├── Controllers/
│   ├── QueryController.cs              # POST /api/query  (production)
│   ├── SchemaController.cs             # GET  /schema/*   (proxied to the engine)
│   └── DiagnosticsController.cs        # /diagnostics/*   (pipeline debug)
│
├── ai-engine/                          # Python FastAPI AI engine (own README, Dockerfile, tests)
├── Dockerfile                          # Multi-stage, non-root user
├── docker-compose.yml                  # ai-engine + app (connects to your database)
├── .env.example                        # template for .env, the one config file for Docker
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
| PostgreSQL | Your existing database (a read-only login is enough) |
| LLM + embeddings | A local OpenAI-compatible server (llama.cpp, Ollama, vLLM) or a hosted API key (OpenAI, Gemini) |

Both services live in this repository: the .NET gateway at the root and the Python engine in [`ai-engine/`](ai-engine/).

### Your database

OpsPilot does not run or create a database. It connects to **your existing PostgreSQL database** and answers questions about it. You set the connection once in `.env`; both services use it:

```
TARGET_DB_HOST=host.docker.internal   # see the table below
TARGET_DB_PORT=5432
TARGET_DB_NAME=yourdb
TARGET_DB_USER=postgres
TARGET_DB_PASSWORD=your-password
TARGET_DB_SCHEMA=public               # schema holding your tables
TARGET_DB_SSLMODE=prefer              # require for most hosted servers
```

| Where your database runs | `TARGET_DB_HOST` | `TARGET_DB_PORT` |
|--------------------------|------------------|------------------|
| Installed on this machine (e.g. Windows + pgAdmin) | `host.docker.internal` | its port, usually `5432` |
| In another Docker container on this machine | `host.docker.internal` | the port it publishes, e.g. `5433` |
| On a server / hosted | its hostname or IP | its port |

**What OpsPilot changes in your database: nothing.** It needs no extension and creates no table; a read-only login is enough, and generated SQL runs inside a `READ ONLY` transaction. What the engine derives or is taught (the index of your schema, verified examples, learned definitions) lives in its own small file (`STATE_PATH`, a Docker volume in Compose), so it is never stored in your database. The first question after an install builds the index by itself.

*Upgrading from an earlier version:* it kept two tables of what it had learned (`verified_examples`, `learned_glossary`) and an index table (`schema_embeddings`) inside your database. On first start the engine copies the learned examples and definitions into its own file (read only) and leaves the old tables alone; drop them yourself when you like, together with `schema_embeddings`.

**Database installed on this machine:** PostgreSQL must accept connections from Docker. Set `listen_addresses = '*'` in `postgresql.conf`, add a `host` line for your database in `pg_hba.conf`, and restart PostgreSQL.

#### Moving a pgAdmin database into Docker

If your database is on Windows (pgAdmin) and you want it in Docker instead:

1. Start a PostgreSQL server (use your PostgreSQL major version; check with `SELECT version();`):
   ```powershell
   docker run -d --name mydb -e POSTGRES_PASSWORD=mypass -p 5433:5432 -v mydb_data:/var/lib/postgresql/data postgres:17
   ```
2. In pgAdmin, back up your database (**Backup...**, format **Custom**).
3. Register the new server in pgAdmin (`localhost`, port `5433`, user `postgres`), create a database, then **Restore...** the backup into it with **Do not save Owner** enabled.
4. In `.env`: `TARGET_DB_HOST=host.docker.internal`, `TARGET_DB_PORT=5433`, and that database's name, user and password.

---

### Option A: Docker Compose (recommended)

Starts the AI engine and the gateway, both connected to your database. The engine is not published on a host port; only the gateway is reachable.

```bash
# 1. Copy and edit the environment file
cp .env.example .env
#    Set TARGET_DB_* to your database (set once; both services use it),
#    OPSPILOT_API_KEY and ENGINE_API_KEY to long random values,
#    and LLM_* / EMBEDDING_* to your model servers or hosted API.

# 2. Start everything
docker compose up -d --build

# 3. Build the schema index (first run, after schema changes, and after changing the embedding model)
curl -X POST http://localhost:5010/diagnostics/populate-vector-db \
     -H "X-Api-Key: <OPSPILOT_API_KEY>"

# 4. Run a query
curl -X POST http://localhost:5010/api/query \
     -H "Content-Type: application/json" \
     -H "X-Api-Key: <OPSPILOT_API_KEY>" \
     -d '{"question": "How many films are in the Action category?"}'
```

Or use the API docs at **http://localhost:5010/scalar**. Enter your `OPSPILOT_API_KEY` in the authentication box (header `X-Api-Key`) and send requests from the browser. Set `ENABLE_API_DOCS=false` in `.env` to turn the docs off.

In Docker, the root `.env` is the **only** config file. `docker compose` passes its values to both containers. Edit it, then run `docker compose up -d` again to apply changes.

---

### Option B: Run locally (development)

Outside Docker, each service reads its own config (the engine reads `ai-engine/.env`, which is used only here), so your database goes in two places: `DATABASE_URL` in `ai-engine/.env` and `ConnectionStrings:DefaultConnection` in `appsettings.Development.json`. Use `localhost` as the host here, not `host.docker.internal`.

1. Start the AI engine (see its README for all settings):
   ```bash
   cd ai-engine
   # create ai-engine/.env with ENGINE_API_KEY, DATABASE_URL, LLM_* and EMBEDDING_*
   # (variables listed in ai-engine/README.md; ENGINE_API_KEY must match AiEngine:ApiKey)
   uv run opspilot-ai-engine     # http://127.0.0.1:8000
   ```

2. Start the gateway:
   - macOS / Linux:
     ```bash
     ASPNETCORE_URLS=http://localhost:5010 dotnet run --project OpsPilotAI.csproj
     ```
   - PowerShell:
     ```powershell
     $env:ASPNETCORE_URLS='http://localhost:5010'; dotnet run --project OpsPilotAI.csproj
     ```

   `appsettings.Development.json` ships a dev API key (`dev-api-key-change-me-0001`) and a dev engine key (`dev-engine-key-change-me-0001`); use the same value as `ENGINE_API_KEY` in `ai-engine/.env`.

3. Build the index and query. [OpsPilotAI.http](OpsPilotAI.http) has ready-made requests:
   ```bash
   curl -X POST http://localhost:5010/diagnostics/populate-vector-db -H "X-Api-Key: dev-api-key-change-me-0001"
   curl -X POST http://localhost:5010/api/query \
     -H "Content-Type: application/json" -H "X-Api-Key: dev-api-key-change-me-0001" \
     -d '{"question":"How many films are in the Action category?"}'
   ```

---

### Chat UI

Open **http://localhost:5010/chat** (after `docker compose up -d --build`, or the port you run the gateway on locally), enter your `OPSPILOT_API_KEY`, and ask questions in plain English.

- Shows what is happening while the model works (finding tables, writing SQL, checking it, running it read-only).
- Answers appear as a table (or a single big number), with a **Show SQL** panel, **Copy SQL** and **Download CSV**.
- If a question is ambiguous it asks for detail and puts your question back in the box so you can add it.
- **Stop** cancels a running question on the server too.

Current limits: each question is independent (no follow-ups like "and for Canada?" yet), and the API key is typed into the page and kept in session storage for that tab. That is fine for a demo or a trusted internal tool, but not for end users. Give each person their own client in `Authentication:ApiKeys` with its own table list and PII setting (see [Security](#security-and-access-control)); real login (SSO) is still future work.

### Database dialect

`DB_DIALECT` (`postgresql`, the default, `mysql`, `sqlserver` or `sqlite`) says which database engine you have. It is read by both services (`Database:Dialect` in the gateway, `DB_DIALECT` in the engine; Docker Compose sets both from the one value). Everything that depends on the engine (the driver, the SQL guard, read-only execution, privilege checks, schema introspection, `EXPLAIN`, the setup assistant's wording) sits behind one interface in each service, and tests fail if a driver or a catalog query appears anywhere else. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#dialects) for how a new database is added.

### No database? Use a file

You do not need a database server. Put your data in a CSV or Excel file, add these lines to `.env` (they replace the `TARGET_DB_*` ones, which are then not read) and start the stack:

```
DB_DIALECT=sqlite
DATABASE_URL=sqlite:////files/data.sqlite
GATEWAY_DB_CONNECTION=Data Source=/files/data.sqlite
FILE_IMPORT=true
```

Open **/setup/**, drop the file in the **Add your data** box and ask questions straight away. Each file becomes a table (each sheet of an Excel file becomes one, named after the file); integers, decimals, dates and text are recognised, so sums, averages and months work. Up to 50 MB (`FILE_IMPORT_MAX_MB`), 1 000 000 rows and 200 columns per file; old `.xls` files must be saved as `.xlsx` or CSV first. An upload is all-or-nothing, and a table that already exists is replaced only after you confirm. Uploading is for operator keys only, the data stays in a Docker volume on your server, and the language model sees column names, never rows. Personal-data masking, the table list per client and the read-only guards work exactly as with PostgreSQL. To ask about a SQLite file you already own instead, leave `FILE_IMPORT` off and mount the file read-only into both services: it is never written.

### MySQL or SQL Server

Both work the same way as PostgreSQL from the user's side (questions, masking, table lists, charts, the setup page). Because `TARGET_DB_*` only builds PostgreSQL connections, you describe the connection twice in `.env`, once as a URL for the AI engine and once as an ADO-style string for the app (the Setup page prints both for you):

```
# MySQL 8
DB_DIALECT=mysql
DATABASE_URL=mysql://opspilot_reader:password@host.docker.internal:3306/yourdb
GATEWAY_DB_CONNECTION=Server=host.docker.internal;Port=3306;Database=yourdb;User ID=opspilot_reader;Password=password;SslMode=Preferred

# SQL Server 2019 or later
DB_DIALECT=sqlserver
DATABASE_URL=mssql://opspilot_reader:password@host.docker.internal:1433/yourdb
GATEWAY_DB_CONNECTION=Server=host.docker.internal,1433;Database=yourdb;User Id=opspilot_reader;Password=password;Encrypt=True;TrustServerCertificate=True
```

Use a login that can only read. For MySQL that is `GRANT SELECT ON yourdb.*`; for SQL Server it is `db_datareader` (plus `GRANT SHOWPLAN` if you want the "is this search optimized?" plans). The Setup page checks the login and prints the statements. What differs from PostgreSQL, honestly:

| | PostgreSQL | MySQL | SQL Server |
|---|---|---|---|
| Read-only execution | `READ ONLY` transaction | `START TRANSACTION READ ONLY` + `max_execution_time` | **No read-only transaction exists.** Every query runs in a transaction that is always rolled back; the login being a plain reader is the real barrier |
| Engine SQL guard | PostgreSQL's own parser (pglast) | sqlglot, plus refusal of text MySQL reads differently from a parser (`/*! */` comments, `--x`) | sqlglot, plus refusal of nested comments; statements need no `;` in T-SQL, so the gateway also scans keywords anywhere |
| Per-client `DbRole` | `SET LOCAL ROLE` | not used: a client with a role is refused, use its table list | not used: same |
| Column value hints | planner statistics | `ENUM` members, histograms, small tables read once | small tables read once |
| Health and "is it optimized?" | statistics views, `EXPLAIN` | `information_schema`, `EXPLAIN FORMAT=JSON` | catalog views, `SET SHOWPLAN_XML` (needs `SHOWPLAN`) |

The model never sees rows in any of them, and personal-data masking, hidden columns and per-client table lists are enforced by the same guard code on every database. MariaDB is expected to work with `DB_DIALECT=mysql` but is not tested.

### Setup assistant

Open **http://localhost:5010/setup/** with an operator key (a client with no table list and `CanViewPii`; the chat shows a **Setup** link only to such keys, with a dot when something needs attention). It shows a checklist of what works (database, the database login's privileges, AI engine, tables, index, models, learning) and, for each problem, how to fix it. Paste a connection string (`postgresql://...`, `Host=...;Database=...` or `host=... dbname=...`) to test it: you get reachability, table count, server version, a warning if the login can write, ready-made `CREATE ROLE` SQL for a read-only user and the matching `.env` lines. The password is used once for that request and is never stored, logged or echoed; the page does not change any setting, you copy the lines into `.env` yourself. Inside Docker, `localhost` is the container, so a database on your computer is `host.docker.internal`.

### Configuration

All settings live in `appsettings.json` (defaults) and `appsettings.Development.json` (overrides). Every section is validated at startup (`ValidateOnStart()`), so the app refuses to start on missing or invalid values.

```jsonc
{
  "ConnectionStrings": {
    // Your database: validated SQL runs here inside a READ ONLY transaction.
    "DefaultConnection": "Host=localhost;Port=5432;Database=yourdb;Username=postgres;Password=your-password"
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

## Security and access control

"See anything" never means "everyone sees everything". Access is decided per API client, enforced in layers.

### Saved questions, boards and learning

- **Save**: under an answer in the chat, "📌 Save" stores its checked SQL. Tick a constant (a date, a number, a name) to make it a parameter. Re-running a saved question never calls the model, and the SQL goes through the engine guard under the caller's *current* profile every time (so a client that later loses a table or personal data loses it here too). Values are typed (`text`, `number`, `date`) and quoted before the SQL is checked again.
- **Boards**: open `/boards`, group saved questions into a board (KPIs, charts, tables), and use Print / Save as PDF. An item that fails shows "Could not fetch" and the rest still render. Saved questions and boards belong to the client that created them and live in `data/library.json` (`Library:Path`; Docker volume `app-data`).
- **Learning**: a client with `CanCurate` that rates an answer 👍 (or corrects it with SQL) adds a verified example. Similar later questions get it as a few-shot hint (`EXAMPLES_PER_QUESTION`, `EXAMPLES_MIN_SCORE` on the engine), only if the asking client may run that SQL. A curator can also define a term (`POST /api/glossary`, or the "Wrong" form in the chat); the definition is added to the prompt whenever a question uses the word.

### Per-client profiles

Every entry in `Authentication:ApiKeys` is a client with its own limits:

```jsonc
"ApiKeys": [
  { "ClientId": "operator", "Key": "<min 16 chars>", "CanViewPii": true },
  { "ClientId": "analyst",
    "KeySha256": "<sha256 hex of the key>",          // store a hash instead of the key
    "AllowedTables": ["Bookings", "Rooms"],           // or AllowedTablesCsv: "Bookings,Rooms"
    "CanViewPii": false,                              // default: personal data is masked
    "CanCurate": false,                               // default: may not teach the engine (examples, definitions)
    "DbRole": "analyst_ro" }                          // optional: SET LOCAL ROLE for this client's queries
]
```

- **AllowedTables**: empty means every table the engine exposes. A listed client can neither retrieve, see (`/schema/tables`) nor query other tables. Bulk schema routes and `/diagnostics/*` are operator-only (unrestricted clients).
- **CanViewPii** (default `false`): personal columns (`email`, `phone`, `password`, `ssn`, `card_number`, `token`, ... see `PII_COLUMNS`) come back as `***`. This also covers `SELECT *`, aliases and aggregates; filtering, joining or sorting on a protected column is refused rather than leaking through side channels. `count()` and `GROUP BY` stay allowed. The response lists `maskedColumns`, and the chat shows "Personal data hidden".
- **CanCurate** (default `false`): thumbs-up answers and corrections become verified examples and definitions can be saved. It changes answers for everyone, so give it only to operators.
- **DbRole** (PostgreSQL only): the query runs as that PostgreSQL role (`SET LOCAL ROLE`), so the database itself refuses anything the role may not read. On MySQL and SQL Server a client with a `DbRole` is refused rather than silently run without it; limit those clients with `AllowedTables`. Treat it as defence in depth: the validators are what block `set_config('role', ...)`-style escapes.

### Layers (outermost first)

1. **Engine guard**: a real PostgreSQL parser (pglast) accepts exactly one `SELECT`; rejects DML anywhere (incl. writable CTEs), `SELECT INTO`, `FOR UPDATE`, and dangerous functions (`pg_*` except a safe list, `lo_*`, `dblink*`, `query_to_xml`, `set_config`, `nextval`, ...); enforces the table allowlist and PII rules. Violations go back to the model for self-correction.
2. **Gateway validator**: re-checks the SQL after blanking literals, comments and quoted identifiers.
3. **Execution**: `READ ONLY` transaction (SQL Server: a transaction that is always rolled back, because it has no read-only mode), a statement time limit, hard row cap, optional `DbRole` (PostgreSQL).
4. **Result masker**: last line of defence, masks protected columns by name glob.

### Engine-wide policy (engine environment)

| Variable | Meaning |
|---|---|
| `ALLOWED_TABLES` | Comma list; everything else is invisible to every client |
| `HIDDEN_COLUMNS` | `table.column` entries removed from the prompt and refused in SQL |
| `PII_COLUMNS` | Extra column-name patterns to mask (globs) |
| `SECRET_COLUMNS` | Column-name globs that are hidden from **every** client, even with `CanViewPii` (password hashes, tokens, API keys, card numbers). Default list built in; empty turns it off |
| `COLUMN_VALUE_HINTS` | `true` (default): the model sees the distinct values of code-like columns (e.g. `Status` 0/1/2) from planner statistics, never rows; personal-data columns, keys and long values are excluded. `false` keeps them out |
| `SCHEMA_NOTES_FILE` | JSON of table/column descriptions, hidden columns and a business glossary (see `config/schema-notes.example.json`) |
| `RETRIEVAL_JOIN_BRIDGES` | Extra join-path tables added after retrieval (default 3) |

### Least-privilege database user

Run the gateway as a role that can only read. At startup (and on `/healthz`, check `db-privileges`) the app warns if the user is a superuser or can write; set `Security__RequireLeastPrivilegeDbUser=true` to refuse to start instead. In Docker use `QUERY_DB_USER` / `QUERY_DB_PASSWORD` (they default to the target DB credentials, which you should replace):

```sql
CREATE ROLE opspilot_reader LOGIN PASSWORD '...' NOSUPERUSER NOCREATEDB NOCREATEROLE;
GRANT CONNECT ON DATABASE yourdb TO opspilot_reader;
GRANT USAGE ON SCHEMA public TO opspilot_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO opspilot_reader;   -- or only the allowed tables
```

The AI engine only reads your database as well, so the same read-only role serves both services (in Docker, `QUERY_DB_USER` is used by both).

### Audit log

Every question writes one JSON line to `Audit:Path` (default `logs/audit-.log`): client, question, SQL, tables (from the parser, not from retrieval), row count, masked columns, outcome (`ok`, `clarification`, `blocked`, `failed`, `cancelled`, `error`) and duration.

### Tests

```bash
cd ai-engine && uv run pytest -q && uv run ruff check .      # engine
dotnet test tests/OpsPilotAI.Tests                           # gateway
# Postgres integration tests run when these are set (a superuser URL and a reader URL):
#   OPSPILOT_TEST_PG, OPSPILOT_TEST_PG_ADMIN
python scripts/e2e/run_e2e.py                                # full stack with a stub LLM
```

---

## API Endpoints

Every endpoint except `/healthz` and the API docs (`/scalar`, `/openapi/v1.json`) requires an `X-Api-Key` header.
Missing or invalid key → `401`. Rate limit exceeded → `429` with `Retry-After`.

### Production

| Method | Route | Rate limit | Description |
|--------|-------|------------|-------------|
| POST | `/api/data/upload?filename=orders.csv&replace=false` | api | File mode only, operator keys only. Raw file body (`.csv`, `.tsv`, `.xlsx`); answers the tables made (`tables[]`: name, rows, columns) and whether the schema index was rebuilt. `409` when a table exists (send `replace=true` to overwrite), `413` too big, `422` not a readable file |
| `POST` | `/api/query` | `ai` | Run a natural language query end-to-end |
| `POST` | `/api/query/stream` | `ai` | Same pipeline as server-sent events (`status` ... then one `result` or `error`); used by the chat UI |
| `GET` / `POST` / `DELETE` | `/api/saved`, `/api/saved/{id}` | `api` | Saved questions (own only). `POST /api/saved/literals` lists the constants of a SQL text; `POST /api/saved/{id}/run` runs one with parameter `values`, no model |
| `GET` / `POST` / `PUT` / `DELETE` | `/api/boards`, `/api/boards/{id}`, `GET /api/boards/{id}/run` | `api` | Boards: up to 12 saved questions, each run on its own |
| `POST` | `/api/glossary` | `api` | Teach a business definition (`CanCurate` clients only) |
| `GET` | `/boards` | none | The library page: saved questions, boards, print to PDF |
| `POST` | `/api/feedback` | `api` | Rate an answer `correct` / `wrong` (optional `correction`, `schemaVersion`, `model`); appended to `Feedback:Path` (default `logs/feedback.jsonl`) |
| `GET` | `/api/session` | `api` | Checks the API key only (never touches the AI engine or database); the chat's Connect button uses it |
| `GET` | `/api/setup` | operator | Setup checklist (gateway and engine checks, each with a fix). Other clients get 403 |
| `POST` | `/api/setup/test-connection` | operator | Test a pasted connection string once; returns reachability, stats, privilege finding, read-only role SQL and `.env` lines. Nothing is stored |
| `GET` | `/setup/` | none | The setup page (its API calls need an operator key) |
| `GET` | `/chat` | none | The chat UI (static page; its API calls still need `X-Api-Key`) |
| `GET` | `/healthz` | none | Health check (PostgreSQL + AI engine) |

**POST /api/query: request**
```json
{ "question": "How many films are in the Action category?" }
```

For a follow-up, add up to 5 earlier turns (oldest first); the question can then say "and their email?":
```json
{ "question": "and the Comedy category?",
  "history": [{ "question": "How many films are in the Action category?", "sql": "SELECT COUNT(*) ..." }] }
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
  "clarificationQuestion": null,
  "maskedColumns": [],
  "summary": "Count: 64",
  "contextQuestion": null,
  "schemaVersion": "a1b2c3d4e5f6",
  "model": "gemini-3.5-flash-lite"
}
```

`summary` is one line built by code from the rows (never by the model), so it cannot state a number that is not in the result. `contextQuestion` names the earlier question a follow-up was understood against. `schemaVersion` fingerprints the schema the SQL was written for; send it back with feedback.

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
    │   ├─ embed question, top-K tables by cosine similarity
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
| The engine keeps its own state in a local SQLite file | Your database stays read only: no extension, no table of ours in it. At a few thousand tables an exact cosine scan takes milliseconds |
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
- The index is built by the first question. If it keeps failing, `POST /diagnostics/populate-vector-db` shows why (usually the embedding API key or model).

**Answers got worse after you changed `EMBEDDING_MODEL` or `EMBEDDING_DIMENSIONS`**
- Embeddings of two models cannot be compared. The schema index rebuilds itself, but earlier verified examples were embedded with the old model and are ignored until they are re-taught.

**Engine can't connect to a database on this machine**
- Use `TARGET_DB_HOST=host.docker.internal`, not `localhost` (inside a container, `localhost` is the container).
- For PostgreSQL installed on Windows, allow remote connections (`listen_addresses`, `pg_hba.conf`) and restart it.

**`/healthz` reports `Degraded`**
- The gateway is up but the AI engine is unreachable or its database check fails. Check `docker compose logs ai-engine`.

**Chat says "The AI model is busy or unreachable" (503)**
- The model provider is overloaded or rate limiting you (common on free tiers and preview models). The engine tells you quickly instead of retrying for a minute.
- Switch `LLM_MODEL` to a stable (non-preview) model, or set `LLM_FALLBACK_BASE_URL` / `LLM_FALLBACK_API_KEY` / `LLM_FALLBACK_MODEL` to a second provider that takes over automatically. Check `docker compose logs ai-engine` for the provider's own message.

**LLM timeouts with a local model**
- Raise the engine's `LLM_TIMEOUT_SECONDS` and the gateway's `AiEngine:TimeoutSeconds` together.

**Requests hang for minutes with a hosted API (e.g. Gemini)**
- A healthy hosted model answers in seconds; a stuck call waits for the full timeout and is then retried. Set `LLM_TIMEOUT_SECONDS=20` in `.env` so stuck calls fail fast.
- Check `docker compose logs ai-engine` for the provider's error.

**Gemini errors**
- `429` with `limit: 0`: your key's free tier has no quota for that model. Use a model your tier allows, or enable billing.
- `503` "high demand": Google's servers are overloaded. It's temporary; retry later.

**`localhost:8080` shows "Not Found"**
- The gateway is published on port `5010` (`APP_PORT`); `8080` is only the container's internal port.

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
