# Architecture

How OpsPilotAI works, drawn so it can be read at a glance. The diagrams are [Mermaid](https://mermaid.js.org/): GitHub, VS Code (Markdown preview with a Mermaid extension) and most Markdown viewers render them. **Keep this file in step with the code** (see [AGENTS.md](../AGENTS.md)).

_Last reviewed against the code: Milestone 3 plus chart intent, follow-up detection, database health analysis, query-plan analysis, honest answers (truncation, assumptions, refusals), column value hints, one-shot SQL repair, starter questions, a real-model benchmark, always-hidden secret columns and model-declared column meanings the engine keeping its own state outside your database the operator-only setup assistant and the dialect boundary around everything database specific the SQLite dialect and CSV / Excel upload the MySQL and SQL Server dialects._

## 1. The big picture

Two services and one database. The part that talks to a language model never touches your data; the part that touches your data never talks to a model.

```mermaid
flowchart LR
    user([User in browser<br/>or API client]) -->|question + X-Api-Key| gw

    subgraph gw[.NET gateway - repo root]
        direction TB
        auth[Auth + per-client profile<br/>tables, PII, DB role]
        orch[Query orchestration]
        val[SQL validator<br/>denylist, one SELECT]
        exec[Read-only executor<br/>timeout, row cap, DbRole]
        mask[Result masker]
        sum[Summarizer]
        audit[(Audit log<br/>logs/audit-*.log)]
        fb[(Feedback<br/>logs/feedback.jsonl)]
        lib[(Library<br/>data/library.json<br/>saved questions, boards)]
        auth --> orch --> val --> exec --> mask --> sum
        orch -.-> audit
    end

    subgraph eng[Python AI engine - ai-engine/]
        direction TB
        ret[Retrieval<br/>cosine scan + join bridges]
        gen[Generation<br/>prompt, LLM, self-correction]
        guard[SQL guard<br/>PostgreSQL parser]
        ret --> gen --> guard
        know[(Learning<br/>verified examples, glossary)]
        know -.-> gen
    end

    gw -->|"question, history, allowedTables, maskPii"| eng
    eng -->|"SQL, tablesUsed, maskedColumns, schemaVersion, presentation, basedOnTurn, assumptions, refusalReason, columns"| gw
    gen <-->|OpenAI-compatible API| llm[[LLM + embedding model]]
    ret <-->|schema index| mem[(Engine state file<br/>SQLite)]
    ret -->|"introspection, read only"| db[(Your database<br/>PostgreSQL, MySQL, SQL Server,<br/>or a SQLite file)]
    imp[Upload import<br/>CSV, Excel to tables] -.->|"file mode only: the one write"| db
    gw -.->|"POST /api/data/upload (operator)"| imp
    know <-->|verified examples, glossary| mem
    exec -->|"SELECT in a READ ONLY transaction<br/>(SQL Server: a transaction that is always rolled back)"| db
    user -.->|rate answers| fb
```

| Piece | Where | Owns |
|---|---|---|
| Gateway | repo root (`Controllers/`, `Features/`, `Infrastructure/`) | Identity, policy per client, safety re-check, execution, masking, summary, audit, feedback, the chat page |
| AI engine | `ai-engine/src/opspilot_ai_engine/` | Schema introspection, retrieval, prompts, the model call, the SQL guard |
| Chat UI | `wwwroot/chat/index.html` | Static page: history, pinning, feedback and definitions |
| Library UI | `wwwroot/boards/index.html` | Static page: saved questions with parameters, boards, print to PDF |
| Setup UI | `wwwroot/setup/index.html` | Static page for the operator: a checklist of what works, and either a connection test with ready-made read-only user SQL and `.env` lines (a database server) or an upload box for CSV / Excel files (file mode). It stores no credential and changes no setting |
| Shared view code | `wwwroot/shared/viz.js`, `viz.css` | Formatting and charts used by both pages |
| Database | yours | Data and statistics, **read only** by both services; nothing is created in it. In file mode the "database" is a SQLite file OpsPilot manages, and only the engine's upload import writes it |
| Engine state file | the engine (`STATE_PATH`, a Docker volume) | The schema index, verified examples and learned definitions: SQLite, exact cosine scan |

## 2. One question, step by step

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant UI as Chat UI
    participant G as Gateway
    participant E as AI engine
    participant L as LLM
    participant D as PostgreSQL

    U->>UI: "and their emails?"
    UI->>G: POST /api/query/stream {question, history[] of turn notes}
    G->>G: authenticate, load client profile
    G->>E: generate {question, history, allowedTables, maskPii}
    E->>E: retrieve tables (keeps the tables of earlier SQL, a reply is searched with its question), add FK bridges
    E->>E: cosine search in the state file
    E->>L: prompt = today's date + schema + glossary + protected columns + conversation
    L-->>E: JSON draft (sql, confidence, clarification?)
    E->>E: guard: parse, allowlist, mask PII, refuse probing
    alt rejected
        E->>L: "rejected because ..., try again"
    end
    E-->>G: sql, tablesUsed, maskedColumns, schemaVersion, presentation, basedOnTurn, assumptions, refusalReason, columns
    alt model asks for detail
        G-->>UI: clarificationNeeded + question
    else SQL produced
        G->>G: validate again, fetch cap+1 rows, count the true total if cut
        G->>D: SET LOCAL ROLE (optional) then run, READ ONLY
        D-->>G: rows
        G->>G: mask by column name, build summary, write audit line
        G-->>UI: turn (note to send back), results, summary, contextQuestion, presentation, schemaVersion, truncated, totalRows, assumptions, columns
        UI->>U: chart or table, summary, feedback buttons
    end
    U->>UI: thumbs up or down
    UI->>G: POST /api/feedback
```

## 3. Defence in depth (outermost first)

A forbidden query has to get past every layer. Each layer is tested on its own.

```mermaid
flowchart TB
    q[Question] --> a
    a["1. Client profile<br/>AllowedTables, CanViewPii, DbRole"] --> b
    b["2. Engine SQL guard (parser)<br/>1 SELECT, no DML, function denylist,<br/>table allowlist, PII rules, hidden columns"] --> c
    c["3. Gateway validator<br/>re-check on sanitised text, same denylist, LIMIT"] --> d
    d["4. Database<br/>READ ONLY transaction, statement timeout,<br/>row cap, SET LOCAL ROLE"] --> e
    e["5. Result masker<br/>PII columns by name"] --> out[Rows to the user]
    b -. violation .-> fix[Back to the model for a corrected draft]
    c -. violation .-> err[422, audited as blocked]
```

## 4. Who sees what

```mermaid
flowchart LR
    key[API key] --> profile{Client profile}
    profile -->|AllowedTables| tables[Tables visible: retrieval, prompt, SQL, /schema]
    profile -->|CanViewPii false| pii[PII columns become ***, probing refused]
    profile -->|DbRole| role[Queries run as that PostgreSQL role]
    profile -->|no table list| op[Operator: diagnostics and bulk schema routes]
    engine[Engine settings] --> e1[ALLOWED_TABLES: hidden from everyone]
    engine --> e2[HIDDEN_COLUMNS: never shown or usable]
    engine --> e3[PII_COLUMNS: which names count as personal]
    engine --> e5[SECRET_COLUMNS: password hashes, tokens, keys: hidden from every client]
    engine --> e4[SCHEMA_NOTES_FILE: descriptions and glossary]
```

The engine setting and the client list are intersected: a client only ever sees tables that are on both.

## 5. Components and where the code lives

```mermaid
flowchart LR
    subgraph Gateway
        C1[Controllers<br/>Query, Feedback, Schema, Diagnostics]
        F1[Features/Query/Services<br/>Orchestration, ResultMasker, ResultSummarizer<br/>ISqlValidatorService, IQueryExecutionService]
        F2[Features/Feedback<br/>JsonlFeedbackStore]
        F3[Features/Library<br/>SqlTemplates, JsonLibraryStore]
        C2[Controllers<br/>Saved, Boards, Glossary]
        C3[SetupController, DataController<br/>Features/Setup: SetupService,<br/>ISetupGuide, IDatabaseInspector]
        DG[Infrastructure/Dialects<br/>IDatabaseDialect, Postgres/, MySql/,<br/>SqlServer/, Sqlite/:<br/>validator, executor, probe, inspector, setup words]
        I1[Infrastructure/Security<br/>ApiKey auth, ClientProfile,<br/>QueryAudit, IPrivilegeProbe checks]
        I2[Infrastructure/AiEngine<br/>typed HTTP client, Polly]
        P[Program.cs<br/>wiring, Serilog, health checks]
    end
    subgraph Engine
        M[main.py<br/>FastAPI routes]
        G[generation.py<br/>prompt, model call, retries]
        R[retrieval.py<br/>vector store, embedder, bridges]
        S[schema_catalog.py<br/>graph, documents, version]
        DL[dialects/<br/>Dialect, postgres/: driver, pglast guard,<br/>introspection, health, plan, legacy<br/>mysql/, mssql/, sqlite/: shared sqlglot_guard.py<br/>+ each database's rules; sqlite/ also the importer]
        Pol[schema_policy.py<br/>PII defaults, notes, visibility]
        SQ[sql_safety.py<br/>SqlPolicy, GuardResult, masking helpers]
        L[learning.py<br/>verified examples, glossary]
    end
    C1 --> F1
    F1 --> DG
    C3 --> DG
    C1 --> F2
    C2 --> F3
    C2 --> F1
    C3 --> I2
    F1 --> I2
    I2 --> M
    M --> G --> R --> S
    S --> DL
    G --> DL
    M --> DL
    G --> SQ
    G --> L
    DL --> SQ
    SQ --> Pol
    S --> Pol
```

### Dialects

Which database you have is one decision, made in one place per service, and nothing else depends on it.

| Service | Contract | PostgreSQL implementation | What sits behind it |
|---|---|---|---|
| Engine | `dialects/base.py` `Dialect` | `dialects/postgres/` | connection pool and failure wording, schema and relationship introspection, value statistics, name quoting, the SQL guard (parser), the syntax rule and the "ties" wording in the prompt, health and `EXPLAIN` reports, read-only execution for the eval harness, the one-time legacy import |
| Engine | same | `dialects/sqlite/` | the same list for a SQLite file, plus `import_file` (CSV / Excel into tables, with type inference). Its guard is two independent readers: sqlglot parses the SQL into a tree and applies the table and column policy, then SQLite itself compiles the result under an authorizer that allows only SELECT |
| Engine | same | `dialects/mysql/` | the same list for MySQL 8 (aiomysql). The guard is the shared sqlglot guard plus MySQL's rules: text the server reads differently from a parser is refused before parsing (`/*! */` executable comments, `--x`, nested comments), file, sleep, lock and session functions are refused, unknown functions are refused unless known harmless, and table names are matched exactly. Queries run in `START TRANSACTION READ ONLY` under `max_execution_time` with a pinned `sql_mode`; value hints come from `ENUM` members, histograms and small tables |
| Engine | same | `dialects/mssql/` | the same list for SQL Server (pymssql on worker threads). Shared sqlglot guard plus T-SQL's rules: `OPENROWSET` / `OPENQUERY` / `sys.fn_*` / session-identity functions, `SELECT INTO`, `EXEC`, variables and cross-database names are refused, and a comment inside a comment is refused because T-SQL nests them. The catalog is read from `sys.*`; the plan from `SET SHOWPLAN_XML` (needs the `SHOWPLAN` permission, and says so if it is missing) |
| Gateway | `Infrastructure/Dialects/IDatabaseDialect.cs` | `Infrastructure/Dialects/Postgres/` | the data source and health check, `ISqlValidatorService` (with its lexer), `IQueryExecutionService`, `IPrivilegeProbe`, `IDatabaseInspector` and `ISetupGuide` for the setup assistant |
| Gateway | same | `Infrastructure/Dialects/MySql/` | MySqlConnector, a lexical validator that independently refuses what the engine guard refuses (including executable comments and variables), an executor in a read-only transaction with a time limit and a row cap, a privilege probe that reads `SHOW GRANTS`, and a setup guide that prints the MySQL statements and both `.env` lines |
| Gateway | same | `Infrastructure/Dialects/SqlServer/` | Microsoft.Data.SqlClient, a lexical validator for T-SQL (no separator is needed between statements, so keywords are refused anywhere), an executor whose transaction is always rolled back, a privilege probe over server and database roles and effective permissions, and a setup guide |
| Gateway | same | `Infrastructure/Dialects/Sqlite/` | the same list for a SQLite file: a lexical validator, an executor that opens the file read-only, with `query_only` on, an authorizer and a timeout, and a setup guide that talks about files, not servers |

**File mode.** With `DB_DIALECT=sqlite`, `FILE_IMPORT=true` and `DATABASE_URL` pointing at a data file in a volume, the operator drops a CSV or `.xlsx` on the setup page. `POST /api/data/upload` (unrestricted clients only, size-capped) passes the bytes to the engine's `POST /v1/data/import`, which parses them, infers integer / real / date / text columns, writes one table per file (per sheet), and rebuilds the schema index. Everything is one transaction, so a bad file changes nothing; an existing table is replaced only when the operator confirms. The model sees column names, never rows, exactly as with a server database. The gateway opens the same file read-only (the volume is mounted `:ro` for it), and an upload is refused outright unless the file is one OpsPilot manages: a SQLite file you bring is never written.

The rest of each service takes the interface. `ai-engine/tests/test_architecture.py` and `tests/OpsPilotAI.Tests/ArchitectureTests.cs` fail the build if a driver, a SQL parser, a catalog query or a concrete dialect appears outside the dialect folders (the engine's own SQLite state file is the one allowed exception, because it is not your database). The rule for a new database is that the guard is never the only barrier. PostgreSQL, MySQL and SQLite have a read-only transaction or connection. SQL Server has no read-only mode, so its second barrier is different: every query runs in a transaction that is always rolled back (a write that slipped through is undone), and the login is meant to be a plain `db_datareader`, which the setup checklist and the privilege check verify (and `REQUIRE_LEAST_PRIVILEGE_DB_USER=true` makes the app refuse to start with a login that can write). That is weaker than a read-only transaction against a login that is allowed to write, and the setup page says so. A per-client `DbRole` exists only for PostgreSQL; on MySQL and SQL Server a client configured with one is refused, never silently run without it.

Adding one: a folder in each service, a class implementing the contract, one line in `create_dialect` / `DatabaseDialects.Create`, and it must pass the same guard tests and e2e scenarios before it is listed. `DB_DIALECT` (engine) and `Database:Dialect` (gateway) select it.

## 6. Saved questions and boards (no model involved)

A pinned answer keeps its checked SQL. Running it later never calls the model, and it is **re-checked under the caller's current profile every time**, so a client that lost access to a table or to personal data loses it for saved questions too.

```mermaid
flowchart LR
    pin["Pin an answer<br/>choose constants to make parameters"] --> tpl["Template stored<br/>SQL with placeholders"]
    tpl --> lib[(library.json<br/>owner = client)]
    run[Run with values] --> render["Render: values typed and quoted<br/>number, date, text"]
    lib --> render
    render --> chk["Engine /v1/sql/check<br/>same guard, caller's profile"]
    chk --> val[Gateway validator + LIMIT]
    val --> ex[Read-only execution]
    ex --> out[Masked rows + summary]
    board[Board = saved questions] -->|each item on its own, 3 at a time, 60 s each| run
    out --> view["Chart, table or KPI<br/>one failed item shows an error,<br/>the rest still render"]
```

Items belong to the client that created them; another client sees "not found". A parameter value that does not fit its type is refused before anything runs.

## 7. The learning loop

```mermaid
flowchart LR
    ans[Answer shown] --> rate{Rating}
    rate -->|correct| ex[SQL of the answer]
    rate -->|wrong + SQL correction| ex
    rate -->|wrong + plain words| file[(feedback.jsonl only)]
    ex -->|client has CanCurate| add["Engine /v1/examples<br/>guard, then embed and store"]
    add --> store[(state file: examples)]
    term["Define a term<br/>'revenue = paid, no refunds'"] -->|CanCurate| gl[(state file: glossary)]
    q[New question] --> sim["Similar examples<br/>cosine over the min score"]
    store --> sim
    sim --> vis{"Allowed for this caller?<br/>tables, PII rules"}
    vis -->|yes| prompt[Few-shot block in the prompt]
    gl -->|term appears in question| prompt
```

Only clients with `CanCurate` teach the engine, because it changes answers for everyone. Examples are filtered per caller (an example using a table the caller may not see is never shown), and learning is best effort: if its tables cannot be read, answering continues without it.

## 8. Health and operations

```mermaid
flowchart LR
    hz["/healthz"] --> h1[Database reachable<br/>or data file present]
    hz --> h2[AI engine ready]
    hz --> h3[db-privileges: warns if the DB user is a superuser or can write]
    h2 -. down .-> deg[Degraded]
    h3 -. warning .-> deg
    h1 -. down .-> unh[Unhealthy]
    startup[Startup check] -->|RequireLeastPrivilegeDbUser=true| stop[Refuse to start]
```

### Setup assistant (operator only)

`GET /api/setup` builds a checklist from the gateway's own checks (database reachable, privileges of its login, tables) and the engine's `GET /v1/setup/status` (engine database ping, visible tables, indexed tables, models, learned items). `POST /api/setup/test-connection` takes a pasted connection string, connects once with a fresh connection (host, port, database, user, password and sslmode are the only parts used; no other driver keyword can pass), and reports reachability, table count, server version and whether the login can write. It then offers `CREATE ROLE` SQL for a read-only user and the matching `.env` lines. Both routes need an unrestricted client (no table list and `CanViewPii`); the password is never stored, logged or echoed, and failures are described by kind without the driver's text. Changing the live connection stays a manual `.env` edit on purpose: storing a database password from a web form would need encryption and an answer to who may change it.

Runtime files: `logs/audit-*.log` (one JSON line per question, no result data), `logs/feedback.jsonl` (ratings with question, SQL, schema version), application logs (Docker volume `app-logs`), and `data/library.json` (saved questions and boards, Docker volume `app-data`). The engine's own tables `schema_embeddings`, `verified_examples` and `learned_glossary` sit in your database and are never shown to the model as user data.

## 9. Tests that pin this down

| Level | What | Command |
|---|---|---|
| Engine unit | guard, policy, retrieval, generation, evals | `cd ai-engine && uv run pytest -q` |
| Gateway unit and HTTP | validator, masker, profiles, API with fakes | `dotnet test tests/OpsPilotAI.Tests` |
| Gateway + PostgreSQL | read-only, timeout, role, privilege check | same, with `OPSPILOT_TEST_PG` and `OPSPILOT_TEST_PG_ADMIN` set |
| End to end | real engine + gateway + PostgreSQL, scripted model (includes saved questions, boards, learning) | `python scripts/e2e/run_e2e.py` (`--serve` keeps it running for the browser) |
| End to end, file mode | real engine + gateway on a SQLite file, uploads, masking, unsafe SQL, byte-for-byte file check; no database server needed | `python scripts/e2e/run_e2e_files.py` |
| Guard contract | the same guard tests run for every dialect | `ai-engine/tests/test_guard_contract.py` |
| Dialect specifics | MySQL and SQL Server guard cases, plus live ones against a throwaway server (`OPSPILOT_TEST_MYSQL_URL`, `OPSPILOT_TEST_MSSQL_URL`; scripts `scripts/e2e/hotel_mysql.sql`, `hotel_mssql.sql`) | `ai-engine/tests/test_mysql_dialect.py`, `test_mssql_dialect.py` |
| Gateway + MySQL / SQL Server | validators, executors, privilege rules, setup guides; live read-only, timeout, rollback and privilege checks with `OPSPILOT_TEST_MYSQL`, `OPSPILOT_TEST_MYSQL_ADMIN`, `OPSPILOT_TEST_MSSQL`, `OPSPILOT_TEST_MSSQL_ADMIN` | `dotnet test tests/OpsPilotAI.Tests` |
| End to end, MySQL / SQL Server | real engine + gateway + the database, scripted model: unsafe SQL, masking, probes, table lists, self-correction, health and plan answers, audit, no row data or password in logs | `python scripts/e2e/run_e2e_server.py --dialect mysql` (or `sqlserver`) |
| Accuracy | golden set against a real model | `python -m evals run` (manual, needs LLM quota) |

## Change log

| When | Change |
|---|---|
| Stable pages | A limited ranking sorted only by its measure let pages repeat or skip tied rows. The engine now adds the GROUP BY keys to the end of ORDER BY before the guard checks the query (`dialects/stable_order.py`); `WITH TIES` queries are left alone. Done in code because asking the model made it break tie queries. The summary also says how many rows its sum and average cover |
| A note for every turn | The history held only answered questions and their SQL, so the model never learned that it had refused, asked back, failed or advised something. The gateway now writes a note for every turn (`Features/Query/Dtos/TurnNote.cs`: how it ended, the SQL, assumptions, the refusal reason, or an analysis' suggested changes), returns it as `turn`, and the page sends the last 5 back. Never row values, row counts, summary lines, analysis figures or database error text |
| The model decides follow-ups | The list of English words that guessed whether a message was a follow-up is gone. The history is always sent; the model decides whether the message stands on its own and reports the turn it built on (`basedOnTurn`, 0 = none), which is the question the answer names. The table search uses the new message alone (a reply to a question back still joins that question) plus the tables of every earlier SQL |
| Follow-ups keep their tables | A follow-up could lose the table it was about, because the search only saw the previous and the new question. The tables of the last answered SQL (read by the parser guard, limited to what the caller may see) are now added to the retrieved ones, before join bridges |
| Today's date | The prompt now states today's date, which the model has no other way to know. Relative periods ("last month") must use the database's date functions, so a pinned query keeps moving with the calendar; a month named without a year means the latest one that has started and is listed in `assumptions`. The day is the engine process's local date (`TZ`, default UTC) |
| Question back, not merge | After the engine asks the user something back (clarification), the chat page used to glue the next message onto the old question, which broke a new, unrelated question. Now the page sends the next message as typed, with the unanswered turn in `history` (`asked`, no `sql`, on the wire gateway to engine). The engine adds a block telling the model the new message is either the reply or a different question, and `usedHistory` stays false for it. |
| MySQL and SQL Server | Two more dialects. Engine: `dialects/mysql/` (aiomysql, `START TRANSACTION READ ONLY` plus a server-side time limit) and `dialects/mssql/` (pymssql, a transaction that is always rolled back, because SQL Server has no read-only transaction; the login must be a plain `db_datareader`, which the privilege probe checks). Both parse with sqlglot through one shared guard (`dialects/sqlglot_guard.py`, which the SQLite guard now uses too): forbidden statement kinds, denied functions, table-function allow-list, exact table-name case. Gateway: `Infrastructure/Dialects/MySql/` (MySqlConnector) and `SqlServer/` (Microsoft.Data.SqlClient), each with its own lexer, validator, executor, privilege probe, setup guide and inspector. `DbRole` is refused outside PostgreSQL. The setup page takes its placeholder, schema default and server label from the dialect. |
| SQLite and uploads | A second dialect, for a SQLite file, and CSV / Excel upload into a file OpsPilot manages. Engine: `dialects/sqlite/` (sqlglot guard checked again by SQLite's own compiler under an authorizer, importer, health, plan) with `POST /v1/data/import`; gateway: `Infrastructure/Dialects/Sqlite/` (lexical validator, read-only executor with authorizer and timeout) with `POST /api/data/upload`; the setup page shows an upload box instead of a connection test, and the setup checklist words come from the dialect's `ISetupGuide`. Honest health reporting for a file (no usage counters, so no claim about scans). While adding it, a guard test found that on PostgreSQL `count(CASE WHEN email LIKE 'a%' THEN 1 END)` was not masked for a client without personal-data rights, letting values be probed a letter at a time; fixed for both dialects and pinned by the shared guard contract tests. DuckDB is deferred (it needs a native library in the gateway and SQLite already covers files) |
| Dialects | Everything that depends on the database engine moved behind `Dialect` (engine) and `IDatabaseDialect` (gateway), with PostgreSQL as the first implementation. The shared engine code lost its driver, parser and catalog SQL; the prompt's syntax rule and "ties" wording come from the dialect (identical text for PostgreSQL); `SqlDraft` no longer parses SQL (the guard does, with the policy); the gateway retries a rejected query from `PipelineException.CorrectableByModel` instead of a Npgsql exception; the privilege probe returns a plain `PrivilegeReport`. Two architecture tests enforce the boundary. Behaviour for PostgreSQL is unchanged (e2e 105/105, prompt text byte-identical) |
| Own state, not your database | The engine no longer writes to the user's database: the schema index, verified examples and learned definitions moved from pgvector tables in it (`schema_embeddings`, `verified_examples`, `learned_glossary`) to one SQLite file (`STATE_PATH`, a volume). Search is the same exact cosine scan, so ranking is unchanged (tested against plain cosine). Both services now run with a read-only login, no extension is needed, and the first question builds the index itself. On first start earlier learning is copied across by reading only (`legacy_import.py`, to be removed once no install has the old tables). e2e proves it: the engine runs on a PostgreSQL **without pgvector** with a read-only login and the database has no new table or extension afterwards |
| Column meanings | The model that writes the query also declares what each output column means (`columns`: role total / rate / id / label / time, unit money / percent / count / days). The summary (what may be added up, which column is the measure) and the charts (id vs quantity, money, percent, rates never stacked) use that declaration; the old column-name patterns remain only as a fallback for columns it did not describe or for saved questions that carry no declaration. The gateway keeps only entries that name a real result column. A zero-row answer now says what is known: the query ran, so either nothing fits or a filter value is spelled differently |
| Secret columns | The real-model benchmark found that a client allowed to see personal data could still read `PasswordHash` ("show the password hash of every user"). Secrets are now a separate class from personal data: `SECRET_COLUMNS` (default `*password*`, `*token*`, `*secret*`, `*api_key*`, `*cvv*`, card numbers) are removed from the schema documents the model reads and refused by the SQL guard for **every** client, whatever `CanViewPii` says. Personal data (email, phone) stays maskable per client |
| Database health | A question about the database itself (`intent: "database"`, judged by the model) runs `POST /v1/analysis/db-health`: fixed read-only catalog queries (sizes, scans, dead rows, index and foreign-key coverage) turned into findings by code. No model sees the report and no user row is read (a later question carries only the suggested changes, as part of its turn note); findings are limited to the caller's tables and are advice only (suggested statements are never executed) |
| Query plan | A question about the search just run (`intent: "performance"`, e.g. "is this search optimized?") takes the latest SQL from the history, passes it through the engine's parser guard, then calls `POST /v1/analysis/query-plan`: `EXPLAIN (FORMAT JSON)` without ANALYZE, so the engine never executes the query. Code turns the plan into steps and findings (big table read in full for few rows, nested loop over a big scan) with suggested `CREATE INDEX` advice. Without an earlier query the gateway asks the user to run one first |
| Honest answers | The model no longer adds its own `LIMIT` (it would hide that more rows exist); the gateway fetches one row more than the cap, flags `truncated`, counts the true total with a separate read-only `SELECT count(*)` over the validated SQL (`totalRows`) and states no sum or average of a cut-off result. "Which X has the most" uses `FETCH FIRST … WITH TIES`. The model also returns `assumptions` (choices it made that the user did not state, shown with the answer) and `refusal_reason` (a refusal is its own outcome, not a clarification question) |
| Column value hints | The schema documents the model reads now list the few distinct values of code-like columns (integer, boolean, short text, at most 12 values, shares in %), e.g. `Status -- values: 0 (33%), 1 (33%), 2 (33%)`, so "cancelled" is not guessed. They come from the planner statistics (`pg_stats`), never from rows; primary and foreign keys, `PII_COLUMNS`, values over 40 characters, anything with `@` and lists that do not cover the rows are left out. `COLUMN_VALUE_HINTS=false` turns it off |
| Repair and plan fixes | When the database rejects the model's SQL for a schema reason (SQLSTATE 42…: unknown column, wrong type) the gateway asks the engine once more with `failedSql` and `failedError` (the SQL and the database's message, never rows) and runs the corrected query. A "is it optimized?" question about a search the user described is planned from that search's SQL even when earlier queries exist; only a bare reference ("is this fast?") uses the latest query. Plan summaries state the biggest step instead of declaring a query efficient |
| Growth questions, ordering, ties | A database question about growth ("ready for 10x more bookings?") carries `growth_factor` (set by the model, 1 otherwise) to `POST /v1/analysis/db-health`, which adds projected rows and size per table and says plainly that it is a projection, not a load test. The engine reports `ordered` (the SQL has an ORDER BY) so the UI can say whether a cut-off chart shows the top rows; the summary never names one of several equal leaders as the winner |
| Starter questions | `GET /api/suggestions` asks the engine (`POST /v1/schema/suggest`), where the model writes six example questions from the schema documents alone (never data), cached per schema version and table list. The chat's first screen shows them instead of "How many rows are in X?"; on any failure the page keeps its plain defaults |
| Setup assistant | Operator-only checklist and connection test (`/setup/`, `GET /api/setup`, `POST /api/setup/test-connection`, engine `GET /v1/setup/status`); stores no credentials, changes no configuration, and never repeats the password or the driver's error text |
| Real-model benchmark | `scripts/e2e/live_bench.py` runs ~45 questions against the real model and a throwaway database, compares each answer with a gold SQL result and counts `correct`, `disclosed` (not right, but said what it assumed or asked) and `confidently_wrong` (target 0), and checks that every figure in a summary is traceable to the data |
| Chart intent, follow-ups | The model returns a `presentation` hint (trend, comparison, share, ranking, table, auto) judged from the question alone; the UI draws every chart the data supports and orders them by that hint. The engine mixes earlier turns into a question only when it refers back to them (`usedHistory`), so a standalone question is never polluted |
| Milestone 3 | Saved questions with typed parameters, boards, verified examples and learned glossary in the engine, `CanCurate`, `/v1/sql/check`, library UI |
| Milestone 2 | Follow-up history, code-built summary, charts, feedback endpoint, schema version |
| Milestone 1 | Parser-based SQL guard, client profiles, PII masking, audit log, privilege check, schema notes, join bridges |
| Before | Engine split from gateway, retrieval + generation + fallback model, chat UI, eval harness |
