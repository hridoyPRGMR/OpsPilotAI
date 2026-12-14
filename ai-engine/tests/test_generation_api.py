"""Orchestration + HTTP tests with fake retriever/LLM (no database or model server)."""

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opspilot_ai_engine.config import get_settings
from opspilot_ai_engine.contracts import SchemaMatch
from opspilot_ai_engine.generation import SqlGenerator
from opspilot_ai_engine.main import Engine, app, get_engine

KEY = {"X-Engine-Key": get_settings().engine_api_key.get_secret_value()}


class FakeRetriever:
    def __init__(self, matches: list[SchemaMatch]) -> None:
        self.matches = matches

    async def retrieve(self, question: str, top_k: int) -> list[SchemaMatch]:
        return self.matches[:top_k]


class FakeLlm:
    """Mimics AsyncOpenAI.chat.completions.create, replaying scripted JSON answers."""

    def __init__(self, answers: list[dict[str, Any]]) -> None:
        self._answers = iter(answers)
        self.calls: list[list[dict[str, str]]] = []
        self.kwargs: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs["messages"])
        self.kwargs.append(kwargs)
        message = SimpleNamespace(content=json.dumps(next(self._answers)), refusal=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


FILM = SchemaMatch(table_name="film", schema_text="Table: film\nColumns:\n  - title", score=0.9)


def answer(sql: str, conf: float = 0.9, tables: list[str] | None = None, **extra: Any) -> dict:
    return {
        "sql_query": sql,
        "tables_used": tables if tables is not None else ["film"],
        "confidence_score": conf,
        "clarification_needed": False,
        "clarification_question": None,
        **extra,
    }


def make_client(
    llm: FakeLlm, matches: list[SchemaMatch] | None = None, reasoning_effort: str | None = None
) -> TestClient:
    generator = SqlGenerator(
        FakeRetriever([FILM] if matches is None else matches),  # type: ignore[arg-type]
        llm,  # type: ignore[arg-type]
        model="test-model",
        temperature=0.0,
        max_tokens=256,
        max_attempts=2,
        max_rows=100,
        default_top_k=5,
        reasoning_effort=reasoning_effort,
    )
    engine = Engine(pool=None, catalog=None, retriever=None, generator=generator)  # type: ignore[arg-type]
    app.dependency_overrides[get_engine] = lambda: engine
    return TestClient(app)  # no `with`: lifespan (DB pool) is not started


@pytest.fixture(autouse=True)
def _reset_overrides():
    yield
    app.dependency_overrides.clear()


def test_requires_engine_key() -> None:
    client = make_client(FakeLlm([]))
    res = client.post("/v1/sql/generate", json={"question": "how many films?"})
    assert res.status_code == 401


def test_generates_sql() -> None:
    llm = FakeLlm([answer("SELECT COUNT(*) FROM film LIMIT 100;")])
    res = make_client(llm).post(
        "/v1/sql/generate", json={"question": "how many films?"}, headers=KEY
    )
    assert res.status_code == 200
    body = res.json()
    assert body["sql"] == "SELECT COUNT(*) FROM film LIMIT 100"
    assert body["tablesUsed"] == ["film"]
    assert body["relevantTables"] == ["film"]
    assert body["attempts"] == 1
    assert "film" in llm.calls[0][0]["content"]  # schema injected into the system prompt


def test_self_corrects_after_unsafe_answer() -> None:
    llm = FakeLlm([answer("DELETE FROM film"), answer("SELECT title FROM film LIMIT 5")])
    res = make_client(llm).post("/v1/sql/generate", json={"question": "film titles"}, headers=KEY)
    assert res.status_code == 200
    assert res.json()["attempts"] == 2
    feedback = llm.calls[1][-1]["content"]
    assert "rejected" in feedback and "Unsafe SQL blocked" in feedback


def test_rejects_hallucinated_tables_then_fails() -> None:
    bad = answer("SELECT * FROM payments LIMIT 5", tables=["payments"])
    res = make_client(FakeLlm([bad, bad])).post(
        "/v1/sql/generate", json={"question": "payments"}, headers=KEY
    )
    assert res.status_code == 422
    assert res.json()["stage"] == "SqlValidation"
    assert "payments" in res.json()["error"]


def test_returns_clarification() -> None:
    clarify = answer("", conf=0.4, clarification_needed=True, clarification_question="Which store?")
    res = make_client(FakeLlm([clarify])).post(
        "/v1/sql/generate", json={"question": "sales last month"}, headers=KEY
    )
    body = res.json()
    assert res.status_code == 200
    assert body["clarificationNeeded"] is True
    assert body["sql"] is None
    assert body["clarificationQuestion"] == "Which store?"


def test_empty_index_is_schema_retrieval_error() -> None:
    res = make_client(FakeLlm([]), matches=[]).post(
        "/v1/sql/generate", json={"question": "anything"}, headers=KEY
    )
    assert res.status_code == 422
    assert res.json()["stage"] == "SchemaRetrieval"


def test_healthz_is_anonymous() -> None:
    assert TestClient(app).get("/healthz").json() == {"status": "ok"}


def test_reasoning_effort_only_sent_when_configured() -> None:
    llm = FakeLlm([answer("SELECT 1 FROM film LIMIT 1")] * 2)
    make_client(llm).post("/v1/sql/generate", json={"question": "films?"}, headers=KEY)
    assert "reasoning_effort" not in llm.kwargs[0]

    make_client(llm, reasoning_effort="low").post(
        "/v1/sql/generate", json={"question": "films?"}, headers=KEY
    )
    assert llm.kwargs[1]["reasoning_effort"] == "low"


def test_empty_clarification_string_means_none() -> None:
    llm = FakeLlm([answer("SELECT 1 FROM film LIMIT 1", clarification_question="")])
    res = make_client(llm).post("/v1/sql/generate", json={"question": "films?"}, headers=KEY)
    assert res.status_code == 200
    assert res.json()["clarificationQuestion"] is None
