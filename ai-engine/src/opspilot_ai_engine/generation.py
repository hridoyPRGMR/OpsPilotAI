"""Prompt construction + LLM orchestration for text-to-SQL."""

import logging

from openai import APITimeoutError, AsyncOpenAI, OpenAIError
from pydantic import ValidationError

from opspilot_ai_engine.contracts import (
    MIN_CONFIDENCE,
    SQL_DRAFT_JSON_SCHEMA,
    GenerateSqlResponse,
    PromptPreview,
    SchemaMatch,
    SqlDraft,
)
from opspilot_ai_engine.errors import EngineError, Stage
from opspilot_ai_engine.retrieval import SchemaRetriever

log = logging.getLogger(__name__)

_SYSTEM_TEMPLATE = """You are an expert PostgreSQL engineer who translates questions into SQL.

RULES (strictly enforced):
1. Produce ONE read-only query that starts with SELECT or WITH. Never use INSERT, UPDATE, DELETE, MERGE, DROP, ALTER, TRUNCATE, CREATE, GRANT, REVOKE, COPY, CALL, DO or SET.
2. ALWAYS include a LIMIT clause of at most {max_rows} rows.
3. Use ONLY the tables and columns listed in the schema below. Do not invent names.
4. Write sql_query on a single line: no markdown, no code fences, no comments, no newlines.
5. Use standard PostgreSQL syntax.
6. tables_used must list every table referenced by the query.
7. confidence_score is your confidence (0.0-1.0) that the query answers the question correctly.
8. If the question is ambiguous or the schema lacks the needed data, set confidence_score below {min_conf:.2f}, set clarification_needed to true, put a short question for the user in clarification_question, and leave sql_query empty. Otherwise set clarification_question to an empty string.

Respond with a JSON object containing: sql_query, tables_used, confidence_score, clarification_needed, clarification_question.

### SCHEMA ###
{schema}"""


def build_messages(
    question: str, matches: list[SchemaMatch], max_rows: int
) -> list[dict[str, str]]:
    schema = "\n\n".join(m.schema_text for m in matches)
    system = _SYSTEM_TEMPLATE.format(max_rows=max_rows, min_conf=MIN_CONFIDENCE, schema=schema)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question.strip()},
    ]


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
    ) -> None:
        self._retriever = retriever
        self._llm = llm
        self._model = model
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._max_attempts = max_attempts
        # Only sent when configured: local servers (llama.cpp, Ollama) don't know it, while
        # always-thinking hosted models (Gemini 3+/4, OpenAI o-series) benefit from "low".
        self._extra = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
        self._max_rows = max_rows
        self._default_top_k = default_top_k

    async def _relevant_schema(self, question: str, top_k: int | None) -> list[SchemaMatch]:
        matches = await self._retriever.retrieve(question, top_k or self._default_top_k)
        if not matches:
            raise EngineError(
                Stage.SCHEMA_RETRIEVAL,
                "No relevant schema could be found. Ensure the schema index has been built "
                "(POST /v1/schema/index).",
            )
        return matches

    async def preview(self, question: str, top_k: int | None) -> PromptPreview:
        matches = await self._relevant_schema(question, top_k)
        system, user = build_messages(question, matches, self._max_rows)
        return PromptPreview(
            system_prompt=system["content"],
            user_prompt=user["content"],
            relevant_tables=[m.table_name for m in matches],
        )

    async def _complete(self, messages: list[dict[str, str]]) -> str:
        try:
            completion = await self._llm.chat.completions.create(
                model=self._model,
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
                **self._extra,  # type: ignore[arg-type]
            )
        except APITimeoutError as exc:
            raise EngineError(Stage.SQL_GENERATION, "The LLM server timed out.", 504) from exc
        except OpenAIError as exc:
            raise EngineError(Stage.SQL_GENERATION, f"LLM request failed: {exc}", 502) from exc

        choice = completion.choices[0] if completion.choices else None
        if choice is None or getattr(choice.message, "refusal", None):
            raise EngineError(Stage.SQL_GENERATION, "The model refused to answer.", 502)
        return choice.message.content or ""

    async def generate(self, question: str, top_k: int | None) -> GenerateSqlResponse:
        matches = await self._relevant_schema(question, top_k)
        known_tables = {m.table_name.lower(): m.table_name for m in matches}
        messages = build_messages(question, matches, self._max_rows)
        last_error = "no attempts made"

        for attempt in range(1, self._max_attempts + 1):
            content = await self._complete(messages)
            try:
                draft = SqlDraft.model_validate_json(content)
                unknown = [t for t in draft.tables_used if t.lower() not in known_tables]
                if unknown and not draft.clarification_needed:
                    raise ValueError(
                        f"tables_used references tables not in the schema: {', '.join(unknown)}."
                    )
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
                sql=None if draft.clarification_needed else draft.sql_query,
                tables_used=[known_tables.get(t.lower(), t) for t in draft.tables_used],
                relevant_tables=[m.table_name for m in matches],
                confidence_score=draft.confidence_score,
                clarification_needed=draft.clarification_needed,
                clarification_question=draft.clarification_question,
                attempts=attempt,
                model=self._model,
            )

        raise EngineError(
            Stage.SQL_VALIDATION,
            f"The model did not produce a valid read-only query after {self._max_attempts} "
            f"attempt(s): {last_error}",
        )
