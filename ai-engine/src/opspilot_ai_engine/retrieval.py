"""Embeddings + the schema index + schema retrieval (the "R" in RAG)."""

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import Collection

from openai import AsyncOpenAI, OpenAIError

from opspilot_ai_engine.contracts import IndexResult, SchemaMatch
from opspilot_ai_engine.errors import EngineError, Stage
from opspilot_ai_engine.schema_catalog import SchemaCatalog, bridge_tables
from opspilot_ai_engine.state import StateDb, best_matches, pack

log = logging.getLogger(__name__)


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
    """The schema index: one embedding per table, kept in the engine's own state file (never in your database)."""

    def __init__(self, state: StateDb, dimensions: int) -> None:
        self._state = state
        self._dimensions = dimensions

    async def ensure_collection(self) -> None:
        # Switching embedding models (e.g. local 768-d -> hosted 1536-d) changes the vector size. The index is derived
        # data that is rebuilt in full right after, so rows of another size are simply dropped.
        removed = await asyncio.to_thread(
            self._state.rowcount, "DELETE FROM schema_index WHERE dims != ?", (self._dimensions,)
        )
        if removed:
            log.warning("Embedding dimensions changed; dropped %d stale index rows.", removed)

    async def count(self) -> int:
        rows = await asyncio.to_thread(
            self._state.execute, "SELECT count(*) AS n FROM schema_index WHERE dims = ?", (self._dimensions,)
        )
        return int(rows[0]["n"])

    async def is_empty(self) -> bool:
        rows = await asyncio.to_thread(self._state.execute, "SELECT 1 FROM schema_index WHERE dims = ? LIMIT 1", (self._dimensions,))
        return not rows

    async def replace_all(self, rows: list[tuple[str, str, list[float], str]]) -> None:
        """Atomically swap the index contents: (table_name, schema_text, vector, metadata_json)."""
        await asyncio.to_thread(
            self._state.transaction,
            [
                ("DELETE FROM schema_index", []),
                (
                    "INSERT INTO schema_index (table_name, schema_text, embedding, dims, metadata) VALUES (?, ?, ?, ?, ?)",
                    [(name, text, pack(vec), len(vec), meta) for name, text, vec, meta in rows],
                ),
            ],
        )

    async def search(
        self, vector: list[float], top_k: int, tables: Collection[str] | None = None
    ) -> list[SchemaMatch]:
        # The table filter is applied before the cut to top-k, so a caller that may only see a few tables still gets
        # their best matches instead of an empty list.
        if len(vector) != self._dimensions:
            return []
        rows = await asyncio.to_thread(
            self._state.execute,
            "SELECT table_name, schema_text, embedding FROM schema_index WHERE dims = ?",
            (self._dimensions,),
        )
        if not rows:
            log.warning("The schema index is empty; it has not been built yet.")
            return []
        texts = {r["table_name"]: r["schema_text"] for r in rows}
        best = best_matches(
            vector, ((r["table_name"], r["embedding"]) for r in rows), top_k,
            None if tables is None else set(tables),
        )
        return [SchemaMatch(table_name=name, schema_text=texts[name], score=score) for name, score in best]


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
        self._index_lock = asyncio.Lock()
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
        include: Collection[str] = (),
    ) -> list[SchemaMatch]:
        """The ``top_k`` most similar tables, plus up to ``bridges`` tables that connect them.

        ``bridges`` defaults to the retriever's setting; 0 gives the plain similarity ranking.
        ``include`` names tables that are added even if the search missed them (still limited to ``tables``).
        """
        await self._ensure_index()
        vector = await self._embedder.embed_one(question)
        matches = await self._store.search(vector, top_k, tables)
        if include and matches:
            matches = await self._with_tables(matches, include, tables)
        extra = self._bridges if bridges is None else bridges
        if extra > 0 and len(matches) > 1:
            matches = await self._with_bridges(matches, tables, extra)
        log.info("Retrieved %d schema entries (top_k=%d)", len(matches), top_k)
        return matches

    async def indexed_tables(self) -> int:
        return await self._store.count()

    async def _ensure_index(self) -> None:
        """The first question after an install (or a change of embedding model) builds the index itself."""
        if not await self._store.is_empty():
            return
        async with self._index_lock:
            if await self._store.is_empty():
                log.info("No schema index yet: building it now")
                await self.rebuild_index()

    async def _with_tables(
        self, matches: list[SchemaMatch], include: Collection[str], tables: Collection[str] | None
    ) -> list[SchemaMatch]:
        documents = (await self._catalog.snapshot()).documents()
        present = {m.table_name for m in matches}
        floor = min(m.score for m in matches)
        added = [
            SchemaMatch(table_name=t, schema_text=documents[t], score=floor)
            for t in include
            if t in documents and t not in present and (tables is None or t in tables)
        ]
        return [*matches, *added]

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
