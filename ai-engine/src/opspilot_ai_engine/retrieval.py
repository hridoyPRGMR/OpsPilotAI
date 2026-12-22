"""Embeddings + pgvector store + schema retrieval (the "R" in RAG)."""

import json
import logging
import time
from collections import OrderedDict
from collections.abc import Collection

from openai import AsyncOpenAI, OpenAIError
from psycopg import AsyncConnection
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.contracts import IndexResult, SchemaMatch
from opspilot_ai_engine.errors import EngineError, Stage
from opspilot_ai_engine.schema_catalog import VECTOR_TABLE, SchemaCatalog, bridge_tables

log = logging.getLogger(__name__)


def to_vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(float(v)) for v in vector) + "]"


class Embedder:
    def __init__(self, client: AsyncOpenAI, model: str, dimensions: int, batch_size: int) -> None:
        self._client = client
        self._model = model
        self._dimensions = dimensions
        self._batch_size = batch_size
        self._cache: OrderedDict[str, list[float]] = OrderedDict()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            try:
                response = await self._client.embeddings.create(model=self._model, input=batch)
            except OpenAIError as exc:
                raise EngineError(Stage.EMBEDDING, f"Embedding request failed: {exc}", 502) from exc

            # Some providers (e.g. Gemini's OpenAI-compatible endpoint) leave `index` unset;
            # their results are already in input order.
            data = list(response.data)
            if all(isinstance(d.index, int) for d in data):
                data.sort(key=lambda d: d.index)
            ordered = data
            if len(ordered) != len(batch):
                raise EngineError(
                    Stage.EMBEDDING,
                    f"Embedding server returned {len(ordered)} vectors for {len(batch)} inputs.",
                    502,
                )
            for item in ordered:
                if len(item.embedding) != self._dimensions:
                    raise EngineError(
                        Stage.EMBEDDING,
                        f"Embedding has {len(item.embedding)} dimensions; "
                        f"EMBEDDING_DIMENSIONS is {self._dimensions}.",
                        502,
                    )
                vectors.append(item.embedding)
        return vectors

    async def embed_one(self, text: str) -> list[float]:
        # Questions repeat (retries, evals, the same prompt twice); a small cache saves a paid call.
        cached = self._cache.get(text)
        if cached is not None:
            self._cache.move_to_end(text)
            return cached
        vector = (await self.embed([text]))[0]
        self._cache[text] = vector
        if len(self._cache) > 256:
            self._cache.popitem(last=False)
        return vector


class VectorStore:
    def __init__(self, pool: AsyncConnectionPool, dimensions: int) -> None:
        self._pool = pool
        self._dimensions = dimensions

    async def ensure_collection(self) -> None:
        # No ANN index on purpose: a schema catalog holds tens to a few thousand rows, where an
        # exact scan is fast and always complete. The legacy IVFFlat index (built on an empty
        # table by the old .NET bootstrap) silently returned too few rows, so drop it.
        ddl = f"""
            CREATE EXTENSION IF NOT EXISTS vector;
            CREATE TABLE IF NOT EXISTS {VECTOR_TABLE} (
                id          TEXT        PRIMARY KEY,
                table_name  TEXT        NOT NULL,
                schema_text TEXT        NOT NULL,
                embedding   vector({self._dimensions}) NOT NULL,
                metadata    JSONB,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            );
            DROP INDEX IF EXISTS idx_schema_embeddings_vector;
            CREATE INDEX IF NOT EXISTS idx_schema_embeddings_table ON {VECTOR_TABLE} (table_name);
        """
        async with self._pool.connection() as conn:
            await self._ensure_pgvector(conn)
            try:
                await self._drop_if_dimensions_changed(conn)
                await conn.execute(ddl)  # type: ignore[arg-type]  # static DDL, no user input
            except pg_errors.InsufficientPrivilege as exc:
                raise EngineError(
                    Stage.SCHEMA_RETRIEVAL,
                    f"The database user cannot create the '{VECTOR_TABLE}' index table: {exc}. "
                    "Grant it CREATE on the schema, e.g. GRANT CREATE ON SCHEMA public TO <user>;",
                    503,
                ) from exc

    @staticmethod
    async def _ensure_pgvector(conn: AsyncConnection) -> None:
        """Your database must have pgvector. Enable it if we can; otherwise say exactly what to do."""
        cur = await conn.execute(
            "SELECT installed_version IS NOT NULL FROM pg_available_extensions WHERE name = 'vector'"
        )
        row = await cur.fetchone()
        if row and row[0]:
            return  # already enabled
        available = row is not None
        try:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        except pg_errors.Error as exc:
            await conn.rollback()
            if not available:
                hint = (
                    "pgvector is not installed on this PostgreSQL server. Install it "
                    "(https://github.com/pgvector/pgvector#installation), then run "
                    "CREATE EXTENSION vector; in your database."
                )
            else:
                hint = (
                    "pgvector is installed but not enabled in this database, and this user "
                    "may not enable it. Run CREATE EXTENSION vector; as a superuser (e.g. in pgAdmin)."
                )
            raise EngineError(Stage.SCHEMA_RETRIEVAL, f"{hint} ({exc})", 503) from exc

    async def _drop_if_dimensions_changed(self, conn: AsyncConnection) -> None:
        """Switching embedding models (e.g. local 768-d -> hosted 1536-d) changes the vector
        size. The table is a derived index that is rebuilt in full right after, so recreate it."""
        cur = await conn.execute(
            "SELECT atttypmod FROM pg_attribute WHERE attrelid = to_regclass(%s) "
            "AND attname = 'embedding'",
            (VECTOR_TABLE,),
        )
        row = await cur.fetchone()
        if row is not None and row[0] != self._dimensions:
            log.warning(
                "Embedding dimensions changed (%s -> %s); recreating %s.",
                row[0],
                self._dimensions,
                VECTOR_TABLE,
            )
            await conn.execute(f"DROP TABLE {VECTOR_TABLE}")  # type: ignore[arg-type]

    async def replace_all(self, rows: list[tuple[str, str, list[float], str]]) -> None:
        """Atomically swap the index contents: (table_name, schema_text, vector, metadata_json)."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(f"DELETE FROM {VECTOR_TABLE}")  # type: ignore[arg-type]
            await cur.executemany(
                f"""INSERT INTO {VECTOR_TABLE} (id, table_name, schema_text, embedding, metadata)
                    VALUES (%s, %s, %s, %s::vector, %s::jsonb)""",  # type: ignore[arg-type]
                [
                    (name, name, text, to_vector_literal(vec), meta)
                    for name, text, vec, meta in rows
                ],
            )

    async def search(
        self, vector: list[float], top_k: int, tables: Collection[str] | None = None
    ) -> list[SchemaMatch]:
        # The table filter is applied inside the query, before LIMIT, so a caller that may only
        # see a few tables still gets their best matches instead of an empty top-k.
        sql = f"""
            SELECT table_name, schema_text, 1 - (embedding <=> %(v)s::vector) AS score
            FROM {VECTOR_TABLE}
            WHERE (%(t)s::text[] IS NULL OR table_name = ANY(%(t)s::text[]))
            ORDER BY embedding <=> %(v)s::vector
            LIMIT %(k)s
        """
        try:
            async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(  # type: ignore[arg-type]
                    sql,
                    {
                        "v": to_vector_literal(vector),
                        "k": top_k,
                        "t": None if tables is None else list(tables),
                    },
                )
                rows = await cur.fetchall()
        except pg_errors.UndefinedTable:
            log.warning(
                "Vector table '%s' does not exist yet; index has not been built.", VECTOR_TABLE
            )
            return []
        return [SchemaMatch(**row) for row in rows]


class SchemaRetriever:
    def __init__(
        self,
        catalog: SchemaCatalog,
        embedder: Embedder,
        store: VectorStore,
        bridges: int = 0,
    ) -> None:
        self._catalog = catalog
        self._embedder = embedder
        self._store = store
        # How many join-path "bridge" tables may be added to the similarity results (0 = none).
        self._bridges = bridges

    async def rebuild_index(self) -> IndexResult:
        started = time.perf_counter()
        await self._store.ensure_collection()
        snapshot = await self._catalog.snapshot(refresh=True)
        documents = snapshot.documents()
        if not documents:
            raise EngineError(Stage.SCHEMA_RETRIEVAL, "No tables found to index.", 422)

        names = list(documents)
        vectors = await self._embedder.embed([documents[n] for n in names])
        columns = {t.table_name: len(t.columns) for t in snapshot.tables}
        rows = [
            (
                name,
                documents[name],
                vec,
                json.dumps(
                    {
                        "columns_count": columns[name],
                        "relationships_count": len(snapshot.graph.get(name, [])),
                    }
                ),
            )
            for name, vec in zip(names, vectors, strict=True)
        ]
        await self._store.replace_all(rows)

        elapsed = int((time.perf_counter() - started) * 1000)
        log.info("Indexed %d tables in %d ms", len(rows), elapsed)
        return IndexResult(tables_indexed=len(rows), elapsed_ms=elapsed)

    async def retrieve(
        self,
        question: str,
        top_k: int,
        tables: Collection[str] | None = None,
        bridges: int | None = None,
    ) -> list[SchemaMatch]:
        """The ``top_k`` most similar tables, plus up to ``bridges`` tables that connect them.

        ``bridges`` defaults to the retriever's setting; 0 gives the plain similarity ranking.
        """
        vector = await self._embedder.embed_one(question)
        matches = await self._store.search(vector, top_k, tables)
        extra = self._bridges if bridges is None else bridges
        if extra > 0 and len(matches) > 1:
            matches = await self._with_bridges(matches, tables, extra)
        log.info("Retrieved %d schema entries (top_k=%d)", len(matches), top_k)
        return matches

    async def _with_bridges(
        self, matches: list[SchemaMatch], tables: Collection[str] | None, limit: int
    ) -> list[SchemaMatch]:
        snapshot = await self._catalog.snapshot()
        documents = snapshot.documents()
        found = bridge_tables([m.table_name for m in matches], snapshot.graph, tables, limit)
        floor = min(m.score for m in matches)
        added = [
            SchemaMatch(table_name=t, schema_text=documents[t], score=floor)
            for t in found
            if t in documents
        ]
        if added:
            log.info("Added join-path tables: %s", ", ".join(m.table_name for m in added))
        return [*matches, *added]
