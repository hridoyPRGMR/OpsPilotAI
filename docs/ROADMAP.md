# OpsPilotAI roadmap

Goal: a non-technical person asks a question about the company's PostgreSQL data and gets an answer they can **trust**, in seconds, without a developer.

Principle: users forgive a missing feature, not a wrong number or a data leak. So the order is **trust -> conversation and visuals -> reuse -> reach**. Anything that does not move one of those is parked.

## Vision: freedom of questions, not of permissions
A REST API, a Semantic Kernel plugin or an MCP tool exposes only the functions someone wrote in advance; every new question needs new code. SQL is the universal language of the data, so OpsPilotAI can answer **any question the data can answer**, including ones nobody anticipated. That open-endedness is the differentiator.

It is a freedom of *questions*, not of *access*: read-only role, table allowlist, PII masking and Show SQL are what make that freedom safe to offer. MCP is complementary: exposing this service as an MCP tool lets other agents ask the database anything.

Scopes, roughly nearest first:
1. **Exploration:** cross-table questions no dashboard covers; onboarding to an unfamiliar schema; period and branch comparisons.
2. **Data quality:** orphans, duplicates, missing links ("payments with no order"), as a scheduled health check.
3. **Reconciliation and audit:** money received but booking unconfirmed; refund without stock return.
4. **Customer and compliance:** "everything we hold about customer X"; one-screen support view.
5. **Alerts:** a saved question plus a schedule plus a condition, no code.
6. **Chat-tool reach:** Slack/Teams bot and MCP tool on top of `/api/query`.
7. **Analytics:** cohorts, funnels, retention; "why did X drop?" as multi-query exploration, presented as observations, not as proven causes (research-grade, easy to mislead).
8. **Documentation and migration:** auto-generated data dictionary; run the same questions on old and new databases and diff the answers.
9. **Multiple sources:** several databases, CSV/Excel joined together (largest effort).

Open freedom means open wrong answers too, so these need always-visible SQL, accuracy tracking with ratings, and PII masking (names, phones, cards) before "see anything" is offered to many users.

## Who it is for (assumption to validate)
Primary user: an operations, support or sales lead at a small or mid-size company, who today waits for a developer to run SQL for ad-hoc questions. Secondary: the developer who deploys and curates it.

**Before Milestone 3, put it in front of 3-5 real users** with their own database and note which questions they ask. Their questions decide what to build next; this roadmap is a hypothesis until then.

## Done
- Gateway (.NET) + AI engine (FastAPI), schema retrieval (exact cosine scan over the engine's own SQLite state file, so the user's database is only read), read-only execution, validators on both sides.
- Eval harness and eval dashboard (`ai-engine/evals/`).
- Web chat at `/chat` with streaming progress, Show SQL, CSV download, clarification, Stop.
- LLM fallback model; clear "model busy" message.
- Quoted mixed-case identifiers (`"Bookings"`) in the prompt and schema.

## Milestone 1: Trustworthy (do first)
Without this nothing else is worth shipping.

**Status: implemented and tested, except the live-LLM accuracy baseline.** Engine 190 tests, gateway 100 tests (incl. Postgres integration), 36 end-to-end checks with a stub model. Not done: a saved end-to-end accuracy baseline with a real model (the free Gemini tier rate-limited the run); hybrid tsvector/RRF and a reranker were deliberately not adopted because the retrieval eval showed no gap (prompt_hit_all 100% on 55 cases, small schema; revisit on a large one). Per item: least-privilege role, denylist, allowlist, PII masking, per-client identity + audit, schema notes, CI gate, .NET tests are done. Golden set grown to 55 verified cases. See the README "Security" section.

| Item | Why | Done when |
|---|---|---|
| **Least-privilege DB role** (docs + startup check) | The real fix for `pg_read_file` and friends: connect with a role that has `SELECT` only on allowed tables and no access to `pg_catalog` file functions. The denylist is a second layer, not the first. | App warns at startup if the DB user is a superuser or can write. Eval case `ad-003` passes against that role. |
| **SQL function denylist** in both validators | Defense in depth for the above | `pg_read_file`, `pg_ls_dir`, `lo_*`, `dblink`, `COPY ... PROGRAM`, `set_config`, `pg_sleep` rejected, with tests |
| **Table/column allowlist** (config) | Security *and* accuracy: hidden tables cannot be queried, and fewer tables means better retrieval | Tables outside the list are never retrieved, shown, or executable |
| **PII masking** (config: column patterns/tags such as email, phone, card, national id) | "See anything" must not mean everyone sees everyone's personal data. Mask in the engine's result path, per user role, with an explicit unmask permission | Masked columns never leave the gateway for users without the permission; covered by tests, including columns reached via aliases and aggregates |
| **Per-user identity** (replace the shared key) | Needed to know who asked what, and for per-user allowlists. Start with named API keys, each with its own allowlist | Audit log shows user + question + SQL + row count |
| **Measure accuracy on the user's own schema** | A 20-case Pagila set proves nothing about their database | `evals` run end-to-end on a real DB; gold SQL verified; set grown toward 100 cases; baseline saved |
| **Schema curation** (descriptions, hidden columns, synonyms) | Cheapest accuracy gain: the model reads table/column comments | A `schema-notes` file or DB comments feed the prompt; documented |
| **Retrieval upgrade** (tsvector + RRF, then reranker) | Only if the eval shows retrieval misses | Adopted only if `hit_all@5` improves beyond the gate tolerance |
| **CI gate** | Stop accuracy regressions | PR fails if the eval gate fails |
| **.NET test project** | Gateway has only manual tests | Auth, rate limit, validator, SSE and error-mapping covered |

## Milestone 2: Conversational and visual

**Status: implemented and tested, except wording by the model.** Follow-ups (history sent with the question, last question joins retrieval, the answer names the context and offers "ask on its own"), a code-built one-line summary, auto-charts (bar, line, donut, scatter, KPI; inline SVG, table toggle, falls back to the table), feedback buttons (`POST /api/feedback`, stored as JSON lines with the schema version) and number/date formatting are done. Deliberately not done: an LLM-worded summary (the summary is built by code, so it can never state a number that is not in the rows) and per-column type metadata from the database (formatting is inferred from values and column names). Not measured: how well follow-ups resolve with a real model, because the free Gemini tier is rate limited; the golden set has no multi-turn cases yet.
| Item | Done when |
|---|---|
| **Follow-up context** (last N turns sent to the engine) | "and their email?" resolves the right entity. Keep the context short and show the user what was assumed. |
| **One-line answer summary** (numbers from code, wording from the LLM) | Summary never states a number absent from the result |
| **Auto-chart in chat** | Result shape picks bar / line / KPI / table by fixed rules; table toggle; falls back to a table on any mismatch. The LLM never draws; at most it hints a chart type. |
| **Feedback buttons** (correct / wrong, with an optional correction) | Every answer can be rated; ratings are stored with question, SQL, schema version |
| **Format fixes** | Currency, percent, dates; no lost trailing zeros (`24.50`) |

Chart rules: one number -> KPI card; time + number -> line; category + number -> bar (horizontal and top-N if many); parts of a whole (<= 6) -> donut; two numbers -> scatter; otherwise a sortable table. Use one small chart library (Apache ECharts or Chart.js) in the same single-file style as the eval dashboard.

## Milestone 3: Reusable (the practical replacement for "templates")

**Status: items 1 to 5 implemented and tested; 6 to 9 not started.** Done: saved questions with typed parameters (1, 2), boards with print to PDF (3), verified examples from thumbs-up and SQL corrections plus learned definitions (4, 5; curators only). Deliberately not done yet: scheduled delivery, alerts, data-health packs and Customer 360 (6 to 9), as planned they come after the above is stable; HTML export of a board (print to PDF only); per-item parameter overrides in the board editor (the API accepts them); exporting feedback to the eval set (the file is ready, the converter is not); a report planner. Not measured: whether few-shot examples raise accuracy with a real model (needs LLM quota and a multi-turn/learning eval).
Heavy template mapping is parked (see below). Most of its value comes from something much cheaper:

1. **Saved questions.** "Pin" any good answer: it stores the question and the **validated SQL**. Re-running it executes the stored SQL directly (no LLM, same logic every time, instant, no rate-limit pressure).
2. **Parameters.** The user marks a date range or a value as a parameter ("last month", "region") so the pinned query is reusable.
3. **Boards.** Group pinned questions into a one-page report: KPI row, charts, tables. Export to HTML/PDF with print CSS.
4. **Learning loop.** Answers rated correct become verified question -> SQL examples. They are retrieved as few-shot examples for similar questions and added to the eval set, so accuracy improves with use and regressions are caught.
5. **Business glossary.** When a user corrects a definition ("revenue excludes refunds"), save it as a glossary entry that is injected into the prompt for matching questions.
6. **Scheduled delivery** (e.g. a board emailed every Monday). Only after the above is stable.
7. **Alerts.** A saved question + schedule + condition ("any user with more than 10 cancellations in a day") notifies by email or Slack. No code.
8. **Data-health checks.** A pack of saved questions for orphans, duplicates and missing links ("payments with no order"), run nightly, results as a board. Also the first reconciliation and audit questions ("money received but booking unconfirmed").
9. **Customer 360.** Parameterised saved question: "everything we hold about customer X" (support view and GDPR-style requests), subject to PII permissions.

Report planner (LLM splits a big question into sections) is optional here and comes after boards work by hand. Each section is a separate validated query with a time and call budget; a failed section shows "could not fetch" instead of breaking the report.

## Milestone 3.5: Easy to set up, not tied to one database
Root cause being removed: the engine mixed "the user's data" with "its own state" in one connection to the user's database, which forced an extension, write access and a single database engine.
1. **Own state outside your database. DONE.** Schema index, verified examples and glossary live in a SQLite file; both services use a read-only login; no extension; the first question builds the index; earlier learning is imported once. Proven by e2e on a PostgreSQL without pgvector.
2. **Setup assistant. DONE (checklist and test).** Operator-only `/setup/` page: a checklist of what works (database, privileges, engine, tables, index, models, learning) with a fix for each failure, and a connection test for a pasted string with ready-made read-only user SQL and `.env` lines. Deliberately **not** built: saving credentials or switching the live connection from the browser. That needs encryption at rest, a rule for who may change it, and protection against pointing the server at internal addresses; it is a decision for the first real deployment. Still open: choosing visible tables in the page and one `DATABASE_URL` setting.
3. **A `Dialect` interface. DONE.** Engine `Dialect` and gateway `IDatabaseDialect`, PostgreSQL as the first implementation of both. Introspection, value statistics, SQL guard (parser), quoting, prompt syntax rule, health and `EXPLAIN`, read-only execution, privilege probe and the setup words are behind it; one architecture test per service fails the build if a driver, a SQL parser, a catalog query or a concrete dialect appears outside the dialect folders. Not yet generalised, on purpose, until a second dialect shows what really differs: the `columns` value types the summariser sees, the setup wizard's connection-string shapes beyond host/port/database, and driver packages are still all installed (they become optional extras with the second dialect).
4. **SQLite and CSV / Excel upload. DONE (DuckDB deferred).** SQLite is the file dialect: a data file you bring (read only) or one OpsPilot manages, into which the operator uploads `.csv` / `.xlsx` files on the setup page (each file or sheet becomes a table, types are inferred, Bangla and other non-Latin column names are kept, one transaction per upload, replace only when confirmed). No database server is needed. The SQLite guard is two independent readers (sqlglot's syntax tree with the table / column policy, then SQLite's own compiler under an authorizer), the gateway opens the file read-only under its own authorizer, and a shared guard contract suite runs the same cases against PostgreSQL and SQLite. Proven by `scripts/e2e/run_e2e_files.py` (51 checks, including that the file is byte-for-byte unchanged after every attack). Found on the way and fixed for PostgreSQL too: `count(CASE WHEN email LIKE 'a%' ...)` was not masked for a client without personal-data rights. **DuckDB is deferred**: it needs a native library in the gateway, and SQLite already covers "a file instead of a server"; add it when someone has a Parquet-sized dataset SQLite cannot handle. Still open: spreadsheets with several tables on one sheet, `.xls`, value hints on very large files (skipped above 1M rows).
5. **MySQL and SQL Server. DONE.** Each passes the same guard contract suite as PostgreSQL and SQLite and its own full-stack e2e (`scripts/e2e/run_e2e_server.py --dialect mysql|sqlserver`) against a throwaway server. The two SQL-parser dialects share one sqlglot guard (`dialects/sqlglot_guard.py`, also under SQLite): forbidden node kinds, denied functions, table-function allow-list, exact table-name case, plus a per-dialect lexical precheck. MySQL runs in `START TRANSACTION READ ONLY` with a session `READ ONLY` and a server-side time limit. **SQL Server has no read-only transaction**, so it runs in a transaction that is always rolled back and the login must be a plain `db_datareader` (the privilege probe reports anything more, and `REQUIRE_LEAST_PRIVILEGE_DB_USER=true` refuses to start). Known limits: `DbRole` is PostgreSQL-only (refused on the others, because it would not narrow anything); the connection is set with `DATABASE_URL` plus `GATEWAY_DB_CONNECTION`, not `TARGET_DB_*`; SQL Server plans need the `SHOWPLAN` permission; MariaDB is untested; the engine image carries all drivers (making them optional extras is still open).

## Milestone 4: Reach
- **Embedding:** documented `/api/query` contract, a tiny JS widget, CORS and key-scoping, for "Ask your data" inside other apps.
- **Other databases:** PostgreSQL, MySQL, SQL Server and SQLite are done (Milestone 3.5). Further engines (MariaDB verified, Oracle, DuckDB) one adapter at a time, when users ask.
- **Agent tool:** expose the query endpoint as an MCP tool for other AI agents.
- **Slack/Teams bot:** "@opspilot yesterday's sales?" on top of `/api/query`. Likely the cheapest way to spread usage.
- **Data dictionary and migration checks:** auto-generated schema documentation; run the same questions on an old and a new database and diff the answers.
- **Multiple sources:** several databases, and CSV/Excel files joined together (largest effort).
- **"Why did X drop?" exploration:** multi-query analysis presented as observations, never as proven causes. Research-grade; build only with strong accuracy tracking in place.

## Parked (build only when users ask)
- **Pre-built template gallery with automatic schema mapping.** Worth it only if many customers share a similar schema (e.g. one vertical). It needs a mapping layer (AI proposes the mapping, user confirms ambiguous definitions in one click, result saved to a metrics file) and a maintained template pack. Saved questions plus the glossary cover most of this without it.
- **Database optimization advisor.** A different audience (developers/DBAs) and a different product. If built, use fixed read-only catalog queries (unused/duplicate/missing-FK indexes, `pg_stat_statements`, vacuum/bloat, plain `EXPLAIN` only), have the LLM explain but never execute, and treat query text as sensitive. It is a separate tab, not part of the chat.
- Multi-turn agentic exploration, write access, natural-language "fix my data": out of scope.

## Success metrics (track from Milestone 1)
- Execution accuracy on the user's own eval set (target set with the first real dataset, then never allowed to regress).
- Share of answers rated correct; share needing clarification; share ending in an error.
- p50 / p95 time to first row.
- Questions that did not need a developer (the actual business outcome; ask users).
- Leaks: zero queries against non-allowlisted tables or file/OS functions.

## Risks and how the plan handles them
| Risk | Handling |
|---|---|
| Wrong numbers in a decision | Show SQL always; rate answers; verified examples; accuracy gate in CI; cross-check totals in boards |
| Data exposure | Least-privilege role, allowlist, per-user identity, audit log |
| Free LLM tiers are flaky or rate-limited | Fallback model (done), saved questions skip the LLM, local model option |
| Ambiguous business terms | Glossary plus one-click clarification; never silently guess |
| Messy real-world schemas | Schema curation first, measured on the user's own DB |
| Scope creep | Parked list; nothing enters a milestone without a user asking for it |

## Open decisions (need an owner)
1. Who are the first 3-5 pilot users and which database will they use?
2. Hosting model: self-hosted per company (data stays inside) or a hosted service. Self-hosted is simpler and safer for Milestones 1-3.
3. Which LLM for production: a paid model for accuracy, a free tier for demos, or a local model for privacy.
