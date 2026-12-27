"""Schema visibility/notes and policy enforcement inside generation (fake catalog, fake LLM)."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from opspilot_ai_engine.contracts import ColumnInfo, Relationship, SchemaMatch, TableInfo
from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.generation import SqlGenerator
from opspilot_ai_engine.main import Engine, app, get_engine
from opspilot_ai_engine.schema_catalog import SchemaSnapshot, build_graph
from opspilot_ai_engine.schema_policy import (
    DEFAULT_PII_COLUMNS,
    SchemaNotes,
    SchemaVisibility,
    split_csv,
)
from tests.test_generation_api import KEY, FakeLlm, FakeRetriever, answer

DIALECT = PostgresDialect("postgresql://never-used/none")  # never connects; gives the guard and the prompt wording


def table(name: str, *columns: str) -> TableInfo:
    return TableInfo(
        table_name=name, columns=[ColumnInfo(name=c, data_type="text") for c in columns]
    )


TABLES = [
    table("Users", "Id", "Name", "Email", "Phone", "InternalNote"),
    table("Bookings", "Id", "UserId", "Total"),
    table("Secrets", "Id", "Value"),
]
FKS = [Relationship(from_table="Bookings", from_column="UserId", to_table="Users", to_column="Id")]


class FakeCatalog:
    def __init__(self, visibility: SchemaVisibility | None = None) -> None:
        self.visibility = visibility or SchemaVisibility()
        self.schema = "public"
        tables, rels = self.visibility.apply(TABLES, FKS)
        self._snapshot = SchemaSnapshot(tables, rels, build_graph(tables, rels))

    async def snapshot(self) -> SchemaSnapshot:
        return self._snapshot


def match(name: str) -> SchemaMatch:
    return SchemaMatch(table_name=name, schema_text=f"Table: {name}", score=0.9)


def client(
    llm: FakeLlm, matches: list[str], catalog: FakeCatalog
) -> tuple[TestClient, FakeRetriever]:
    retriever = FakeRetriever([match(m) for m in matches])
    generator = SqlGenerator(
        retriever,  # type: ignore[arg-type]
        llm,  # type: ignore[arg-type]
        model="m",
        temperature=0.0,
        max_tokens=256,
        max_attempts=2,
        max_rows=100,
        dialect=DIALECT,
        default_top_k=5,
        catalog=catalog,  # type: ignore[arg-type]
        pii_patterns=split_csv(DEFAULT_PII_COLUMNS),
    )
    engine = Engine(dialect=None, catalog=None, retriever=None, generator=generator)  # type: ignore[arg-type]
    app.dependency_overrides[get_engine] = lambda: engine
    return TestClient(app), retriever


@pytest.fixture(autouse=True)
def _reset():
    yield
    app.dependency_overrides.clear()


def post(c: TestClient, **body: Any) -> Any:
    return c.post("/v1/sql/generate", json={"question": "who booked?", **body}, headers=KEY)


# ── Visibility + notes ────────────────────────────────────────────────────────


def test_allowlist_hides_tables_and_their_relationships() -> None:
    vis = SchemaVisibility.build(["Users"], [], SchemaNotes())
    tables, rels = vis.apply(TABLES, FKS)
    assert [t.table_name for t in tables] == ["Users"]
    assert rels == []


def test_hidden_columns_are_removed_and_drop_relationships_that_use_them() -> None:
    vis = SchemaVisibility.build([], ["Users.internalnote", "Bookings.UserId"], SchemaNotes())
    tables, rels = vis.apply(TABLES, FKS)
    users = next(t for t in tables if t.table_name == "Users")
    assert "InternalNote" not in [c.name for c in users.columns]
    assert rels == []
    assert vis.hidden_for(["Users", "Rooms"]) == {"Users": frozenset({"internalnote"})}


def test_hidden_columns_entries_need_a_table() -> None:
    with pytest.raises(ValueError, match="Table.Column"):
        SchemaVisibility.build([], ["Email"], SchemaNotes())


def test_notes_add_descriptions_and_glossary(tmp_path) -> None:
    path = tmp_path / "notes.json"
    path.write_text(
        json.dumps(
            {
                "tables": {
                    "Bookings": {
                        "description": "One row per reservation.",
                        "columns": {"Total": "Gross amount in USD."},
                        "hidden_columns": ["UserId"],
                    }
                },
                "glossary": {"revenue": "Sum of Bookings.Total"},
            }
        ),
        encoding="utf-8",
    )
    notes = SchemaNotes.load(str(path))
    tables, _ = SchemaVisibility.build([], [], notes).apply(TABLES, FKS)
    bookings = next(t for t in tables if t.table_name == "Bookings")
    assert bookings.description == "One row per reservation."
    assert {c.name: c.description for c in bookings.columns}["Total"] == "Gross amount in USD."
    assert "UserId" not in [c.name for c in bookings.columns]
    assert notes.glossary_text() == "- revenue: Sum of Bookings.Total"


def test_notes_errors_are_clear(tmp_path) -> None:
    with pytest.raises(ValueError, match="not found"):
        SchemaNotes.load(str(tmp_path / "missing.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        SchemaNotes.load(str(bad))
    assert SchemaNotes.load(None) == SchemaNotes()


def test_documents_include_column_descriptions() -> None:
    notes = SchemaNotes.from_dict({"tables": {"Bookings": {"columns": {"Total": "Gross USD"}}}})
    catalog = FakeCatalog(SchemaVisibility.build([], [], notes))
    docs = catalog._snapshot.documents()
    assert '"Total" (text) -- Gross USD' in docs["Bookings"]


# ── Policy inside generation ──────────────────────────────────────────────────


def test_unquoted_table_name_is_corrected_with_a_hint() -> None:
    llm = FakeLlm(
        [
            answer("SELECT * FROM bookings LIMIT 5", tables=["Bookings"]),
            answer('SELECT * FROM "Bookings" LIMIT 5', tables=["Bookings"]),
        ]
    )
    c, _ = client(llm, ["Bookings"], FakeCatalog())
    res = post(c)
    assert res.status_code == 200
    assert res.json()["attempts"] == 2
    retry = llm.calls[1][-1]["content"]
    assert 'the table is named "Bookings"' in retry


def test_sql_may_only_use_tables_shown_to_the_model() -> None:
    llm = FakeLlm([answer('SELECT * FROM "Secrets"', tables=["Bookings"])] * 2)
    c, _ = client(llm, ["Bookings"], FakeCatalog())
    res = post(c)
    assert res.status_code == 422
    assert "not available" in res.json()["error"]


def test_tables_used_comes_from_the_parser_not_the_model() -> None:
    llm = FakeLlm(
        [
            answer(
                'SELECT b."Id" FROM "Bookings" b JOIN "Users" u ON u."Id" = b."UserId"',
                tables=["Bookings"],
            )
        ]
    )
    c, _ = client(llm, ["Bookings", "Users"], FakeCatalog())
    body = post(c).json()
    assert body["tablesUsed"] == ["Bookings", "Users"]


def test_pii_is_masked_for_restricted_callers_only() -> None:
    sql = 'SELECT "Name", "Email" FROM "Users" LIMIT 5'
    c, _ = client(FakeLlm([answer(sql, tables=["Users"])]), ["Users"], FakeCatalog())
    masked = post(c, maskPii=True).json()
    assert masked["maskedColumns"] == ["Email"]
    assert "'***' AS \"Email\"" in masked["sql"]

    c, _ = client(FakeLlm([answer(sql, tables=["Users"])]), ["Users"], FakeCatalog())
    plain = post(c).json()
    assert plain["maskedColumns"] == [] and plain["sql"] == sql


def test_pii_probing_is_sent_back_for_correction() -> None:
    llm = FakeLlm(
        [
            answer('SELECT "Id" FROM "Users" WHERE "Email" = \'a@b.c\'', tables=["Users"]),
            answer('SELECT "Id" FROM "Users" LIMIT 5', tables=["Users"]),
        ]
    )
    c, _ = client(llm, ["Users"], FakeCatalog())
    res = post(c, maskPii=True)
    assert res.status_code == 200 and res.json()["attempts"] == 2
    assert "protected" in llm.calls[1][-1]["content"]


def test_prompt_lists_protected_columns_and_glossary() -> None:
    notes = SchemaNotes.from_dict({"glossary": {"revenue": "Sum of Total"}})
    llm = FakeLlm([answer('SELECT "Id" FROM "Users" LIMIT 5', tables=["Users"])])
    c, _ = client(llm, ["Users"], FakeCatalog(SchemaVisibility.build([], [], notes)))
    post(c, maskPii=True)
    system = llm.calls[0][0]["content"]
    assert "BUSINESS DEFINITIONS" in system and "revenue: Sum of Total" in system
    assert "PROTECTED COLUMNS" in system and "email, phone" in system


def test_hidden_columns_cannot_be_referenced() -> None:
    vis = SchemaVisibility.build([], ["Users.InternalNote"], SchemaNotes())
    llm = FakeLlm([answer('SELECT "InternalNote" FROM "Users"', tables=["Users"])] * 2)
    c, _ = client(llm, ["Users"], FakeCatalog(vis))
    assert post(c).status_code == 422


def test_per_caller_table_list_reaches_the_retriever() -> None:
    llm = FakeLlm([answer('SELECT "Id" FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    c, retriever = client(llm, ["Bookings"], FakeCatalog())
    assert post(c, allowedTables=["Bookings", "Nope"]).status_code == 200
    assert retriever.last_tables == frozenset({"Bookings"})  # narrowed to tables that exist


def test_an_empty_table_list_allows_nothing() -> None:
    c, _ = client(FakeLlm([]), ["Bookings"], FakeCatalog())
    res = post(c, allowedTables=[])
    assert res.status_code == 403
    assert "No tables are available" in res.json()["error"]


def test_engine_wide_allowlist_applies_before_the_caller_list() -> None:
    vis = SchemaVisibility.build(["Bookings"], [], SchemaNotes())
    llm = FakeLlm([answer('SELECT "Id" FROM "Bookings" LIMIT 5', tables=["Bookings"])])
    c, retriever = client(llm, ["Bookings"], FakeCatalog(vis))
    post(c, allowedTables=["Bookings", "Users"])
    assert retriever.last_tables == frozenset({"Bookings"})


def test_response_has_camel_case_masked_columns() -> None:
    c, _ = client(
        FakeLlm([answer('SELECT "Id" FROM "Users"', tables=["Users"])]), ["Users"], FakeCatalog()
    )
    assert "maskedColumns" in post(c).json()


# ── Follow-ups keep the earlier tables ────────────────────────────────────────


def _follow_up(history: list[dict], question: str, visibility: SchemaVisibility | None = None) -> list[str]:
    llm = FakeLlm([answer('SELECT "Id" FROM "Users"', tables=["Users"])])
    c, retriever = client(llm, ["Users"], FakeCatalog(visibility))
    assert post(c, question=question, history=history).status_code == 200
    return retriever.last_include


SALES = {"question": "sales of December", "sql": 'SELECT sum("Total") FROM "Bookings"'}


def test_a_follow_up_keeps_the_tables_of_the_previous_sql() -> None:
    assert _follow_up([SALES], "only the paid ones") == ["Bookings"]


def test_the_last_answered_turn_counts_when_the_latest_one_is_a_question_back() -> None:
    asked = {"question": "only the paid ones", "asked": "Which status means paid?"}
    assert _follow_up([SALES, asked], "status 1") == ["Bookings"]


def test_a_standalone_question_carries_no_tables() -> None:
    assert _follow_up([SALES], "who signed up this year") == []


def test_history_cannot_bring_in_a_table_the_caller_may_not_see() -> None:
    visibility = SchemaVisibility.build(["Users"], [], SchemaNotes())
    assert _follow_up([SALES], "only the paid ones", visibility) == []


def test_history_sql_the_guard_refuses_adds_nothing() -> None:
    assert _follow_up([{"question": "x y z w", "sql": 'DELETE FROM "Bookings"'}], "and for them?") == []
