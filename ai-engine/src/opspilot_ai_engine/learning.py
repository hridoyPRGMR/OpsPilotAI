"""What the engine learns from use: verified question -> SQL examples and corrected definitions.

Both live in the engine's own state file (see state.py), never in your database.
Everything here is best effort: if the file cannot be read (or an example was embedded with another model, so its
vector has the wrong size) the engine logs it and answers as before, so learning can never break a question.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Protocol

from opspilot_ai_engine.retrieval import Embedder
from opspilot_ai_engine.state import StateDb, best_matches, pack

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


class LocalKnowledge:
    """Verified examples and learned definitions, kept in the engine's own state file."""

    def __init__(self, state: StateDb, embedder: Embedder, dimensions: int) -> None:
        self._state = state
        self._embedder = embedder
        self._dimensions = dimensions

    async def add_example(self, question: str, sql: str, schema_version: str | None) -> int:
        vector = pack(await self._embedder.embed_one(question))
        rows = await asyncio.to_thread(
            self._state.execute,
            """INSERT INTO examples (question, question_key, sql_text, schema_version, embedding, dims)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (question_key) DO UPDATE
                 SET sql_text = excluded.sql_text, schema_version = excluded.schema_version,
                     embedding = excluded.embedding, dims = excluded.dims, created_at = CURRENT_TIMESTAMP
               RETURNING id""",
            (question.strip(), normalise(question), sql, schema_version, vector, self._dimensions),
        )
        return int(rows[0]["id"])

    async def similar(self, question: str, limit: int, min_score: float) -> list[Example]:
        try:
            vector = await self._embedder.embed_one(question)
            rows = await asyncio.to_thread(
                self._state.execute,
                "SELECT id, question, sql_text, embedding FROM examples WHERE dims = ?",
                (self._dimensions,),
            )
            by_id = {str(r["id"]): (r["question"], r["sql_text"]) for r in rows}
            best = best_matches(vector, ((str(r["id"]), r["embedding"]) for r in rows), limit)
        except Exception as exc:  # learning must never break answering
            log.warning("Verified examples unavailable: %s", exc)
            return []
        return [
            Example(int(key), by_id[key][0], by_id[key][1], score)
            for key, score in best
            if score >= min_score
        ]

    async def list_examples(self, limit: int) -> list[Example]:
        rows = await asyncio.to_thread(
            self._state.execute,
            "SELECT id, question, sql_text FROM examples ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        return [Example(r["id"], r["question"], r["sql_text"]) for r in rows]

    async def delete_example(self, example_id: int) -> bool:
        removed = await asyncio.to_thread(
            self._state.rowcount, "DELETE FROM examples WHERE id = ?", (example_id,)
        )
        return removed > 0

    async def put_term(self, term: str, definition: str) -> None:
        await asyncio.to_thread(
            self._state.execute,
            """INSERT INTO glossary (term, definition) VALUES (?, ?)
               ON CONFLICT (term) DO UPDATE SET definition = excluded.definition, updated_at = CURRENT_TIMESTAMP""",
            (normalise(term), definition.strip()),
        )

    async def delete_term(self, term: str) -> bool:
        removed = await asyncio.to_thread(
            self._state.rowcount, "DELETE FROM glossary WHERE term = ?", (normalise(term),)
        )
        return removed > 0

    async def list_terms(self) -> dict[str, str]:
        try:
            rows = await asyncio.to_thread(
                self._state.execute, "SELECT term, definition FROM glossary ORDER BY term"
            )
        except Exception as exc:
            log.warning("Learned glossary unavailable: %s", exc)
            return {}
        return {r["term"]: r["definition"] for r in rows}
