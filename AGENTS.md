# Guide for AI agents (and people) working in this repo

OpsPilotAI is a text-to-SQL platform: a .NET gateway at the repo root, a Python FastAPI engine in `ai-engine/`, your PostgreSQL behind both. Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) first; it shows how the pieces fit. Plans live in [docs/ROADMAP.md](docs/ROADMAP.md).

## Keep the architecture diagram current (required)

`docs/ARCHITECTURE.md` is the single visual description of how the system works. **When a change alters the architecture, update it in the same change.** That means:

- a new, removed or renamed service, controller, major class or module that appears in a diagram
- a change to the request flow (new step, new call between gateway and engine, new field on the wire)
- a change to a safety layer, to who can see what, or to health checks
- a new runtime file, setting group, or external dependency

How:
1. Edit the affected Mermaid diagram(s) and the tables around them. Keep diagrams small and readable; split rather than cram.
2. Add a row to the "Change log" at the bottom and update the "Last reviewed" line.
3. Check the Mermaid syntax renders (VS Code Markdown preview, or paste into https://mermaid.live).
4. Do not document every function. Only what a newcomer needs to understand the shape of the system.

A change that does not touch these things (a bug fix, a copy change, a new test) does not need a diagram edit.

## Rules that must not be weakened

- The model never sees user data, and the gateway never calls a model.
- SQL is checked twice (engine parser guard, gateway validator) and runs in a `READ ONLY` transaction. Never loosen one because the other exists. SQL Server has no read-only transaction: there the query runs in a transaction that is always rolled back, and the login must be a plain reader. Never weaken either.
- Personal data is masked by default (`CanViewPii` false). New clients are restricted unless configured otherwise.
- Result rows are never written to logs. The audit log lists tables from the parser, not from retrieval.
- Never print or commit API keys. `.env` is ignored; `.env.example` holds only placeholders.

## Commands

```
cd ai-engine && uv run pytest -q && uv run ruff check .    # engine tests and lint
dotnet build OpsPilotAI.csproj
dotnet test tests/OpsPilotAI.Tests                         # gateway tests
python scripts/e2e/run_e2e.py                              # full stack with a stub model
python -m evals validate-dataset --offline                 # run inside ai-engine/
```

PostgreSQL integration tests and the e2e run need a pgvector PostgreSQL with `scripts/e2e/hotel.sql` applied to a database named `hotel` (see the header of `scripts/e2e/run_e2e.py`). Use a throwaway container; never point tests at a real database.

## Conventions

- Anything that depends on which database engine it is (driver, SQL parser, catalog queries, quoting, syntax wording) goes in a dialect: `ai-engine/src/opspilot_ai_engine/dialects/<name>/` and `Infrastructure/Dialects/<name>/`. Shared code takes the interface. `ai-engine/tests/test_architecture.py` and `ArchitectureTests.cs` fail the build otherwise.
- Tests go with the change. Engine in `ai-engine/tests/`, gateway in `tests/OpsPilotAI.Tests/`, cross-service behaviour in `scripts/e2e/`.
- Docs and code are in English. Update the README "Security" or API sections when behaviour users see changes.
- Windows quirk: the engine's async PostgreSQL driver needs a selector event loop (`scripts/e2e/run_e2e.py` shows the launcher). Docker/Linux is unaffected.
- Do not commit unless asked. Commit messages end with the attribution line the tooling asks for.
