"""Wire contracts.

* ``ApiModel`` subclasses are the HTTP contract with the .NET backend (camelCase JSON,
  matching ASP.NET Core's default serializer).
* ``SqlDraft`` is the structured output the LLM must produce (snake_case, validated).
"""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from opspilot_ai_engine.sql_safety import assert_read_only, normalize_sql

MIN_CONFIDENCE = 0.70


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
    )


# ── Schema catalog ────────────────────────────────────────────────────────────


class ColumnInfo(ApiModel):
    name: str
    data_type: str
    is_nullable: bool = True
    is_primary_key: bool = False
    is_foreign_key: bool = False
    description: str | None = None


class Relationship(ApiModel):
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    is_inferred: bool = False

    def reversed(self) -> "Relationship":
        return Relationship(
            from_table=self.to_table,
            from_column=self.to_column,
            to_table=self.from_table,
            to_column=self.from_column,
            is_inferred=self.is_inferred,
        )

    @property
    def key(self) -> str:
        return f"{self.from_table}.{self.from_column}->{self.to_table}.{self.to_column}".lower()


class TableInfo(ApiModel):
    table_name: str
    description: str | None = None
    columns: list[ColumnInfo] = Field(default_factory=list)


class SchemaMatch(ApiModel):
    table_name: str
    schema_text: str
    score: float


class IndexResult(ApiModel):
    tables_indexed: int
    elapsed_ms: int


# ── SQL generation ────────────────────────────────────────────────────────────


class HistoryTurn(ApiModel):
    """An earlier question in the same conversation and the SQL that answered it."""

    question: str = Field(min_length=1, max_length=2000)
    sql: str | None = Field(default=None, max_length=4000)


MAX_HISTORY_TURNS = 5


class GenerateSqlRequest(ApiModel):
    question: str = Field(min_length=3, max_length=2000)
    top_k: int | None = Field(default=None, ge=1, le=20)
    # Per-caller policy, set by the gateway from the authenticated client's profile.
    # None = every table the engine may show; a list narrows it (an empty list allows none).
    allowed_tables: list[str] | None = None
    # Mask protected (PII) columns in the generated SQL; refuse probing them.
    mask_pii: bool = False
    # Earlier turns, oldest first, so a follow-up such as "and their email?" can be resolved.
    history: list[HistoryTurn] | None = Field(default=None, max_length=MAX_HISTORY_TURNS)


class GenerateSqlResponse(ApiModel):
    sql: str | None
    tables_used: list[str]
    relevant_tables: list[str]
    confidence_score: float
    clarification_needed: bool
    clarification_question: str | None
    attempts: int
    model: str
    masked_columns: list[str] = Field(default_factory=list)
    # Fingerprint of the schema the answer was written against (for feedback and audits).
    schema_version: str | None = None


class PromptPreview(ApiModel):
    system_prompt: str
    user_prompt: str
    relevant_tables: list[str]


class ErrorBody(ApiModel):
    error: str
    stage: str


# ── LLM structured output ─────────────────────────────────────────────────────


class SqlDraft(BaseModel):
    """What the LLM must return. Validation failures are fed back to the model as a retry."""

    sql_query: str = ""
    tables_used: list[str] = Field(default_factory=list)
    confidence_score: float = Field(ge=0.0, le=1.0)
    clarification_needed: bool = False
    clarification_question: str | None = None

    @field_validator("sql_query", mode="before")
    @classmethod
    def clean_sql(cls, raw: str | None) -> str:
        return normalize_sql(raw or "")

    @field_validator("clarification_question", mode="before")
    @classmethod
    def empty_question_is_none(cls, raw: str | None) -> str | None:
        return (raw.strip() or None) if isinstance(raw, str) else raw

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.clarification_needed:
            if not (self.clarification_question or "").strip():
                raise ValueError(
                    "clarification_question is required when clarification_needed=True."
                )
            return self

        # Cross-field rule: low confidence MUST trigger a clarification question.
        if self.confidence_score < MIN_CONFIDENCE:
            raise ValueError(
                f"confidence_score < {MIN_CONFIDENCE:.2f} requires clarification_needed=True."
            )
        if not self.tables_used:
            raise ValueError("tables_used must list at least one table.")
        self.sql_query = assert_read_only(self.sql_query)  # raises UnsafeSqlError (ValueError)
        return self


# JSON schema sent as response_format. Hand-written (rather than generated) so it stays
# small, strict and portable across OpenAI, llama.cpp and Ollama grammar backends.
SQL_DRAFT_JSON_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "sql_query": {"type": "string"},
        "tables_used": {"type": "array", "items": {"type": "string"}},
        "confidence_score": {"type": "number"},
        "clarification_needed": {"type": "boolean"},
        # Plain string ("" = none) rather than a ["string", "null"] union: unions are not
        # supported by every structured-output backend (e.g. Gemini's OpenAI-compatible API).
        "clarification_question": {"type": "string"},
    },
    "required": [
        "sql_query",
        "tables_used",
        "confidence_score",
        "clarification_needed",
        "clarification_question",
    ],
    "additionalProperties": False,
}
