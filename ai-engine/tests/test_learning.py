"""Policy check for stored SQL, verified examples and learned definitions (fakes, no database)."""

from typing import Any

import pytest
from fastapi.testclient import TestClient

from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.generation import SqlGenerator
from opspilot_ai_engine.learning import Example, matching_terms
from opspilot_ai_engine.main import Engine, app, get_engine
from opspilot_ai_engine.schema_policy import (
    DEFAULT_PII_COLUMNS,
    SchemaNotes,
    SchemaVisibility,
    split_csv,
)
from tests.test_generation_api import KEY, FakeLlm, FakeRetriever, answer
from tests.test_policy import FakeCatalog, match

DIALECT = PostgresDialect("postgresql://never-used/none")  # never connects; gives the guard and the prompt wording


class FakeKnowledge:
    def __init__(self, examples: list[Example] | None = None, terms: dict[str, str] | None = None):
        self.examples = examples or []
        self.terms = terms or {}
        self.added: list[tuple[str, str, str | None]] = []
        self.deleted: list[int] = []
        self.asked: list[tuple[str, int, float]] = []

    async def add_example(self, question: str, sql: str, schema_version: str | None) -> int:
        self.added.append((question, sql, schema_version))
        return len(self.added)

    async def similar(self, question: str, limit: int, min_score: float) -> list[Example]:
        self.asked.append((question, limit, min_score))
        return self.examples[:limit]

    async def list_examples(self, limit: int) -> list[Example]:
        return self.examples[:limit]

    async def delete_example(self, example_id: int) -> bool:
        self.deleted.append(example_id)
        return example_id == 1

    async def put_term(self, term: str, definition: str) -> None:
        self.terms[term.lower()] = definition

    async def delete_term(self, term: str) -> bool:
        return self.terms.pop(term.lower(), None) is not None

    async def list_terms(self) -> dict[str, str]:
        return dict(self.terms)


def make(llm: FakeLlm, knowledge: FakeKnowledge, catalog: FakeCatalog | None = None) -> TestClient:
    generator = SqlGenerator(
        FakeRetriever([match("Bookings")]),  # type: ignore[arg-type]
        llm,  # type: ignore[arg-type]
        model="m",
        temperature=0.0,
        max_tokens=256,
        max_attempts=1,
        max_rows=100,
        dialect=DIALECT,
        default_top_k=5,
        catalog=catalog or FakeCatalog(),  # type: ignore[arg-type]
        pii_patterns=split_csv(DEFAULT_PII_COLUMNS),
        knowledge=knowledge,
        examples_per_question=2,
        examples_min_score=0.8,
    )
    engine = Engine(
        dialect=None,
        catalog=None,
        retriever=None,
        generator=generator,
        knowledge=knowledge,  # type: ignore[arg-type]
    )
    app.dependency_overrides[get_engine] = lambda: engine
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset():
    yield
    app.dependency_overrides.clear()


def generate(c: TestClient, **body: Any) -> Any:
    return c.post("/v1/sql/generate", json={"question": "total by user", **body}, headers=KEY)


GOOD = Example(1, "total revenue", 'SELECT sum("Total") FROM "Bookings"')


def test_verified_examples_reach_the_prompt() -> None:
    llm = FakeLlm([answer('SELECT sum("Total") FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    knowledge = FakeKnowledge([GOOD])
    assert generate(make(llm, knowledge)).status_code == 200
    system = llm.calls[0][0]["content"]
    assert "VERIFIED EXAMPLES" in system
    assert "Question: total revenue" in system
    assert 'SQL: SELECT sum("Total") FROM "Bookings"' in system
    assert knowledge.asked[0][2] == 0.8  # the configured similarity floor is used


def test_examples_using_tables_the_caller_may_not_see_are_left_out() -> None:
    llm = FakeLlm([answer('SELECT 1 FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    secret = Example(2, "show secrets", 'SELECT "Value" FROM "Secrets"')
    knowledge = FakeKnowledge([secret, GOOD])
    generate(make(llm, knowledge), allowedTables=["Bookings"])
    system = llm.calls[0][0]["content"]
    assert "Secrets" not in system
    assert "total revenue" in system


def test_an_example_that_probes_pii_is_left_out_for_a_masked_caller() -> None:
    llm = FakeLlm([answer('SELECT 1 FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    probing = Example(3, "who is ana", 'SELECT "Name" FROM "Users" WHERE "Email" = \'ana@x.com\'')
    generate(make(llm, FakeKnowledge([probing])), maskPii=True)
    assert "VERIFIED EXAMPLES" not in llm.calls[0][0]["content"]
    llm2 = FakeLlm([answer('SELECT 1 FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    generate(make(llm2, FakeKnowledge([probing])), maskPii=False)
    assert "who is ana" in llm2.calls[0][0]["content"]


def test_no_examples_means_no_block() -> None:
    llm = FakeLlm([answer('SELECT 1 FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    generate(make(llm, FakeKnowledge()))
    assert "VERIFIED EXAMPLES" not in llm.calls[0][0]["content"]


def test_learned_definitions_are_added_only_when_the_term_is_in_the_question() -> None:
    knowledge = FakeKnowledge(terms={"revenue": "Paid bookings only, refunds excluded"})
    llm = FakeLlm([answer('SELECT 1 FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    generate(make(llm, knowledge), question="total revenue by month")
    system = llm.calls[0][0]["content"]
    assert "BUSINESS DEFINITIONS" in system and "refunds excluded" in system

    llm2 = FakeLlm([answer('SELECT 1 FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    generate(make(llm2, knowledge), question="how many rooms")
    assert "refunds excluded" not in llm2.calls[0][0]["content"]


def test_term_matching_is_whole_word() -> None:
    terms = {"vip": "A guest with 5+ stays", "net revenue": "After refunds"}
    assert matching_terms(terms, "list VIP guests") == {"vip": "A guest with 5+ stays"}
    assert matching_terms(terms, "vipers") == {}
    assert "net revenue" in matching_terms(terms, "Net   Revenue by month")


def test_check_applies_the_policy_to_stored_sql() -> None:
    c = make(FakeLlm([]), FakeKnowledge())
    ok = c.post("/v1/sql/check", json={"sql": 'SELECT "Id" FROM "Bookings"'}, headers=KEY)
    assert ok.status_code == 200 and ok.json()["tablesUsed"] == ["Bookings"]

    other = c.post(
        "/v1/sql/check",
        json={"sql": 'SELECT "Value" FROM "Secrets"', "allowedTables": ["Bookings"]},
        headers=KEY,
    )
    assert other.status_code == 422

    masked = c.post(
        "/v1/sql/check", json={"sql": 'SELECT "Email" FROM "Users"', "maskPii": True}, headers=KEY
    )
    assert masked.status_code == 200
    assert masked.json()["maskedColumns"] == ["Email"]
    assert "'***'" in masked.json()["sql"]

    bad = c.post("/v1/sql/check", json={"sql": 'DELETE FROM "Bookings"'}, headers=KEY)
    assert bad.status_code == 422


def test_check_refuses_when_no_table_is_available() -> None:
    c = make(
        FakeLlm([]),
        FakeKnowledge(),
        FakeCatalog(SchemaVisibility.build(["Users"], [], SchemaNotes())),
    )
    res = c.post(
        "/v1/sql/check",
        json={"sql": 'SELECT 1 FROM "Users"', "allowedTables": ["Bookings"]},
        headers=KEY,
    )
    assert res.status_code == 403


def test_examples_api_validates_before_storing() -> None:
    knowledge = FakeKnowledge()
    c = make(FakeLlm([]), knowledge)
    ok = c.post(
        "/v1/examples",
        json={
            "question": "total revenue",
            "sql": 'SELECT sum("Total") FROM "Bookings"',
            "schemaVersion": "abc",
        },
        headers=KEY,
    )
    assert ok.status_code == 200 and ok.json()["id"] == 1
    assert knowledge.added[0][2] == "abc"
    bad = c.post(
        "/v1/examples",
        json={"question": "wipe it", "sql": 'DELETE FROM "Bookings"'},
        headers=KEY,
    )
    assert bad.status_code == 422 and len(knowledge.added) == 1


def test_examples_and_glossary_endpoints() -> None:
    knowledge = FakeKnowledge([GOOD])
    c = make(FakeLlm([]), knowledge)
    assert c.get("/v1/examples", headers=KEY).json()[0]["question"] == "total revenue"
    assert c.delete("/v1/examples/1", headers=KEY).status_code == 204
    assert c.delete("/v1/examples/9", headers=KEY).status_code == 404
    assert (
        c.put(
            "/v1/glossary", json={"term": "VIP", "definition": "5+ stays"}, headers=KEY
        ).status_code
        == 204
    )
    assert c.get("/v1/glossary", headers=KEY).json() == {"vip": "5+ stays"}
    assert c.delete("/v1/glossary/vip", headers=KEY).status_code == 204
    assert c.delete("/v1/glossary/vip", headers=KEY).status_code == 404
    assert (
        c.put("/v1/glossary", json={"term": "x", "definition": "short"}, headers=KEY).status_code
        == 422
    )


def test_learning_endpoints_need_the_engine_key() -> None:
    c = make(FakeLlm([]), FakeKnowledge())
    assert c.get("/v1/examples").status_code == 401
    assert c.post("/v1/sql/check", json={"sql": "SELECT 1"}).status_code == 401


def test_the_engines_own_tables_are_never_treated_as_user_data() -> None:
    from opspilot_ai_engine.dialects.postgres.introspection import _TABLES_SQL
    from opspilot_ai_engine.dialects.postgres.legacy import ENGINE_TABLES

    assert set(ENGINE_TABLES) == {"schema_embeddings", "verified_examples", "learned_glossary"}
    assert "engine_tables" in _TABLES_SQL
