"""Wire contracts.

* ``ApiModel`` subclasses are the HTTP contract with the .NET backend (camelCase JSON,
  matching ASP.NET Core's default serializer).
* ``SqlDraft`` is the structured output the LLM must produce (snake_case, validated).
"""

import re
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from opspilot_ai_engine.sql_safety import normalize_sql

MIN_CONFIDENCE = 0.70
_TURN_NUMBER = re.compile(r"\bturns?\s*#?\d", re.IGNORECASE)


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
    # The few distinct values of a code-like column with their share ("0 (33%)"), from the planner statistics.
    values: list[str] = Field(default_factory=list)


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
    """An earlier question in the same conversation and the SQL that answered it.

    A turn with `asked` and no SQL is a question that was not answered: the engine asked the user something
    back ("which status means cancelled?") and the next message may be the reply or a different question.
    """

    question: str = Field(min_length=1, max_length=2000)
    sql: str | None = Field(default=None, max_length=4000)
    asked: str | None = Field(default=None, max_length=2000)
    outcome: str | None = Field(default=None, max_length=20)
    # What was said when there is more to it than SQL: why it refused, what an analysis advised. Never results.
    note: str | None = Field(default=None, max_length=1000)
    assumptions: list[Annotated[str, Field(max_length=300)]] | None = Field(default=None, max_length=4)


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
    # The database rejected the SQL written for this question (unknown column, wrong type, ...): the model
    # sees that SQL and the database's message once and writes a corrected query. Never row data.
    failed_sql: str | None = Field(default=None, max_length=4000)
    failed_error: str | None = Field(default=None, max_length=500)


class CheckSqlRequest(ApiModel):
    sql: str = Field(min_length=1, max_length=20000)
    allowed_tables: list[str] | None = None
    mask_pii: bool = False


class CheckSqlResponse(ApiModel):
    sql: str
    tables_used: list[str]
    masked_columns: list[str] = Field(default_factory=list)


class ExampleRequest(ApiModel):
    question: str = Field(min_length=3, max_length=2000)
    sql: str = Field(min_length=1, max_length=20000)
    schema_version: str | None = Field(default=None, max_length=64)


class ExampleItem(ApiModel):
    id: int
    question: str
    sql: str


class GlossaryRequest(ApiModel):
    term: str = Field(min_length=2, max_length=80)
    definition: str = Field(min_length=3, max_length=500)


COLUMN_ROLES = ("total", "rate", "id", "label", "time")
COLUMN_UNITS = ("none", "money", "percent", "count", "days")


class ColumnSpec(BaseModel):
    """What one output column of the query means. Declared by the model that wrote the query (it knows what it
    selected), so no code has to guess a meaning from the column name.

    role: total = an amount that can be added up (counts, revenue, nights); rate = a value that must not be added
    (average, rating, ratio, price per night, share); id = an identifier or code (keys, ids, status, year); label = a
    name or category; time = a date or time.
    """

    name: str
    role: str = "label"
    unit: str = "none"

    @field_validator("role", mode="before")
    @classmethod
    def known_role(cls, raw: object) -> str:
        value = str(raw or "").strip().lower()
        return value if value in COLUMN_ROLES else "label"

    @field_validator("unit", mode="before")
    @classmethod
    def known_unit(cls, raw: object) -> str:
        value = str(raw or "").strip().lower()
        return value if value in COLUMN_UNITS else "none"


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
    # How the answer reads best, judged from the question alone (never from data): see PRESENTATIONS.
    presentation: str = "auto"
    based_on_turn: int = 0  # 1-based turn of the history the answer builds on; 0 = none
    # "data" (answer with SQL) or "database" (the question is about the database itself: run the health analysis).
    intent: str = "data"
    # The SQL has an ORDER BY: when the result is cut off, what is shown are its top rows.
    ordered: bool = False
    # For a database question about growth ("ready for 10x more bookings?"): the factor asked about, else 1.
    growth_factor: float = 1.0
    # What the model had to decide on its own (which column "cancelled" means, which date, ...): shown with the answer.
    assumptions: list[str] = Field(default_factory=list)
    # Set when the request is refused (it asks to change data, to reveal secrets, ...): a refusal is not a question.
    refusal_reason: str | None = None
    # What each output column of `sql` means (role and unit), declared by the model; empty when it did not say.
    columns: list[ColumnSpec] = Field(default_factory=list)


class HealthRequest(ApiModel):
    allowed_tables: list[str] | None = None
    # "Ready for N times more data?": project sizes and rows by this factor (1 = today's state only).
    growth_factor: float = Field(default=1.0, ge=1.0, le=1000.0)


class SuggestRequest(ApiModel):
    allowed_tables: list[str] | None = None


class SuggestResponse(ApiModel):
    questions: list[str]


class SetupStatusResponse(ApiModel):
    """What is true right now, for the setup assistant. Nothing here is a secret or a row of data."""

    database_ok: bool
    # A short, safe description of why the database could not be used (no host, user or password), else None.
    database_error: str | None = None
    schema_name: str
    tables_visible: int
    tables_indexed: int
    llm_model: str
    fallback_model: str | None = None
    embedding_model: str
    embedding_dimensions: int
    learned_examples: int = 0
    learned_terms: int = 0
    # Which database engine this is, and whether it takes uploaded CSV / Excel files (a file the service manages).
    dialect: str = "postgresql"
    accepts_files: bool = False


class ImportedTableItem(ApiModel):
    name: str
    rows: int
    columns: list[str]
    source: str
    note: str | None = None


class ImportResponse(ApiModel):
    tables: list[ImportedTableItem]
    # The tables are usable at once; "indexed" says whether the schema index was rebuilt too (it needs the embedding
    # model, which can be briefly unavailable). If not, the next question rebuilds it.
    indexed: bool
    index_note: str | None = None


class QueryPlanRequest(ApiModel):
    sql: str = Field(min_length=1, max_length=20_000)
    allowed_tables: list[str] | None = None
    mask_pii: bool = False


class HealthFindingItem(ApiModel):
    severity: str
    table: str | None = None
    title: str
    detail: str
    suggestion: str | None = None


class HealthReportResponse(ApiModel):
    summary: str
    findings: list[HealthFindingItem]
    tables: list[dict[str, Any]]


class PromptPreview(ApiModel):
    system_prompt: str
    user_prompt: str
    relevant_tables: list[str]


class ErrorBody(ApiModel):
    error: str
    stage: str


# ── LLM structured output ─────────────────────────────────────────────────────


# What the reader wants to see, as the model judges it from the question: a trend over time, categories
# side by side, parts of a whole, a top-N ranking, or a plain list. "auto" lets the data's shape decide.
PRESENTATIONS = ("auto", "trend", "comparison", "share", "ranking", "table")


class SqlDraft(BaseModel):
    """What the LLM must return. Validation failures are fed back to the model as a retry."""

    sql_query: str = ""
    tables_used: list[str] = Field(default_factory=list)
    confidence_score: float = Field(ge=0.0, le=1.0)
    clarification_needed: bool = False
    clarification_question: str | None = None
    presentation: str = "auto"
    intent: str = "data"
    assumptions: list[str] = Field(default_factory=list)
    refusal_reason: str | None = None
    growth_factor: float = 1.0
    based_on_turn: int = 0
    columns: list[ColumnSpec] = Field(default_factory=list)

    @field_validator("columns", mode="before")
    @classmethod
    def tidy_columns(cls, raw: object) -> list[object]:
        # A hint, never a reason to reject an otherwise good answer: drop what is not a usable entry.
        items = raw if isinstance(raw, list) else []
        return [c for c in items if isinstance(c, dict) and str(c.get("name") or "").strip()][:40]

    @field_validator("based_on_turn", mode="before")
    @classmethod
    def sane_turn(cls, raw: object) -> int:
        # Only a label on the answer: a model that leaves it out or garbles it must not cost the answer.
        return raw if isinstance(raw, int) else 0

    @field_validator("growth_factor", mode="before")
    @classmethod
    def sane_growth(cls, raw: object) -> float:
        try:
            return min(max(float(raw), 1.0), 1000.0)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 1.0

    @field_validator("assumptions", mode="before")
    @classmethod
    def tidy_assumptions(cls, raw: object) -> list[str]:
        items = raw if isinstance(raw, list) else []
        # "Building on turn 1 ..." is about the conversation's numbering, which the user never sees; the answer
        # already names the question it follows.
        kept = (s.strip()[:240] for s in items if isinstance(s, str) and s.strip() and not _TURN_NUMBER.search(s))
        return list(kept)[:4]

    @field_validator("refusal_reason", mode="before")
    @classmethod
    def empty_refusal_is_none(cls, raw: str | None) -> str | None:
        return (raw.strip() or None) if isinstance(raw, str) else raw

    @field_validator("intent", mode="before")
    @classmethod
    def known_intent(cls, raw: str | None) -> str:
        value = str(raw or "").strip().lower()
        return value if value in ("database", "performance") else "data"

    @field_validator("presentation", mode="before")
    @classmethod
    def known_presentation(cls, raw: str | None) -> str:
        # A hint, never a reason to reject an otherwise good answer.
        value = str(raw or "auto").strip().lower()
        return value if value in PRESENTATIONS else "auto"

    @field_validator("sql_query", mode="before")
    @classmethod
    def clean_sql(cls, raw: str | None) -> str:
        return normalize_sql(raw or "").rstrip(";").strip()

    @field_validator("clarification_question", mode="before")
    @classmethod
    def empty_question_is_none(cls, raw: str | None) -> str | None:
        return (raw.strip() or None) if isinstance(raw, str) else raw

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.refusal_reason:
            self.sql_query = ""
            self.clarification_needed = False
            self.intent = "data"
            return self
        if self.intent == "database":
            # About the database itself: no SQL to check, the engine runs its own analysis.
            self.sql_query = ""
            return self
        if self.intent == "performance":
            # About the speed of a search. The SQL is only used to read its plan, and only when the user described
            # a search that has not been run yet (otherwise the gateway uses the latest query of the conversation).
            # Whether it is safe to read is the guard's decision (it needs the database's own parser); see the generator.
            return self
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
        "presentation": {"type": "string", "enum": list(PRESENTATIONS)},
        "intent": {"type": "string", "enum": ["data", "database", "performance"]},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "refusal_reason": {"type": "string"},
        "growth_factor": {"type": "number"},
        "based_on_turn": {"type": "integer"},
        "columns": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "role": {"type": "string", "enum": list(COLUMN_ROLES)},
                    "unit": {"type": "string", "enum": list(COLUMN_UNITS)},
                },
                "required": ["name", "role", "unit"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "sql_query",
        "tables_used",
        "confidence_score",
        "clarification_needed",
        "clarification_question",
        "presentation",
        "intent",
        "assumptions",
        "refusal_reason",
        "growth_factor",
        "columns",
        "based_on_turn",
    ],
    "additionalProperties": False,
}
