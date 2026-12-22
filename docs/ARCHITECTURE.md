# Architecture

How OpsPilotAI works, drawn so it can be read at a glance. The diagrams are [Mermaid](https://mermaid.js.org/): GitHub, VS Code (Markdown preview with a Mermaid extension) and most Markdown viewers render them. **Keep this file in step with the code** (see [AGENTS.md](../AGENTS.md)).

_Last reviewed against the code: Milestone 2 (security, follow-ups, charts, feedback)._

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
        auth --> orch --> val --> exec --> mask --> sum
        orch -.-> audit
    end

    subgraph eng[Python AI engine - ai-engine/]
        direction TB
        ret[Retrieval<br/>pgvector + join bridges]
        gen[Generation<br/>prompt, LLM, self-correction]
        guard[SQL guard<br/>PostgreSQL parser]
        ret --> gen --> guard
    end

    gw -->|"question, history, allowedTables, maskPii"| eng
    eng -->|"SQL, tablesUsed, maskedColumns, schemaVersion"| gw
    gen <-->|OpenAI-compatible API| llm[[LLM + embedding model]]
    ret <-->|schema_embeddings| db[(Your PostgreSQL)]
    exec -->|SELECT in a READ ONLY transaction| db
    user -.->|rate answers| fb
```

| Piece | Where | Owns |
|---|---|---|
| Gateway | repo root (`Controllers/`, `Features/`, `Infrastructure/`) | Identity, policy per client, safety re-check, execution, masking, summary, audit, feedback, the chat page |
| AI engine | `ai-engine/src/opspilot_ai_engine/` | Schema introspection, retrieval, prompts, the model call, the SQL guard |
| Chat UI | `wwwroot/chat/index.html` | One static file: charts, formatting, history, feedback buttons |
| Database | yours | Data (read by the gateway) and the `schema_embeddings` index (written by the engine) |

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
    UI->>G: POST /api/query/stream {question, history[]}
    G->>G: authenticate, load client profile
    G->>E: generate {question, history, allowedTables, maskPii}
    E->>E: retrieve tables (last question joins the search), add FK bridges
    E->>D: vector search in schema_embeddings
    E->>L: prompt = schema + glossary + protected columns + conversation
    L-->>E: JSON draft (sql, confidence, clarification?)
    E->>E: guard: parse, allowlist, mask PII, refuse probing
    alt rejected
        E->>L: "rejected because ..., try again"
    end
    E-->>G: sql, tablesUsed, maskedColumns, schemaVersion
    alt model asks for detail
        G-->>UI: clarificationNeeded + question
    else SQL produced
        G->>G: validate again, enforce LIMIT
        G->>D: SET LOCAL ROLE (optional) then run, READ ONLY
        D-->>G: rows
        G->>G: mask by column name, build summary, write audit line
        G-->>UI: results, summary, contextQuestion, schemaVersion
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
    engine --> e4[SCHEMA_NOTES_FILE: descriptions and glossary]
```

The engine setting and the client list are intersected: a client only ever sees tables that are on both.

## 5. Components and where the code lives

```mermaid
flowchart LR
    subgraph Gateway
        C1[Controllers<br/>Query, Feedback, Schema, Diagnostics]
        F1[Features/Query/Services<br/>Orchestration, Validator, SqlLexer,<br/>Execution, ResultMasker, ResultSummarizer]
        F2[Features/Feedback<br/>JsonlFeedbackStore]
        I1[Infrastructure/Security<br/>ApiKey auth, ClientProfile,<br/>QueryAudit, DbPrivilegeCheck]
        I2[Infrastructure/AiEngine<br/>typed HTTP client, Polly]
        P[Program.cs<br/>wiring, Serilog, health checks]
    end
    subgraph Engine
        M[main.py<br/>FastAPI routes]
        G[generation.py<br/>prompt, model call, retries]
        R[retrieval.py<br/>vector store, embedder, bridges]
        S[schema_catalog.py<br/>introspection, documents, version]
        Pol[schema_policy.py<br/>PII defaults, notes, visibility]
        SQ[sql_safety.py<br/>parser based guard]
    end
    C1 --> F1
    C1 --> F2
    F1 --> I2
    I2 --> M
    M --> G --> R --> S
    G --> SQ
    SQ --> Pol
    S --> Pol
```

## 6. Health and operations

```mermaid
flowchart LR
    hz["/healthz"] --> h1[PostgreSQL reachable]
    hz --> h2[AI engine ready]
    hz --> h3[db-privileges: warns if the DB user is a superuser or can write]
    h2 -. down .-> deg[Degraded]
    h3 -. warning .-> deg
    h1 -. down .-> unh[Unhealthy]
    startup[Startup check] -->|RequireLeastPrivilegeDbUser=true| stop[Refuse to start]
```

Runtime files: `logs/audit-*.log` (one JSON line per question, no result data), `logs/feedback.jsonl` (ratings with question, SQL, schema version), application logs. In Docker they live in the `app-logs` volume.

## 7. Tests that pin this down

| Level | What | Command |
|---|---|---|
| Engine unit | guard, policy, retrieval, generation, evals | `cd ai-engine && uv run pytest -q` |
| Gateway unit and HTTP | validator, masker, profiles, API with fakes | `dotnet test tests/OpsPilotAI.Tests` |
| Gateway + PostgreSQL | read-only, timeout, role, privilege check | same, with `OPSPILOT_TEST_PG` and `OPSPILOT_TEST_PG_ADMIN` set |
| End to end | real engine + gateway + PostgreSQL, scripted model | `python scripts/e2e/run_e2e.py` (`--serve` keeps it running for the browser) |
| Accuracy | golden set against a real model | `python -m evals run` (manual, needs LLM quota) |

## Change log

| When | Change |
|---|---|
| Milestone 2 | Follow-up history, code-built summary, charts, feedback endpoint, schema version |
| Milestone 1 | Parser-based SQL guard, client profiles, PII masking, audit log, privilege check, schema notes, join bridges |
| Before | Engine split from gateway, retrieval + generation + fallback model, chat UI, eval harness |
