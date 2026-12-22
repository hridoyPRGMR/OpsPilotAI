"""OpsPilot AI Engine: the intelligence layer behind the OpsPilotAI .NET gateway.

Responsibilities: schema introspection, schema embeddings/retrieval and LLM SQL generation.
Not here (owned by .NET): end-user auth, rate limiting, executing SQL.
"""

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from openai import AsyncOpenAI
from psycopg import OperationalError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from opspilot_ai_engine.config import Settings, get_settings
from opspilot_ai_engine.contracts import (
    ColumnInfo,
    ErrorBody,
    GenerateSqlRequest,
    GenerateSqlResponse,
    IndexResult,
    PromptPreview,
    Relationship,
    SchemaMatch,
    TableInfo,
)
from opspilot_ai_engine.errors import EngineError, Stage
from opspilot_ai_engine.generation import SqlGenerator
from opspilot_ai_engine.retrieval import Embedder, SchemaRetriever, VectorStore
from opspilot_ai_engine.schema_catalog import SchemaCatalog
from opspilot_ai_engine.schema_policy import SchemaNotes, SchemaVisibility, split_csv

log = logging.getLogger("opspilot_ai_engine")


@dataclass(frozen=True)
class Engine:
    pool: AsyncConnectionPool
    catalog: SchemaCatalog
    retriever: SchemaRetriever
    generator: SqlGenerator


def build_engine(settings: Settings, pool: AsyncConnectionPool) -> Engine:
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
    )
    catalog = SchemaCatalog(pool, settings.db_schema, settings.schema_cache_seconds, visibility)
    retriever = SchemaRetriever(
        catalog,
        Embedder(
            embeddings,
            settings.embedding_model,
            settings.embedding_dimensions,
            settings.embedding_batch_size,
        ),
        VectorStore(pool, settings.embedding_dimensions),
        bridges=settings.retrieval_join_bridges,
    )
    generator = SqlGenerator(
        retriever,
        llm,
        model=settings.llm_model,
        temperature=settings.llm_temperature,
        max_tokens=settings.llm_max_tokens,
        max_attempts=settings.llm_max_attempts,
        reasoning_effort=settings.llm_reasoning_effort or None,
        max_rows=settings.max_result_rows,
        default_top_k=settings.retrieval_top_k,
        fallback_llm=fallback_llm,
        fallback_model=settings.llm_fallback_model,
        catalog=catalog,
        pii_patterns=split_csv(settings.pii_columns),
    )
    return Engine(pool, catalog, retriever, generator)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    pool = AsyncConnectionPool(
        settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        open=False,
    )
    # wait=False: start even if PostgreSQL is still booting; /readyz reports DB state.
    await pool.open(wait=False)
    app.state.engine = build_engine(settings, pool)
    log.info(
        "AI engine started (llm=%s, fallback=%s, embeddings=%s)",
        settings.llm_model,
        settings.llm_fallback_model or "none",
        settings.embedding_model,
    )
    try:
        yield
    finally:
        await pool.close()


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
        async with engine.pool.connection(timeout=3) as conn:
            await conn.execute("SELECT 1")
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        log.warning("Readiness check failed: %s", exc)
        return JSONResponse({"status": "unavailable", "database": "down"}, status_code=503)
    return JSONResponse({"status": "ok", "database": "up"})


@app.exception_handler(EngineError)
async def engine_error_handler(_: Request, exc: EngineError) -> JSONResponse:
    log.warning("Pipeline failure at %s: %s", exc.stage, exc.message)
    body = ErrorBody(error=exc.message, stage=exc.stage.value)
    return JSONResponse(body.model_dump(by_alias=True), status_code=exc.status_code)


@app.exception_handler(OperationalError)
@app.exception_handler(PoolTimeout)
async def database_error_handler(_: Request, exc: Exception) -> JSONResponse:
    log.error("Database unavailable: %s", exc)
    body = ErrorBody(
        error="The schema database is unavailable.", stage=Stage.SCHEMA_RETRIEVAL.value
    )
    return JSONResponse(body.model_dump(by_alias=True), status_code=503)
