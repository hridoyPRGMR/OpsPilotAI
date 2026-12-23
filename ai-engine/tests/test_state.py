"""The engine's own memory (state.py): same answers as the pgvector index it replaced, and it never needs your database."""

import asyncio
import math
import random

import pytest

from opspilot_ai_engine.dialects.postgres.legacy import import_legacy
from opspilot_ai_engine.learning import LocalKnowledge
from opspilot_ai_engine.retrieval import SchemaRetriever, VectorStore
from opspilot_ai_engine.state import StateDb, best_matches, pack


def run(coro):
    return asyncio.run(coro)


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def vectors(n: int, dims: int = 16, seed: int = 7) -> list[list[float]]:
    rnd = random.Random(seed)
    return [[rnd.uniform(-1, 1) for _ in range(dims)] for _ in range(n)]


def test_ranking_equals_plain_cosine_similarity_which_is_what_pgvector_computed() -> None:
    """pgvector's `1 - (embedding <=> q)` over an exact scan is cosine similarity: the order must be identical."""
    docs = vectors(60)
    query = vectors(1, seed=99)[0]
    got = best_matches(query, ((f"t{i}", pack(v)) for i, v in enumerate(docs)), 10)
    expected = sorted(((f"t{i}", cosine(query, v)) for i, v in enumerate(docs)), key=lambda x: x[1], reverse=True)[:10]
    assert [k for k, _ in got] == [k for k, _ in expected]
    for (_, score), (_, want) in zip(got, expected, strict=True):
        assert score == pytest.approx(want, abs=1e-5)


def test_search_respects_the_table_filter_before_the_cut_to_top_k() -> None:
    state = StateDb(":memory:")
    store = VectorStore(state, 16)
    docs = vectors(20)
    run(store.replace_all([(f"t{i}", f"doc {i}", v, "{}") for i, v in enumerate(docs)]))
    query = docs[0]
    assert run(store.search(query, 1))[0].table_name == "t0"
    only = run(store.search(query, 3, {"t5", "t6"}))  # the best table overall is not allowed: still two answers
    assert {m.table_name for m in only} == {"t5", "t6"}


def test_the_index_survives_a_restart_so_embeddings_are_not_paid_for_twice(tmp_path) -> None:
    path = str(tmp_path / "state.sqlite")
    first = StateDb(path)
    docs = vectors(5)
    run(VectorStore(first, 16).replace_all([(f"t{i}", f"doc {i}", v, "{}") for i, v in enumerate(docs)]))
    first.close()
    reopened = VectorStore(StateDb(path), 16)
    assert not run(reopened.is_empty())
    assert run(reopened.search(docs[3], 1))[0].table_name == "t3"


def test_a_new_embedding_size_drops_only_the_derived_index_and_never_crashes_a_search() -> None:
    state = StateDb(":memory:")
    old = VectorStore(state, 16)
    run(old.replace_all([("t", "doc", vectors(1)[0], "{}")]))
    new = VectorStore(state, 8)
    assert run(new.search([0.1] * 8, 3)) == []  # nothing of the right size yet
    run(new.ensure_collection())
    assert run(new.is_empty())


def test_replace_all_is_atomic() -> None:
    state = StateDb(":memory:")
    store = VectorStore(state, 4)
    run(store.replace_all([("a", "A", [1, 0, 0, 0], "{}")]))
    with pytest.raises(Exception):  # noqa: B017, PT011 - a bad row (vector of None) must not wipe the old index
        run(store.replace_all([("b", "B", None, "{}")]))  # type: ignore[list-item]
    assert [m.table_name for m in run(store.search([1, 0, 0, 0], 5))] == ["a"]


class FakeEmbedder:
    """Deterministic: texts that share words share direction."""

    async def embed_one(self, text: str) -> list[float]:
        words = ["revenue", "hotel", "user", "refund", "city", "booking"]
        return [1.0 + text.lower().count(w) * 3 for w in words]


def test_verified_examples_are_found_by_meaning_and_can_be_replaced_and_deleted() -> None:
    knowledge = LocalKnowledge(StateDb(":memory:"), FakeEmbedder(), 6)  # type: ignore[arg-type]

    async def scenario() -> None:
        first = await knowledge.add_example("revenue per hotel", "SELECT 1", "v1")
        await knowledge.add_example("users per city", "SELECT 2", "v1")
        same = await knowledge.add_example("Revenue  per hotel", "SELECT 3", "v2")  # same question, new SQL
        assert same == first
        found = await knowledge.similar("total revenue for each hotel", 2, 0.0)
        assert found[0].sql == "SELECT 3"
        assert await knowledge.similar("anything", 5, 2.0) == []  # nothing is that similar
        assert await knowledge.delete_example(first) and not await knowledge.delete_example(first)
        assert [e.question for e in await knowledge.list_examples(10)] == ["users per city"]

    run(scenario())


def test_definitions_are_stored_normalised_and_listed() -> None:
    knowledge = LocalKnowledge(StateDb(":memory:"), FakeEmbedder(), 6)  # type: ignore[arg-type]

    async def scenario() -> None:
        await knowledge.put_term("  Net  Revenue ", "revenue minus refunds")
        await knowledge.put_term("net revenue", "revenue minus refunds and tax")  # replaces
        assert await knowledge.list_terms() == {"net revenue": "revenue minus refunds and tax"}
        assert await knowledge.delete_term("NET REVENUE")
        assert await knowledge.list_terms() == {}

    run(scenario())


class _Cursor:
    def __init__(self, rows):
        self._rows = rows

    async def fetchone(self):
        return self._rows[0]

    async def fetchall(self):
        return self._rows


class _Conn:
    def __init__(self, has_tables: bool):
        self.has_tables = has_tables
        self.sql: list[str] = []

    async def execute(self, sql, params=None):
        self.sql.append(sql)
        if "to_regclass" in sql:
            return _Cursor([("verified_examples", "learned_glossary") if self.has_tables else (None, None)])
        if "verified_examples" in sql:
            return _Cursor([("revenue per hotel", "revenue per hotel", "SELECT 1", "v1", "[1.0,0.0,0.5]")])
        return _Cursor([("net revenue", "minus refunds")])


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def connection(self):
        conn = self.conn

        class Ctx:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return Ctx()


def test_what_an_earlier_version_stored_in_your_database_is_copied_once_by_reading_only() -> None:
    state = StateDb(":memory:")
    conn = _Conn(True)
    run(import_legacy(_Pool(conn), state, 3))
    knowledge = LocalKnowledge(state, FakeEmbedder(), 3)  # type: ignore[arg-type]
    assert [e.sql for e in run(knowledge.list_examples(5))] == ["SELECT 1"]
    assert run(knowledge.list_terms()) == {"net revenue": "minus refunds"}
    assert all(s.lstrip().upper().startswith("SELECT") for s in conn.sql), conn.sql  # read only
    again = _Conn(True)
    run(import_legacy(_Pool(again), state, 3))
    assert again.sql == []  # done once


def test_nothing_to_import_is_fine_and_a_database_error_is_retried_at_the_next_start() -> None:
    state = StateDb(":memory:")
    run(import_legacy(_Pool(_Conn(False)), state, 3))
    assert state.meta("legacy_import_done") == "1"

    broken = StateDb(":memory:")

    class Boom:
        def connection(self):
            raise RuntimeError("database not reachable yet")

    run(import_legacy(Boom(), broken, 3))
    assert broken.meta("legacy_import_done") is None


def test_the_first_question_builds_the_index_itself_exactly_once() -> None:
    state = StateDb(":memory:")
    store = VectorStore(state, 4)
    calls = {"n": 0}

    class Catalog:
        async def snapshot(self, refresh: bool = False):
            raise AssertionError("not used here")

    class Retriever(SchemaRetriever):
        async def rebuild_index(self):  # type: ignore[override]
            calls["n"] += 1
            await store.replace_all([("t", "doc", [1, 0, 0, 0], "{}")])

    class Embedder:
        async def embed_one(self, text: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0]

    retriever = Retriever(Catalog(), Embedder(), store)  # type: ignore[arg-type]

    async def scenario() -> None:
        results = await asyncio.gather(retriever.retrieve("q", 3), retriever.retrieve("q", 3))
        assert all([m.table_name for m in r] == ["t"] for r in results)

    run(scenario())
    assert calls["n"] == 1
