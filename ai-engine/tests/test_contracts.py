import pytest
from pydantic import ValidationError

from opspilot_ai_engine.contracts import GenerateSqlRequest, SqlDraft, TableInfo


def test_strips_markdown_fences_and_newlines() -> None:
    draft = SqlDraft(
        sql_query="```sql\nSELECT id, total\nFROM invoices\r\nLIMIT 10;\n```",
        tables_used=["invoices"],
        confidence_score=0.95,
    )
    assert draft.sql_query == "SELECT id, total FROM invoices LIMIT 10"


def test_blocks_destructive_sql() -> None:
    with pytest.raises(ValidationError, match="Unsafe SQL blocked"):
        SqlDraft(sql_query="DROP TABLE invoices;", tables_used=["invoices"], confidence_score=0.9)


def test_blocks_non_select() -> None:
    with pytest.raises(ValidationError, match="must start with SELECT or WITH"):
        SqlDraft(sql_query="EXPLAIN SELECT 1", tables_used=["invoices"], confidence_score=0.9)


def test_requires_clarification_on_low_confidence() -> None:
    with pytest.raises(ValidationError, match="clarification_needed=True"):
        SqlDraft(
            sql_query="SELECT * FROM invoices",
            tables_used=["invoices"],
            confidence_score=0.45,
            clarification_needed=False,
        )


def test_clarification_requires_question() -> None:
    with pytest.raises(ValidationError, match="clarification_question is required"):
        SqlDraft(confidence_score=0.3, clarification_needed=True)


def test_clarification_allows_empty_sql() -> None:
    draft = SqlDraft(
        confidence_score=0.3,
        clarification_needed=True,
        clarification_question="Which year do you mean?",
    )
    assert draft.sql_query == ""


def test_requires_tables_used_when_answering() -> None:
    with pytest.raises(ValidationError, match="tables_used"):
        SqlDraft(sql_query="SELECT 1", confidence_score=0.9)


def test_api_models_use_camel_case() -> None:
    req = GenerateSqlRequest.model_validate({"question": "how many films?", "topK": 3})
    assert req.top_k == 3
    dumped = TableInfo(table_name="film").model_dump(by_alias=True)
    assert "tableName" in dumped


def test_blank_clarification_question_is_rejected_when_needed() -> None:
    with pytest.raises(ValidationError, match="clarification_question is required"):
        SqlDraft(confidence_score=0.3, clarification_needed=True, clarification_question="  ")
