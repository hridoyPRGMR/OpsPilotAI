"""The Dialect interface: what the engine takes from it, shown with a second, deliberately different dialect."""

import asyncio
from datetime import date

import pytest
from fastapi.testclient import TestClient

from opspilot_ai_engine.contracts import ColumnInfo, Relationship, SchemaMatch, TableInfo
from opspilot_ai_engine.dialects import SUPPORTED, create_dialect
from opspilot_ai_engine.dialects.base import Advice, Dialect, quote_if_needed
from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.errors import DatabaseUnavailable
from opspilot_ai_engine.generation import build_messages
from opspilot_ai_engine.main import Engine, app, get_engine
from opspilot_ai_engine.schema_catalog import SchemaCatalog
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy

KEY = {"X-Engine-Key": "test-engine-key-0123456789"}


class BacktickDialect(Dialect):
    """A made-up database that quotes with backticks, has no WITH TIES and keeps no dead rows."""

    name = "toydb"
    display_name = "ToyDB"
    syntax_rule = "Write ToyDB SQL. Quote every name with backticks."
    ties_syntax = "ORDER BY ... LIMIT 1 (and repeat the sort key in a subquery to find ties)"
    code_types = frozenset({"int", "varchar"})
    advice = Advice(create_index=lambda t, cols: f"ADD INDEX ON {t}", reclaim_space=lambda t: None)

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def open(self) -> None: ...
    async def close(self) -> None: ...

    async def ping(self, timeout: float = 3) -> None:
        raise DatabaseUnavailable("toy is down")

    def describe_failure(self, exc: BaseException) -> str:
        return "toy is down"

    async def tables(self, schema: str) -> list[TableInfo]:
        self.calls.append(f"tables:{schema}")
        return [
            TableInfo(table_name="order", columns=[ColumnInfo(name="id", data_type="int", is_primary_key=True)]),
        ]

    async def relationships(self, schema: str) -> list[Relationship]:
        return []

    async def value_statistics(self, schema: str, max_values: int):  # noqa: ANN201
        return []

    def quote_ident(self, name: str) -> str:
        return f"`{name}`"

    def enforce(self, sql: str, policy: SqlPolicy) -> GuardResult:
        return GuardResult(sql=sql, relations=(), masked_columns=())

    def assert_read_only(self, sql: str) -> str:
        return sql

    def is_ordered(self, sql: str) -> bool:
        return "order by" in sql.lower()

    async def run_read_only(self, sql, *, timeout_seconds, max_rows):  # noqa: ANN001, ANN201
        return [], False

    async def health(self, schema, visible, growth=1.0):  # noqa: ANN001, ANN201
        raise NotImplementedError

    async def explain(self, schema, sql, visible):  # noqa: ANN001, ANN201
        raise NotImplementedError


def _match() -> SchemaMatch:
    return SchemaMatch(table_name="order", schema_text="Table: `order`", score=0.9)


def test_the_prompt_speaks_the_dialects_language_and_nothing_else() -> None:
    postgres = build_messages("How many?", [_match()], 100, PostgresDialect("postgresql://x"))[0]["content"]
    toy = build_messages("How many?", [_match()], 100, BacktickDialect())[0]["content"]
    assert "expert PostgreSQL engineer" in postgres and "FETCH FIRST 1 ROWS WITH TIES" in postgres
    assert "double quotes" in postgres
    assert "expert ToyDB engineer" in toy and "Quote every name with backticks" in toy
    assert "LIMIT 1 (and repeat the sort key" in toy
    assert "PostgreSQL" not in toy and "Postgres" not in toy and "WITH TIES" not in toy


def test_the_catalog_documents_a_schema_with_the_dialects_quoting_and_introspection() -> None:
    toy = BacktickDialect()
    snapshot = asyncio.run(SchemaCatalog(toy, "main", 60).snapshot())
    assert toy.calls == ["tables:main"]
    document = next(iter(snapshot.documents().values()))
    assert "Table: `order`" in document and "- `id` (int)" in document


def test_an_unknown_database_is_refused_by_name_and_the_supported_ones_are_listed() -> None:
    with pytest.raises(ValueError, match=r"Unknown DB_DIALECT 'oracle'.*postgresql, mysql, sqlserver, sqlite"):
        create_dialect("oracle", "oracle://x")
    assert SUPPORTED == ("postgresql", "mysql", "sqlserver", "sqlite")
    assert isinstance(create_dialect("PostgreSQL", "postgresql://x"), PostgresDialect)


def test_quoting_follows_ansi_rules_a_dialect_can_reuse() -> None:
    assert quote_if_needed("bookings", frozenset()) == "bookings"
    assert quote_if_needed("Bookings", frozenset()) == '"Bookings"'
    assert quote_if_needed("order", frozenset({"order"})) == '"order"'
    assert quote_if_needed('we"ird', frozenset()) == '"we""ird"'
    assert quote_if_needed("a`b", frozenset(), "`") == "`a``b`"


def test_postgres_failure_text_names_the_kind_never_the_host_or_user() -> None:
    d = PostgresDialect("postgresql://x")
    cases = {
        'FATAL: password authentication failed for user "bob"': "The database refused the user name or password.",
        'FATAL: database "nope" does not exist': "The database name does not exist on that server.",
        "connection timeout expired": "The server did not answer in time (wrong host or port, a firewall, or the server is down).",
        "could not translate host name db.internal to address": "The host name could not be found.",
        "connection refused: host=10.1.2.3 user=secretuser": "Nothing is listening on that host and port.",
    }
    for raw, expected in cases.items():
        assert d.describe_failure(OSError(raw)) == expected
    odd = d.describe_failure(RuntimeError("host=10.1.2.3 password=hunter2"))
    assert odd == "The database could not be used (RuntimeError)." and "10.1.2.3" not in odd


def test_an_unreachable_database_is_a_503_with_a_fixed_sentence() -> None:
    class Down:
        async def snapshot(self, **_):  # noqa: ANN001, ANN202
            raise DatabaseUnavailable("host=10.1.2.3 refused")

    engine = Engine(dialect=None, catalog=Down(), retriever=None, generator=None)  # type: ignore[arg-type]
    app.dependency_overrides[get_engine] = lambda: engine
    try:
        res = TestClient(app).get("/v1/schema/semantic", headers=KEY)
    finally:
        app.dependency_overrides.clear()
    assert res.status_code == 503
    assert res.json()["error"] == "The schema database is unavailable." and "10.1.2.3" not in res.text


def test_the_prompt_tells_the_model_todays_date() -> None:
    dialect = PostgresDialect("postgresql://x")
    pinned = build_messages("Sales of December", [_match()], 100, dialect, today=date(2026, 12, 27))[0]["content"]
    assert "Today is Sunday, 2026-12-27." in pinned
    default = build_messages("Sales of December", [_match()], 100, dialect)[0]["content"]
    assert date.today().isoformat() in default


def test_the_prompt_asks_for_assumptions_a_user_can_read() -> None:
    prompt = build_messages("Top rooms", [_match()], 100, PostgresDialect("postgresql://x"))[0]["content"]
    assert "never about turns" in prompt
