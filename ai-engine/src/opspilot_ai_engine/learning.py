"""What the engine learns from use: verified question -> SQL examples and corrected definitions.

Both live in the user's own database next to the schema index and are created on first use.
Everything here is best effort: if the tables cannot be created or read (no privilege, wrong
vector size) the engine logs it and answers as before, so learning can never break a question.
"""

import logging
import re
from dataclasses import dataclass
from typing import Protocol

from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.retrieval import Embedder, to_vector_literal
from opspilot_ai_engine.schema_catalog import EXAMPLES_TABLE, GLOSSARY_TABLE

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Example:
    id: int
    question: str
    sql: str
    score: float = 0.0


class Knowledge(Protocol):
    async def add_example(self, question: str, sql: str, schema_version: str | None) -> int: ...
    async def similar(self, question: str, limit: int, min_score: float) -> list[Example]: ...
    async def list_examples(self, limit: int) -> list[Example]: ...
    async def delete_example(self, example_id: int) -> bool: ...
    async def put_term(self, term: str, definition: str) -> None: ...
    async def delete_term(self, term: str) -> bool: ...
    async def list_terms(self) -> dict[str, str]: ...


def normalise(text: str) -> str:
    return " ".join(text.lower().split())


def matching_terms(terms: dict[str, str], *texts: str) -> dict[str, str]:
    """Learned definitions whose term appears (as a whole word or phrase) in the given texts."""
    haystack = normalise(" ".join(texts))
    found = {}
    for term, meaning in terms.items():
        if re.search(rf"(?<!\w){re.escape(normalise(term))}(?!\w)", haystack):
            found[term] = meaning
    return found


class PgKnowledge:
    def __init__(self, pool: AsyncConnectionPool, embedder: Embedder, dimensions: int) -> None:
        self._pool = pool
        self._embedder = embedder
        self._dimensions = dimensions
        self._ready = False

    async def _ensure(self) -> None:
        if self._ready:
            return
        ddl = f"""
            CREATE TABLE IF NOT EXISTS {EXAMPLES_TABLE} (
                id             BIGSERIAL PRIMARY KEY,
                question       TEXT NOT NULL,
                question_key   TEXT NOT NULL UNIQUE,
                sql_text       TEXT NOT NULL,
                schema_version TEXT,
                embedding      vector({self._dimensions}) NOT NULL,
                created_at     TIMESTAMPTZ DEFAULT NOW()
            );
            CREATE TABLE IF NOT EXISTS {GLOSSARY_TABLE} (
                term       TEXT PRIMARY KEY,
                definition TEXT NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            );
        """
        async with self._pool.connection() as conn:
            await conn.execute(ddl)  # type: ignore[arg-type]  # static DDL
        self._ready = True

    async def add_example(self, question: str, sql: str, schema_version: str | None) -> int:
        await self._ensure()
        vector = to_vector_literal(await self._embedder.embed_one(question))
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"""INSERT INTO {EXAMPLES_TABLE} (question, question_key, sql_text, schema_version, embedding)
                    VALUES (%s, %s, %s, %s, %s::vector)
                    ON CONFLICT (question_key) DO UPDATE
                      SET sql_text = EXCLUDED.sql_text, schema_version = EXCLUDED.schema_version,
                          embedding = EXCLUDED.embedding, created_at = NOW()
                    RETURNING id""",  # type: ignore[arg-type]
                (question.strip(), normalise(question), sql, schema_version, vector),
            )
            row = await cur.fetchone()
        return int(row[0])  # type: ignore[index]

    async def similar(self, question: str, limit: int, min_score: float) -> list[Example]:
        try:
            await self._ensure()
            vector = to_vector_literal(await self._embedder.embed_one(question))
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    f"""SELECT id, question, sql_text, 1 - (embedding <=> %s::vector) AS score
                        FROM {EXAMPLES_TABLE} ORDER BY embedding <=> %s::vector LIMIT %s""",  # type: ignore[arg-type]
                    (vector, vector, limit),
                )
                rows = await cur.fetchall()
        except Exception as exc:  # learning must never break answering
            log.warning("Verified examples unavailable: %s", exc)
            return []
        return [Example(r[0], r[1], r[2], float(r[3])) for r in rows if float(r[3]) >= min_score]

    async def list_examples(self, limit: int) -> list[Example]:
        await self._ensure()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT id, question, sql_text FROM {EXAMPLES_TABLE} ORDER BY id DESC LIMIT %s",  # type: ignore[arg-type]
                (limit,),
            )
            return [Example(r[0], r[1], r[2]) for r in await cur.fetchall()]

    async def delete_example(self, example_id: int) -> bool:
        await self._ensure()
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"DELETE FROM {EXAMPLES_TABLE} WHERE id = %s", (example_id,))  # type: ignore[arg-type]
            return cur.rowcount > 0

    async def put_term(self, term: str, definition: str) -> None:
        await self._ensure()
        async with self._pool.connection() as conn:
            await conn.execute(
                f"""INSERT INTO {GLOSSARY_TABLE} (term, definition) VALUES (%s, %s)
                    ON CONFLICT (term) DO UPDATE SET definition = EXCLUDED.definition, updated_at = NOW()""",  # type: ignore[arg-type]
                (normalise(term), definition.strip()),
            )

    async def delete_term(self, term: str) -> bool:
        await self._ensure()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"DELETE FROM {GLOSSARY_TABLE} WHERE term = %s", (normalise(term),)
            )  # type: ignore[arg-type]
            return cur.rowcount > 0

    async def list_terms(self) -> dict[str, str]:
        try:
            await self._ensure()
            async with self._pool.connection() as conn:
                cur = await conn.execute(
                    f"SELECT term, definition FROM {GLOSSARY_TABLE} ORDER BY term"
                )  # type: ignore[arg-type]
                return {r[0]: r[1] for r in await cur.fetchall()}
        except Exception as exc:
            log.warning("Learned glossary unavailable: %s", exc)
            return {}
