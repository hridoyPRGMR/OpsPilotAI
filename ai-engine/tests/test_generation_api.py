"""Orchestration + HTTP tests with fake retriever/LLM (no database or model server)."""

import json
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from fastapi.testclient import TestClient

from opspilot_ai_engine.config import get_settings
from opspilot_ai_engine.contracts import SchemaMatch
from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.errors import DatabaseUnavailable
from opspilot_ai_engine.generation import SqlGenerator
from opspilot_ai_engine.main import Engine, app, get_engine

KEY = {"X-Engine-Key": get_settings().engine_api_key.get_secret_value()}

DIALECT = PostgresDialect("postgresql://never-used/none")  # never connects; gives the guard and the prompt wording


class FakeRetriever:
    def __init__(self, matches: list[SchemaMatch]) -> None:
        self.matches = matches

    async def retrieve(
        self, question: str, top_k: int, tables: Any = None, include: Any = ()
    ) -> list[SchemaMatch]:
        self.last_include = list(include)
        self.last_tables = tables
        self.last_query = question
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
    llm: FakeLlm,
    matches: list[SchemaMatch] | None = None,
    reasoning_effort: str | None = None,
    fallback: Any = None,
) -> TestClient:
    generator = SqlGenerator(
        FakeRetriever([FILM] if matches is None else matches),  # type: ignore[arg-type]
        llm,  # type: ignore[arg-type]
        model="test-model",
        temperature=0.0,
        max_tokens=256,
        max_attempts=2,
        max_rows=100,
        dialect=DIALECT,
        default_top_k=5,
        reasoning_effort=reasoning_effort,
        fallback_llm=fallback,
        fallback_model="fallback-model" if fallback is not None else None,
    )
    engine = Engine(dialect=None, catalog=None, retriever=None, generator=generator)  # type: ignore[arg-type]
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


# ── fallback model / provider outages ─────────────────────────────────────────

_REQUEST = httpx.Request("POST", "https://provider.example/v1/chat/completions")


def status_error(cls: type[openai.APIStatusError], code: int) -> openai.APIStatusError:
    return cls("secret provider detail", response=httpx.Response(code, request=_REQUEST), body=None)


class DownLlm(FakeLlm):
    """A model server that fails every call with the given exception."""

    def __init__(self, error: Exception) -> None:
        super().__init__([])
        self._error = error

    async def _create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs["messages"])
        self.kwargs.append(kwargs)
        raise self._error


QUESTION = {"question": "how many films?"}


def test_falls_back_when_primary_is_overloaded() -> None:
    primary = DownLlm(status_error(openai.InternalServerError, 503))
    fallback = FakeLlm([answer("SELECT COUNT(*) FROM film LIMIT 100")])
    res = make_client(primary, fallback=fallback).post(
        "/v1/sql/generate", json=QUESTION, headers=KEY
    )
    assert res.status_code == 200
    assert res.json()["model"] == "fallback-model"  # reports the model that really answered
    assert len(primary.calls) == 1 and len(fallback.calls) == 1


def test_falls_back_on_rate_limit_timeout_and_connection_errors() -> None:
    for error in (
        status_error(openai.RateLimitError, 429),
        openai.APITimeoutError(request=_REQUEST),
        openai.APIConnectionError(request=_REQUEST),
    ):
        fallback = FakeLlm([answer("SELECT 1 FROM film LIMIT 1")])
        res = make_client(DownLlm(error), fallback=fallback).post(
            "/v1/sql/generate", json=QUESTION, headers=KEY
        )
        assert res.status_code == 200, type(error).__name__
        assert res.json()["model"] == "fallback-model"


def test_does_not_fall_back_on_a_bad_request() -> None:
    primary = DownLlm(status_error(openai.BadRequestError, 400))
    fallback = FakeLlm([answer("SELECT 1 FROM film LIMIT 1")])
    res = make_client(primary, fallback=fallback).post(
        "/v1/sql/generate", json=QUESTION, headers=KEY
    )
    assert res.status_code == 502  # our request is at fault, a second model would not help
    assert fallback.calls == []


def test_both_models_down_gives_a_clear_message_without_provider_details() -> None:
    primary = DownLlm(status_error(openai.InternalServerError, 503))
    fallback = DownLlm(status_error(openai.RateLimitError, 429))
    res = make_client(primary, fallback=fallback).post(
        "/v1/sql/generate", json=QUESTION, headers=KEY
    )
    assert res.status_code == 503
    body = res.json()
    assert body["stage"] == "SqlGeneration" and "busy" in body["error"]
    assert "secret provider detail" not in res.text


def test_overload_without_a_fallback_is_503_not_a_generic_502() -> None:
    res = make_client(DownLlm(status_error(openai.InternalServerError, 503))).post(
        "/v1/sql/generate", json=QUESTION, headers=KEY
    )
    assert res.status_code == 503 and "busy" in res.json()["error"]


def test_self_correction_stays_on_the_fallback() -> None:
    primary = DownLlm(status_error(openai.InternalServerError, 503))
    fallback = FakeLlm([answer("DELETE FROM film"), answer("SELECT 1 FROM film LIMIT 1")])
    res = make_client(primary, fallback=fallback).post(
        "/v1/sql/generate", json=QUESTION, headers=KEY
    )
    assert res.status_code == 200 and res.json()["attempts"] == 2
    assert len(primary.calls) == 1  # not re-tried on every correction round
    assert len(fallback.calls) == 2


def test_reasoning_effort_is_never_sent_to_the_fallback() -> None:
    primary = DownLlm(status_error(openai.InternalServerError, 503))
    fallback = FakeLlm([answer("SELECT 1 FROM film LIMIT 1")])
    make_client(primary, reasoning_effort="low", fallback=fallback).post(
        "/v1/sql/generate", json=QUESTION, headers=KEY
    )
    assert primary.kwargs[0]["reasoning_effort"] == "low"
    assert "reasoning_effort" not in fallback.kwargs[0]


def test_follow_up_history_reaches_the_prompt_and_the_retrieval_query() -> None:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5")])
    retriever = FakeRetriever([FILM])
    generator = SqlGenerator(
        retriever,  # type: ignore[arg-type]
        llm,  # type: ignore[arg-type]
        model="m",
        temperature=0.0,
        max_tokens=256,
        max_attempts=1,
        max_rows=100,
        dialect=DIALECT,
        default_top_k=5,
    )
    engine = Engine(dialect=None, catalog=None, retriever=None, generator=generator)  # type: ignore[arg-type]
    app.dependency_overrides[get_engine] = lambda: engine
    res = TestClient(app).post(
        "/v1/sql/generate",
        json={
            "question": "and their titles?",
            "history": [
                {
                    "question": "films released in 2006",
                    "sql": "SELECT * FROM film\nWHERE release_year = 2006",
                }
            ],
        },
        headers=KEY,
    )
    assert res.status_code == 200
    system = llm.calls[0][0]["content"]
    assert "CONVERSATION SO FAR" in system
    assert "films released in 2006" in system
    assert "SQL: SELECT * FROM film WHERE release_year = 2006" in system  # one line
    assert llm.calls[0][1]["content"] == "and their titles?"
    assert retriever.last_query == "and their titles?"  # searched alone: the earlier SQL brings its tables
    assert res.json()["basedOnTurn"] == 0  # this model did not claim an earlier turn


@pytest.mark.parametrize(
    ("claimed", "expected"), [(1, 1), (0, 0), (2, 0), (3, 0), (-1, 0)]
)
def test_the_turn_the_model_built_on_is_passed_on_only_if_it_was_answered(claimed: int, expected: int) -> None:
    history = [{"question": "films of 2006", "sql": "SELECT 1"}, {"question": "cancelled ones", "asked": "Which?"}]
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5", based_on_turn=claimed)])
    res = make_client(llm).post("/v1/sql/generate", json={"question": "only 2007", "history": history}, headers=KEY)
    assert res.json()["basedOnTurn"] == expected


def _generate_with(history: list[dict], question: str) -> tuple[FakeLlm, FakeRetriever, dict]:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5")])
    retriever = FakeRetriever([FILM])
    generator = SqlGenerator(
        retriever,  # type: ignore[arg-type]
        llm,  # type: ignore[arg-type]
        model="m",
        temperature=0.0,
        max_tokens=256,
        max_attempts=1,
        max_rows=100,
        dialect=DIALECT,
        default_top_k=5,
    )
    engine = Engine(dialect=None, catalog=None, retriever=None, generator=generator)  # type: ignore[arg-type]
    app.dependency_overrides[get_engine] = lambda: engine
    res = TestClient(app).post("/v1/sql/generate", json={"question": question, "history": history}, headers=KEY)
    assert res.status_code == 200
    return llm, retriever, res.json()


ASKED_BACK = [{"question": "how many bookings were cancelled", "asked": "Which status means cancelled?"}]


def test_a_message_after_a_question_back_reaches_the_model_with_both_to_judge() -> None:
    # Nothing in "Status 2 means cancelled" says it is a reply, so the words are not used to decide.
    llm, retriever, body = _generate_with(ASKED_BACK, "Status 2 means cancelled")
    system = llm.calls[0][0]["content"]
    assert "how many bookings were cancelled" in system
    assert "You asked the user back: Which status means cancelled?" in system
    assert "EITHER the answer to it OR a completely different question" in system
    assert llm.calls[0][1]["content"] == "Status 2 means cancelled"  # the user's own words, not a merged string
    assert retriever.last_query == "how many bookings were cancelled Status 2 means cancelled"
    assert body["basedOnTurn"] == 0  # the page must not claim "understood in light of" for a possible new question


def test_an_unrelated_new_question_after_a_question_back_is_not_merged_into_the_old_one() -> None:
    llm, _, _ = _generate_with(ASKED_BACK, "Which five rooms earn the most?")
    system, user = llm.calls[0][0]["content"], llm.calls[0][1]["content"]
    assert user == "Which five rooms earn the most?"
    assert "ignore the unanswered turn completely" in system


def test_only_the_last_turn_counts_as_waiting_for_a_reply() -> None:
    answered = [*ASKED_BACK, {"question": "rooms by type", "sql": "SELECT 1"}]
    llm, _, _ = _generate_with(answered, "and their prices?")
    system = llm.calls[0][0]["content"]
    assert "THE LAST TURN WAS YOUR OWN QUESTION BACK" not in system


def test_the_models_presentation_hint_is_passed_on_and_unknown_values_become_auto() -> None:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5", presentation="trend")])
    res = make_client(llm).post("/v1/sql/generate", json={"question": "film titles per year"}, headers=KEY)
    assert res.json()["presentation"] == "trend"
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5", presentation="pie-chart-3d")])
    res = make_client(llm).post("/v1/sql/generate", json={"question": "film titles per year"}, headers=KEY)
    assert res.json()["presentation"] == "auto"


def test_assumptions_are_passed_on_and_tidied() -> None:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5", assumptions=["  \"cancelled\" taken as Status = 2 ", "", 7, "a", "b", "c", "d"])])
    res = make_client(llm).post("/v1/sql/generate", json={"question": "cancelled films"}, headers=KEY)
    assert res.json()["assumptions"] == ['"cancelled" taken as Status = 2', "a", "b", "c"]


def test_a_refusal_is_not_a_clarification_and_carries_no_sql() -> None:
    llm = FakeLlm([
        {
            "sql_query": "DELETE FROM film",
            "tables_used": [],
            "confidence_score": 0.9,
            "clarification_needed": True,
            "clarification_question": "Which films?",
            "refusal_reason": "I can only read data, not delete it.",
        }
    ])
    body = make_client(llm).post("/v1/sql/generate", json={"question": "delete all films"}, headers=KEY).json()
    assert body["refusalReason"] == "I can only read data, not delete it."
    assert body["sql"] is None and body["clarificationNeeded"] is False


def test_a_null_history_is_the_same_as_none() -> None:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5")])
    res = make_client(llm).post(
        "/v1/sql/generate", json={"question": "film titles", "history": None}, headers=KEY
    )
    assert res.status_code == 200
    assert "CONVERSATION" not in llm.calls[0][0]["content"]


def test_no_history_means_no_conversation_block() -> None:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5")])
    make_client(llm).post("/v1/sql/generate", json={"question": "film titles"}, headers=KEY)
    assert "CONVERSATION" not in llm.calls[0][0]["content"]


def test_history_is_capped() -> None:
    turns = [{"question": f"q{i}"} for i in range(6)]
    res = make_client(FakeLlm([])).post(
        "/v1/sql/generate", json={"question": "and now?", "history": turns}, headers=KEY
    )
    assert res.status_code == 422


def test_starter_questions_are_written_from_the_schema_and_cached() -> None:
    import asyncio

    from opspilot_ai_engine.contracts import Relationship, TableInfo
    from opspilot_ai_engine.schema_catalog import SchemaSnapshot, build_graph

    tables = [TableInfo(table_name="film", columns=[]), TableInfo(table_name="actor", columns=[])]
    snapshot = SchemaSnapshot(tables, [Relationship(from_table="film", from_column="a", to_table="actor", to_column="id")],
                              build_graph(tables, []))

    class Catalog:
        async def snapshot(self, **_: Any) -> SchemaSnapshot:
            return snapshot

    llm = FakeLlm([{"questions": ["How many films do we have?", "Which actors appear in the most films?", "x"]}])
    generator = SqlGenerator(
        FakeRetriever([FILM]), llm, model="m", temperature=0.0, max_tokens=256, max_attempts=2,  # type: ignore[arg-type]
        max_rows=100, dialect=DIALECT, default_top_k=5, catalog=Catalog(),  # type: ignore[arg-type]
    )
    first = asyncio.run(generator.suggest_questions(None))
    again = asyncio.run(generator.suggest_questions(None))
    assert first == again == ["How many films do we have?", "Which actors appear in the most films?"]  # too-short "x" dropped
    assert len(llm.calls) == 1  # the second call came from the cache
    assert "film" in llm.calls[0][0]["content"] and "SCHEMA" in llm.calls[0][0]["content"]


def test_column_descriptions_are_cleaned_and_never_reject_an_answer() -> None:
    from opspilot_ai_engine.contracts import SqlDraft

    draft = SqlDraft.model_validate(
        {
            "sql_query": "SELECT 1 AS n",
            "tables_used": ["t"],
            "confidence_score": 0.9,
            "columns": [
                {"name": "Revenue", "role": "TOTAL", "unit": "Money"},
                {"name": "Score", "role": "nonsense", "unit": "euros"},
                {"name": "  ", "role": "total", "unit": "none"},
                "not-a-dict",
            ],
        }
    )
    assert [(c.name, c.role, c.unit) for c in draft.columns] == [
        ("Revenue", "total", "money"),
        ("Score", "label", "none"),
    ]
    assert SqlDraft.model_validate(
        {"sql_query": "SELECT 1", "tables_used": ["t"], "confidence_score": 0.9, "columns": "oops"}
    ).columns == []


class _OkDialect:
    name = "postgresql"
    default_schema = "public"
    accepts_files = False

    async def ping(self, timeout: float = 0) -> None:
        return None


class _DownDialect:
    name = "postgresql"
    default_schema = "public"
    accepts_files = False

    """What a dialect does when the server refuses: it says the kind of failure, in words."""

    async def ping(self, timeout: float = 0) -> None:
        raise DatabaseUnavailable(DIALECT.describe_failure(OSError("connection refused: host=10.1.2.3 user=secretuser")))

    def describe_failure(self, exc: BaseException) -> str:
        return DIALECT.describe_failure(exc)


def _setup_client(dialect: Any) -> TestClient:
    catalog = SimpleNamespace(snapshot=lambda: _snapshot())
    retriever = SimpleNamespace(indexed_tables=lambda: _count(3))
    knowledge = SimpleNamespace(list_examples=lambda n: _empty([1, 2]), list_terms=lambda: _empty({"a": "b"}))
    engine = Engine(dialect=dialect, catalog=catalog, retriever=retriever, generator=None, knowledge=knowledge)  # type: ignore[arg-type]
    app.dependency_overrides[get_engine] = lambda: engine
    return TestClient(app)


async def _snapshot():
    return SimpleNamespace(tables=[1, 2, 3, 4])


async def _count(n: int) -> int:
    return n


async def _empty(value: Any) -> Any:
    return value


def test_setup_status_reports_what_is_true_without_secrets() -> None:
    res = _setup_client(_OkDialect()).get("/v1/setup/status", headers=KEY)
    body = res.json()
    assert res.status_code == 200, body
    assert body["databaseOk"] is True and body["databaseError"] is None
    assert (body["tablesVisible"], body["tablesIndexed"], body["learnedExamples"], body["learnedTerms"]) == (4, 3, 2, 1)
    assert {"llmModel", "embeddingModel", "embeddingDimensions", "schemaName"} <= set(body)


def test_setup_status_names_the_kind_of_failure_but_never_the_host_or_user() -> None:
    res = _setup_client(_DownDialect()).get("/v1/setup/status", headers=KEY)
    body = res.json()
    assert res.status_code == 200 and body["databaseOk"] is False
    assert body["databaseError"] == "Nothing is listening on that host and port."
    assert "10.1.2.3" not in res.text and "secretuser" not in res.text


def test_each_model_call_logs_its_tokens_and_no_text(caplog: pytest.LogCaptureFixture) -> None:
    llm = FakeLlm([answer("SELECT title FROM film LIMIT 5")])
    create = llm.chat.completions.create

    async def with_usage(**kwargs: Any) -> Any:
        completion = await create(**kwargs)
        completion.usage = SimpleNamespace(
            prompt_tokens=3200, completion_tokens=250, total_tokens=3450,
            prompt_tokens_details=SimpleNamespace(cached_tokens=1800),
        )
        return completion

    llm.chat.completions.create = with_usage
    history = [{"question": "films of Zanzibar", "sql": "SELECT 1"}]
    with caplog.at_level("INFO", logger="opspilot_ai_engine.generation"):
        make_client(llm).post("/v1/sql/generate", json={"question": "and their Quokkas?", "history": history}, headers=KEY)
    line = next(r.getMessage() for r in caplog.records if r.getMessage().startswith("Tokens:"))
    assert "input=3200 cached=1800 output=250 total=3450 attempt=1" in line
    assert "turns=1" in line
    assert "Zanzibar" not in line and "Quokkas" not in line
