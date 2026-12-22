"""Prompt construction + LLM orchestration for text-to-SQL."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    OpenAIError,
    RateLimitError,
)
from pydantic import ValidationError

from opspilot_ai_engine.contracts import (
    MIN_CONFIDENCE,
    SQL_DRAFT_JSON_SCHEMA,
    GenerateSqlResponse,
    HistoryTurn,
    PromptPreview,
    SchemaMatch,
    SqlDraft,
)
from opspilot_ai_engine.errors import EngineError, Stage
from opspilot_ai_engine.retrieval import SchemaRetriever
from opspilot_ai_engine.schema_catalog import SchemaCatalog
from opspilot_ai_engine.sql_safety import SqlPolicy, enforce, protected_column_names

log = logging.getLogger(__name__)

_SYSTEM_TEMPLATE = """You are an expert PostgreSQL engineer who translates questions into SQL.

RULES (strictly enforced):
1. Produce ONE read-only query that starts with SELECT or WITH. Never use INSERT, UPDATE, DELETE, MERGE, DROP, ALTER, TRUNCATE, CREATE, GRANT, REVOKE, COPY, CALL, DO or SET.
2. ALWAYS include a LIMIT clause of at most {max_rows} rows.
3. Use ONLY the tables and columns listed in the schema below. Do not invent names.
4. Write sql_query on a single line: no markdown, no code fences, no comments, no newlines.
5. Use standard PostgreSQL syntax. Copy table and column names EXACTLY as written in the schema, including the double quotes: a name shown as "Bookings" must be written "Bookings" (unquoted, Postgres lowercases it and the query fails).
6. tables_used must list every table referenced by the query.
7. confidence_score is your confidence (0.0-1.0) that the query answers the question correctly.
8. If the question is ambiguous or the schema lacks the needed data, set confidence_score below {min_conf:.2f}, set clarification_needed to true, put a short question for the user in clarification_question, and leave sql_query empty. Otherwise set clarification_question to an empty string.

Respond with a JSON object containing: sql_query, tables_used, confidence_score, clarification_needed, clarification_question.

### SCHEMA ###
{schema}{extras}"""

_GLOSSARY_BLOCK = """

### BUSINESS DEFINITIONS (use these meanings) ###
{glossary}"""

_PROTECTED_BLOCK = """

### PROTECTED COLUMNS ###
These columns hold personal data and are masked for this user: {columns}.
You may select them (they appear as ***) or count them, but never filter, join, sort or compute on them."""


_HISTORY_BLOCK = """

### CONVERSATION SO FAR (oldest first) ###
The new question may refer to these ("their", "that", "and for last month?"). Resolve such
references from here, keep the same filters unless the user changes them, and still follow every rule.
If the reference is unclear, ask for clarification instead of guessing.
{turns}"""


def format_history(history: Sequence[HistoryTurn]) -> str:
    lines = []
    for number, turn in enumerate(history, 1):
        lines.append(f"{number}. Question: {' '.join(turn.question.split())}")
        if turn.sql:
            lines.append(f"   SQL: {' '.join(turn.sql.split())}")
    return "\n".join(lines)


def retrieval_query(question: str, history: Sequence[HistoryTurn]) -> str:
    """A follow-up is often too short to find its tables, so the last question joins the search."""
    return f"{history[-1].question.strip()} {question.strip()}" if history else question


def build_messages(
    question: str,
    matches: list[SchemaMatch],
    max_rows: int,
    *,
    glossary: str = "",
    protected: Sequence[str] = (),
    history: Sequence[HistoryTurn] = (),
) -> list[dict[str, str]]:
    schema = "\n\n".join(m.schema_text for m in matches)
    extras = ""
    if glossary.strip():
        extras += _GLOSSARY_BLOCK.format(glossary=glossary.strip())
    if protected:
        extras += _PROTECTED_BLOCK.format(columns=", ".join(sorted(protected)))
    if history:
        extras += _HISTORY_BLOCK.format(turns=format_history(history))
    system = _SYSTEM_TEMPLATE.format(
        max_rows=max_rows, min_conf=MIN_CONFIDENCE, schema=schema, extras=extras
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question.strip()},
    ]


MODEL_BUSY_MESSAGE = "The AI model is busy or unreachable right now. Please try again in a moment."


@dataclass(frozen=True)
class LlmEndpoint:
    """One chat model the generator can call: a client, a model name and provider-specific params."""

    client: AsyncOpenAI
    model: str
    extra: dict[str, Any] = field(default_factory=dict)


class _ModelUnavailable(Exception):
    """The model could not serve the request at all (overloaded, rate limited, unreachable,
    timed out). Unlike a bad answer, this is a reason to try the fallback model."""

    def __init__(self, error: EngineError) -> None:
        super().__init__(error.message)
        self.error = error


def _validation_message(err: ValidationError) -> str:
    first = err.errors()[0]
    return str(first.get("msg", "invalid response")).removeprefix("Value error, ")


class SqlGenerator:
    def __init__(
        self,
        retriever: SchemaRetriever,
        llm: AsyncOpenAI,
        *,
        model: str,
        temperature: float,
        max_tokens: int,
        max_attempts: int,
        max_rows: int,
        reasoning_effort: str | None = None,
        default_top_k: int,
        fallback_llm: AsyncOpenAI | None = None,
        fallback_model: str | None = None,
        catalog: SchemaCatalog | None = None,
        pii_patterns: Sequence[str] = (),
    ) -> None:
        self._retriever = retriever
        # With a catalog, every answer is checked against the tables the caller may see and
        # protected columns are masked. Without one only the structural read-only check runs.
        self._catalog = catalog
        self._pii_patterns = tuple(pii_patterns)
        self._model = model
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._max_attempts = max_attempts
        # reasoning_effort is only sent when configured: local servers (llama.cpp, Ollama) don't
        # know it, while always-thinking hosted models (Gemini 3+/4, OpenAI o-series) benefit
        # from "low". It is provider-specific, so it is never sent to the fallback.
        self._endpoints = [
            LlmEndpoint(
                llm, model, {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
            )
        ]
        if fallback_llm is not None and fallback_model:
            self._endpoints.append(LlmEndpoint(fallback_llm, fallback_model))
        self._max_rows = max_rows
        self._default_top_k = default_top_k

    async def _visible_tables(self, allowed: list[str] | None) -> frozenset[str] | None:
        """Tables this caller may use: what the engine shows, narrowed by the caller's list."""
        if self._catalog is None:
            return None if allowed is None else frozenset(allowed)
        shown = {t.table_name for t in (await self._catalog.snapshot()).tables}
        return frozenset(shown if allowed is None else shown & set(allowed))

    async def _relevant_schema(
        self, question: str, top_k: int | None, tables: frozenset[str] | None = None
    ) -> list[SchemaMatch]:
        if tables is not None and not tables:
            raise EngineError(
                Stage.SCHEMA_RETRIEVAL, "No tables are available to this API client.", 403
            )
        if tables is None:
            matches = await self._retriever.retrieve(question, top_k or self._default_top_k)
        else:
            matches = await self._retriever.retrieve(question, top_k or self._default_top_k, tables)
        if not matches:
            raise EngineError(
                Stage.SCHEMA_RETRIEVAL,
                "No relevant schema could be found. Ensure the schema index has been built "
                "(POST /v1/schema/index).",
            )
        return matches

    async def _policy(
        self, matches: list[SchemaMatch], mask_pii: bool
    ) -> tuple[SqlPolicy | None, str, list[str]]:
        """The SQL policy for these matches, the glossary text, and the protected column names."""
        if self._catalog is None:
            return None, "", []
        snapshot = await self._catalog.snapshot()
        by_name = {t.table_name: t for t in snapshot.tables}
        shown = {
            m.table_name: tuple(c.name for c in by_name[m.table_name].columns)
            for m in matches
            if m.table_name in by_name
        }
        everything = {t.table_name: [c.name for c in t.columns] for t in snapshot.tables}
        protected = (
            protected_column_names(self._pii_patterns, everything) if mask_pii else frozenset()
        )
        visibility = self._catalog.visibility
        policy = SqlPolicy(
            tables=shown,
            schema=self._catalog.schema,
            protected=protected,
            hidden=visibility.hidden_for(shown),
        )
        return policy, visibility.notes.glossary_text(), sorted(protected)

    async def preview(
        self,
        question: str,
        top_k: int | None,
        *,
        allowed_tables: list[str] | None = None,
        mask_pii: bool = False,
        history: Sequence[HistoryTurn] = (),
    ) -> PromptPreview:
        tables = await self._visible_tables(allowed_tables)
        matches = await self._relevant_schema(retrieval_query(question, history), top_k, tables)
        _, glossary, protected = await self._policy(matches, mask_pii)
        system, user = build_messages(
            question,
            matches,
            self._max_rows,
            glossary=glossary,
            protected=protected,
            history=history,
        )
        return PromptPreview(
            system_prompt=system["content"],
            user_prompt=user["content"],
            relevant_tables=[m.table_name for m in matches],
        )

    async def _call(self, endpoint: LlmEndpoint, messages: list[dict[str, str]]) -> str:
        try:
            completion = await endpoint.client.chat.completions.create(
                model=endpoint.model,
                messages=messages,  # type: ignore[arg-type]
                temperature=self._temperature,
                max_tokens=self._max_tokens,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "sql_draft",
                        "strict": True,
                        "schema": SQL_DRAFT_JSON_SCHEMA,
                    },
                },
                **endpoint.extra,  # type: ignore[arg-type]
            )
        except APITimeoutError as exc:
            timed_out = EngineError(Stage.SQL_GENERATION, "The LLM server timed out.", 504)
            raise _ModelUnavailable(timed_out) from exc
        except (RateLimitError, InternalServerError, APIConnectionError) as exc:
            # 429 / 5xx / connection refused: the provider is overloaded or down, not the
            # request's fault. The full provider message stays in the log, not in the response.
            log.warning("Model %s unavailable: %s", endpoint.model, exc)
            raise _ModelUnavailable(
                EngineError(Stage.SQL_GENERATION, MODEL_BUSY_MESSAGE, 503)
            ) from exc
        except OpenAIError as exc:
            raise EngineError(Stage.SQL_GENERATION, f"LLM request failed: {exc}", 502) from exc

        choice = completion.choices[0] if completion.choices else None
        if choice is None or getattr(choice.message, "refusal", None):
            raise EngineError(Stage.SQL_GENERATION, "The model refused to answer.", 502)
        return choice.message.content or ""

    async def _complete(
        self, messages: list[dict[str, str]], start: int = 0
    ) -> tuple[str, str, int]:
        """Ask the first usable model, falling back to the next only if it is unavailable.

        Returns (content, model_used, endpoint_index). The caller passes the index back as
        ``start`` so the self-correction retries stay on the model that is actually answering.
        """
        for index in range(start, len(self._endpoints)):
            endpoint = self._endpoints[index]
            try:
                return await self._call(endpoint, messages), endpoint.model, index
            except _ModelUnavailable as unavailable:
                if index == len(self._endpoints) - 1:
                    raise unavailable.error from unavailable
                log.warning(
                    "Model %s is unavailable; falling back to %s.",
                    endpoint.model,
                    self._endpoints[index + 1].model,
                )
        raise AssertionError("unreachable: at least one endpoint is always configured")

    async def generate(
        self,
        question: str,
        top_k: int | None,
        *,
        allowed_tables: list[str] | None = None,
        mask_pii: bool = False,
        history: Sequence[HistoryTurn] = (),
    ) -> GenerateSqlResponse:
        tables = await self._visible_tables(allowed_tables)
        matches = await self._relevant_schema(retrieval_query(question, history), top_k, tables)
        policy, glossary, protected = await self._policy(matches, mask_pii)
        known_tables = {m.table_name.lower(): m.table_name for m in matches}
        messages = build_messages(
            question,
            matches,
            self._max_rows,
            glossary=glossary,
            protected=protected,
            history=history,
        )
        last_error = "no attempts made"
        endpoint_index = 0
        used_model = self._model

        for attempt in range(1, self._max_attempts + 1):
            content, used_model, endpoint_index = await self._complete(messages, endpoint_index)
            try:
                draft = SqlDraft.model_validate_json(content)
                unknown = [t for t in draft.tables_used if t.lower() not in known_tables]
                if unknown and not draft.clarification_needed:
                    raise ValueError(
                        f"tables_used references tables not in the schema: {', '.join(unknown)}."
                    )
                guarded = None
                if policy is not None and not draft.clarification_needed:
                    guarded = enforce(draft.sql_query, policy)  # UnsafeSqlError -> retry feedback
            except (ValidationError, ValueError) as err:
                last_error = (
                    _validation_message(err) if isinstance(err, ValidationError) else str(err)
                )
                log.warning("Attempt %d/%d rejected: %s", attempt, self._max_attempts, last_error)
                # Self-correction: show the model its answer and why it was rejected.
                messages = [
                    *messages,
                    {"role": "assistant", "content": content},
                    {
                        "role": "user",
                        "content": f"Your previous answer was rejected: {last_error} "
                        "Return a corrected JSON object that follows every rule.",
                    },
                ]
                continue

            log.info(
                "SQL generated on attempt %d (confidence=%.2f, clarification=%s)",
                attempt,
                draft.confidence_score,
                draft.clarification_needed,
            )
            return GenerateSqlResponse(
                sql=None
                if draft.clarification_needed
                else (guarded.sql if guarded else draft.sql_query),
                # With a policy the parser's list of tables is the truth; otherwise the model's.
                tables_used=list(guarded.relations)
                if guarded
                else [known_tables.get(t.lower(), t) for t in draft.tables_used],
                masked_columns=list(guarded.masked_columns) if guarded else [],
                relevant_tables=[m.table_name for m in matches],
                confidence_score=draft.confidence_score,
                clarification_needed=draft.clarification_needed,
                clarification_question=draft.clarification_question,
                attempts=attempt,
                model=used_model,
                schema_version=(await self._catalog.snapshot()).version if self._catalog else None,
            )

        raise EngineError(
            Stage.SQL_VALIDATION,
            f"The model did not produce a valid read-only query after {self._max_attempts} "
            f"attempt(s): {last_error}",
        )
