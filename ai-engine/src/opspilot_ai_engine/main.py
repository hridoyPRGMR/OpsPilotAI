"""OpsPilot AI Engine: the intelligence layer behind the OpsPilotAI .NET gateway.

Responsibilities: schema introspection, schema embeddings/retrieval and LLM SQL generation.
Not here (owned by .NET): end-user auth, rate limiting, executing SQL.
"""

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from openai import AsyncOpenAI

from opspilot_ai_engine.config import Settings, get_settings
from opspilot_ai_engine.contracts import (
    CheckSqlRequest,
    CheckSqlResponse,
    ColumnInfo,
    ErrorBody,
    ExampleItem,
    ExampleRequest,
    GenerateSqlRequest,
    GenerateSqlResponse,
    GlossaryRequest,
    HealthFindingItem,
    HealthReportResponse,
    HealthRequest,
    ImportedTableItem,
    ImportResponse,
    IndexResult,
    PromptPreview,
    QueryPlanRequest,
    Relationship,
    SchemaMatch,
    SetupStatusResponse,
    SuggestRequest,
    SuggestResponse,
    TableInfo,
)
from opspilot_ai_engine.dialects import Dialect, create_dialect
from opspilot_ai_engine.dialects.base import ImportNotSupported
from opspilot_ai_engine.errors import DatabaseUnavailable, EngineError, Stage
from opspilot_ai_engine.generation import SqlGenerator
from opspilot_ai_engine.learning import Knowledge, LocalKnowledge
from opspilot_ai_engine.retrieval import Embedder, SchemaRetriever, VectorStore
from opspilot_ai_engine.schema_catalog import SchemaCatalog
from opspilot_ai_engine.schema_policy import SchemaNotes, SchemaVisibility, split_csv
from opspilot_ai_engine.state import StateDb

log = logging.getLogger("opspilot_ai_engine")


@dataclass(frozen=True)
class Engine:
    dialect: Dialect
    catalog: SchemaCatalog
    retriever: SchemaRetriever
    generator: SqlGenerator
    knowledge: Knowledge | None = None


def build_engine(settings: Settings, dialect: Dialect, state: StateDb) -> Engine:
    has_fallback = bool(settings.llm_fallback_base_url and settings.llm_fallback_model)
    llm = AsyncOpenAI(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key.get_secret_value(),
        timeout=settings.llm_timeout_seconds,
        # Fail over instead of retrying the same struggling provider; without a fallback one
        # quick retry still smooths over a transient blip.
        max_retries=0 if has_fallback else 1,
    )
    fallback_llm = (
        AsyncOpenAI(
            base_url=settings.llm_fallback_base_url,
            api_key=settings.llm_fallback_api_key.get_secret_value(),
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        )
        if has_fallback
        else None
    )
    embeddings = AsyncOpenAI(
        base_url=settings.embedding_base_url,
        api_key=settings.embedding_api_key.get_secret_value(),
        timeout=settings.embedding_timeout_seconds,
        max_retries=2,
    )
    visibility = SchemaVisibility.build(
        split_csv(settings.allowed_tables),
        split_csv(settings.hidden_columns),
        SchemaNotes.load(settings.schema_notes_file),
        split_csv(settings.secret_columns),
    )
    catalog = SchemaCatalog(
        dialect,
        settings.db_schema or dialect.default_schema,
        settings.schema_cache_seconds,
        visibility,
        value_hints=settings.column_value_hints,
        pii_patterns=split_csv(settings.pii_columns),
    )
    embedder = Embedder(
        embeddings,
        settings.embedding_model,
        settings.embedding_dimensions,
        settings.embedding_batch_size,
    )
    retriever = SchemaRetriever(
        catalog,
        embedder,
        VectorStore(state, settings.embedding_dimensions),
        bridges=settings.retrieval_join_bridges,
    )
    knowledge = LocalKnowledge(state, embedder, settings.embedding_dimensions)
    generator = SqlGenerator(
        retriever,
        llm,
        model=settings.llm_model,
        temperature=settings.llm_temperature,
        max_tokens=settings.llm_max_tokens,
        max_attempts=settings.llm_max_attempts,
        reasoning_effort=settings.llm_reasoning_effort or None,
        max_rows=settings.max_result_rows,
        dialect=dialect,
        default_top_k=settings.retrieval_top_k,
        fallback_llm=fallback_llm,
        fallback_model=settings.llm_fallback_model,
        catalog=catalog,
        pii_patterns=split_csv(settings.pii_columns),
        knowledge=knowledge,
        examples_per_question=settings.examples_per_question,
        examples_min_score=settings.examples_min_score,
    )
    return Engine(dialect, catalog, retriever, generator, knowledge)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    dialect = create_dialect(
        settings.db_dialect,
        settings.database_url,
        pool_min=settings.db_pool_min_size,
        pool_max=settings.db_pool_max_size,
        file_import=settings.file_import,
    )
    # Opens without waiting: the engine starts even while the database is still booting; /readyz reports its state.
    await dialect.open()
    state = StateDb(settings.state_path)
    app.state.engine = build_engine(settings, dialect, state)
    # In the background: the engine starts even while the database is still booting (as it always has).
    legacy = asyncio.create_task(dialect.import_legacy(state, settings.embedding_dimensions))
    log.info(
        "AI engine started (llm=%s, fallback=%s, embeddings=%s)",
        settings.llm_model,
        settings.llm_fallback_model or "none",
        settings.embedding_model,
    )
    try:
        yield
    finally:
        legacy.cancel()
        await dialect.close()
        state.close()


# ── Dependencies ──────────────────────────────────────────────────────────────


def get_engine(request: Request) -> Engine:
    return request.app.state.engine


def require_engine_key(
    settings: Annotated[Settings, Depends(get_settings)],
    x_engine_key: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.engine_api_key.get_secret_value()
    if x_engine_key is None or not secrets.compare_digest(x_engine_key, expected):
        raise HTTPException(status_code=401, detail="Missing or invalid X-Engine-Key.")


EngineDep = Annotated[Engine, Depends(get_engine)]
TopK = Annotated[int | None, Query(alias="topK", ge=1, le=20)]

# ── Routes ────────────────────────────────────────────────────────────────────

v1 = APIRouter(prefix="/v1", dependencies=[Depends(require_engine_key)])
_errors: dict[int | str, dict] = {422: {"model": ErrorBody}, 502: {"model": ErrorBody}}


@v1.post("/sql/generate", response_model=GenerateSqlResponse, responses=_errors)
async def generate_sql(body: GenerateSqlRequest, engine: EngineDep) -> GenerateSqlResponse:
    return await engine.generator.generate(
        body.question,
        body.top_k,
        allowed_tables=body.allowed_tables,
        mask_pii=body.mask_pii,
        history=body.history or (),
        failed_sql=body.failed_sql,
        failed_error=body.failed_error,
    )


@v1.post("/schema/suggest", response_model=SuggestResponse, responses=_errors)
async def suggest(body: SuggestRequest, engine: EngineDep) -> SuggestResponse:
    """Starter questions written by the model from the schema alone (never data), cached per schema version."""
    return SuggestResponse(questions=await engine.generator.suggest_questions(body.allowed_tables))


@v1.get("/setup/status", response_model=SetupStatusResponse)
async def setup_status(engine: EngineDep) -> SetupStatusResponse:
    """For the setup assistant: can the engine use the database, what does it see, is the index built."""
    settings = get_settings()
    database_ok, database_error, visible = True, None, 0
    try:
        await engine.dialect.ping(timeout=3)
        visible = len((await engine.catalog.snapshot()).tables)
    except Exception as exc:  # noqa: BLE001 - any failure is reported, in words, never as a stack trace
        database_ok, database_error = False, engine.dialect.describe_failure(exc)
    examples = await engine.knowledge.list_examples(10_000) if engine.knowledge else []
    terms = await engine.knowledge.list_terms() if engine.knowledge else {}
    return SetupStatusResponse(
        database_ok=database_ok,
        database_error=database_error,
        schema_name=settings.db_schema or engine.dialect.default_schema,
        tables_visible=visible,
        tables_indexed=await engine.retriever.indexed_tables(),
        llm_model=settings.llm_model,
        fallback_model=settings.llm_fallback_model or None,
        embedding_model=settings.embedding_model,
        embedding_dimensions=settings.embedding_dimensions,
        learned_examples=len(examples),
        learned_terms=len(terms),
        dialect=engine.dialect.name,
        accepts_files=engine.dialect.accepts_files,
    )


@v1.post("/data/import", response_model=ImportResponse, responses=_errors)
async def import_data(
    request: Request,
    engine: EngineDep,
    filename: Annotated[str, Query(min_length=1, max_length=200)],
    replace: bool = False,
) -> ImportResponse:
    """Turn an uploaded CSV or Excel file (the raw request body) into tables of the data file the engine manages.

    Only for a file database the engine manages itself (FILE_IMPORT=true); the gateway checks who may call this.
    Cell values are never sent to a model: only table and column names are, as with any schema."""
    limit = get_settings().file_import_max_mb << 20
    if int(request.headers.get("content-length") or 0) > limit:
        raise EngineError(Stage.DATA_IMPORT, f"That file is larger than the {limit >> 20} MB limit.", 413)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise EngineError(Stage.DATA_IMPORT, f"That file is larger than the {limit >> 20} MB limit.", 413)
    try:
        created = await engine.dialect.import_file(filename, bytes(body), replace=replace)
    except ImportNotSupported as exc:
        raise EngineError(Stage.DATA_IMPORT, str(exc), 409) from exc
    except FileExistsError as exc:
        raise EngineError(Stage.DATA_IMPORT, str(exc), 409) from exc
    except ValueError as exc:
        raise EngineError(Stage.DATA_IMPORT, str(exc), 422) from exc
    indexed, note = True, None
    try:
        await engine.retriever.rebuild_index()
    except Exception as exc:  # noqa: BLE001 - the data is in; the index is rebuilt by the next question
        log.warning("Imported %d table(s) but could not rebuild the schema index: %s", len(created), exc)
        indexed, note = False, "The data is loaded. The search index will be rebuilt by your next question."
    return ImportResponse(
        tables=[ImportedTableItem(**t.__dict__) for t in created], indexed=indexed, index_note=note
    )


@v1.post("/analysis/db-health", response_model=HealthReportResponse, responses=_errors)
async def db_health(body: HealthRequest, engine: EngineDep) -> HealthReportResponse:
    """Index, scan and dead-row analysis of the caller's tables, from the database's own statistics (no model)."""
    visible = await engine.generator.visible_tables(body.allowed_tables)
    report = await engine.dialect.health(get_settings().db_schema or engine.dialect.default_schema, visible, body.growth_factor)
    return HealthReportResponse(
        summary=report.summary,
        findings=[HealthFindingItem(**f.__dict__) for f in report.findings],
        tables=report.tables,
    )


@v1.post("/analysis/query-plan", response_model=HealthReportResponse, responses=_errors)
async def query_plan(body: QueryPlanRequest, engine: EngineDep) -> HealthReportResponse:
    """How a given query will run: the SQL passes the same guard as everything else, then is only EXPLAINed."""
    guarded = await engine.generator.check(
        body.sql, allowed_tables=body.allowed_tables, mask_pii=body.mask_pii
    )
    visible = await engine.generator.visible_tables(body.allowed_tables)
    report = await engine.dialect.explain(get_settings().db_schema or engine.dialect.default_schema, guarded.sql, visible)
    return HealthReportResponse(
        summary=report.summary,
        findings=[HealthFindingItem(**f.__dict__) for f in report.findings],
        tables=report.tables,
    )


@v1.post("/sql/prompt", response_model=PromptPreview, responses=_errors)
async def preview_prompt(body: GenerateSqlRequest, engine: EngineDep) -> PromptPreview:
    return await engine.generator.preview(
        body.question,
        body.top_k,
        allowed_tables=body.allowed_tables,
        mask_pii=body.mask_pii,
        history=body.history or (),
    )


@v1.post("/sql/check", response_model=CheckSqlResponse, responses=_errors)
async def check_sql(body: CheckSqlRequest, engine: EngineDep) -> CheckSqlResponse:
    """Apply the same guard to SQL that did not come from the model (saved questions)."""
    guarded = await engine.generator.check(
        body.sql, allowed_tables=body.allowed_tables, mask_pii=body.mask_pii
    )
    return CheckSqlResponse(
        sql=guarded.sql,
        tables_used=list(guarded.relations),
        masked_columns=list(guarded.masked_columns),
    )


def _knowledge(engine: Engine) -> Knowledge:
    if engine.knowledge is None:
        raise EngineError(Stage.PROMPT_BUILDING, "Learning is not enabled.", 503)
    return engine.knowledge


@v1.post("/examples", response_model=ExampleItem, responses=_errors)
async def add_example(body: ExampleRequest, engine: EngineDep) -> ExampleItem:
    """Store a confirmed question -> SQL pair. The SQL must pass the guard for an unrestricted caller."""
    guarded = await engine.generator.check(body.sql)
    example_id = await _knowledge(engine).add_example(
        body.question, guarded.sql, body.schema_version
    )
    return ExampleItem(id=example_id, question=body.question, sql=guarded.sql)


@v1.get("/examples", response_model=list[ExampleItem])
async def list_examples(
    engine: EngineDep, limit: Annotated[int, Query(ge=1, le=500)] = 100
) -> list[ExampleItem]:
    items = await _knowledge(engine).list_examples(limit)
    return [ExampleItem(id=e.id, question=e.question, sql=e.sql) for e in items]


@v1.delete("/examples/{example_id}", status_code=204)
async def delete_example(example_id: int, engine: EngineDep) -> None:
    if not await _knowledge(engine).delete_example(example_id):
        raise HTTPException(status_code=404, detail="No such example.")


@v1.put("/glossary", status_code=204)
async def put_term(body: GlossaryRequest, engine: EngineDep) -> None:
    await _knowledge(engine).put_term(body.term, body.definition)


@v1.get("/glossary", response_model=dict[str, str])
async def list_terms(engine: EngineDep) -> dict[str, str]:
    return await _knowledge(engine).list_terms()


@v1.delete("/glossary/{term}", status_code=204)
async def delete_term(term: str, engine: EngineDep) -> None:
    if not await _knowledge(engine).delete_term(term):
        raise HTTPException(status_code=404, detail="No such term.")


@v1.post("/schema/index", response_model=IndexResult, responses=_errors)
async def rebuild_index(engine: EngineDep) -> IndexResult:
    return await engine.retriever.rebuild_index()


@v1.get("/schema/retrieve", response_model=list[SchemaMatch], responses=_errors)
async def retrieve(
    engine: EngineDep, query: Annotated[str, Query(min_length=1)], top_k: TopK = None
) -> list[SchemaMatch]:
    return await engine.retriever.retrieve(query, top_k or get_settings().retrieval_top_k)


@v1.get("/schema/tables", response_model=list[str])
async def list_tables(engine: EngineDep) -> list[str]:
    return [t.table_name for t in (await engine.catalog.snapshot()).tables]


@v1.get("/schema/tables/{table}/columns", response_model=list[ColumnInfo])
async def table_columns(table: str, engine: EngineDep) -> list[ColumnInfo]:
    snapshot = await engine.catalog.snapshot()
    match = next((t for t in snapshot.tables if t.table_name.lower() == table.lower()), None)
    if match is None:
        raise HTTPException(status_code=404, detail=f"Table '{table}' not found.")
    return match.columns


@v1.get("/schema/full", response_model=list[TableInfo])
async def full_schema(engine: EngineDep) -> list[TableInfo]:
    return (await engine.catalog.snapshot()).tables


@v1.get("/schema/relationships", response_model=list[Relationship])
async def relationships(engine: EngineDep) -> list[Relationship]:
    return (await engine.catalog.snapshot()).relationships


@v1.get("/schema/graph", response_model=dict[str, list[Relationship]])
async def graph(engine: EngineDep) -> dict[str, list[Relationship]]:
    return (await engine.catalog.snapshot()).graph


@v1.get("/schema/semantic", response_model=list[str])
async def semantic_documents(engine: EngineDep) -> list[str]:
    return list((await engine.catalog.snapshot()).documents().values())


# ── App ───────────────────────────────────────────────────────────────────────

app = FastAPI(title="OpsPilot AI Engine", version="0.2.0", lifespan=lifespan)
app.include_router(v1)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
async def readyz(engine: EngineDep) -> JSONResponse:
    try:
        await engine.dialect.ping(timeout=3)
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        log.warning("Readiness check failed: %s", exc)
        return JSONResponse({"status": "unavailable", "database": "down"}, status_code=503)
    return JSONResponse({"status": "ok", "database": "up"})


@app.exception_handler(EngineError)
async def engine_error_handler(_: Request, exc: EngineError) -> JSONResponse:
    log.warning("Pipeline failure at %s: %s", exc.stage, exc.message)
    body = ErrorBody(error=exc.message, stage=exc.stage.value)
    return JSONResponse(body.model_dump(by_alias=True), status_code=exc.status_code)


@app.exception_handler(DatabaseUnavailable)
async def database_error_handler(_: Request, exc: DatabaseUnavailable) -> JSONResponse:
    body = ErrorBody(
        error="The schema database is unavailable.", stage=Stage.SCHEMA_RETRIEVAL.value
    )
    return JSONResponse(body.model_dump(by_alias=True), status_code=503)
