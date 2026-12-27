"""Prompt construction + LLM orchestration for text-to-SQL."""

import json
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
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
from opspilot_ai_engine.dialects.base import Dialect
from opspilot_ai_engine.errors import EngineError, Stage
from opspilot_ai_engine.learning import Example, Knowledge, matching_terms
from opspilot_ai_engine.retrieval import SchemaRetriever
from opspilot_ai_engine.schema_catalog import SchemaCatalog
from opspilot_ai_engine.sql_safety import (
    GuardResult,
    SqlPolicy,
    UnsafeSqlError,
    protected_column_names,
)

log = logging.getLogger(__name__)

_SYSTEM_TEMPLATE = """You are an expert {dialect} engineer who translates questions into SQL.

RULES (strictly enforced):
1. Produce ONE read-only query that starts with SELECT or WITH. Never use INSERT, UPDATE, DELETE, MERGE, DROP, ALTER, TRUNCATE, CREATE, GRANT, REVOKE, COPY, CALL, DO or SET.
2. Do NOT add a LIMIT on your own: the system caps and counts the rows itself, so a LIMIT you add would hide that more rows exist. Use LIMIT only when the user asks for a specific number ("top 10", "the 5 latest"). For "which X has the most / least / highest / lowest" use {ties} so that tied items are all returned. For any grouped result (GROUP BY) add ORDER BY the measure descending (or the time column ascending for a time series), so that if the result is cut off it shows the most important rows and not an arbitrary few.
3. Use ONLY the tables and columns listed in the schema below. Do not invent names.
4. Write sql_query on a single line: no markdown, no code fences, no comments, no newlines.
5. {syntax_rule}
6. tables_used must list every table referenced by the query.
7. confidence_score is your confidence (0.0-1.0) that the query answers the question correctly.
8. If the question is ambiguous or the schema lacks the needed data, set confidence_score below {min_conf:.2f}, set clarification_needed to true, put a short question for the user in clarification_question, and leave sql_query empty. Otherwise set clarification_question to an empty string.
9. intent is "data" for questions about the information stored in the tables. It is "database" when the user asks you to analyse the database ITSELF in general (health, indexes, storage, "optimize the database"). It is "performance" when the user asks whether the query or search they JUST ran is fast, slow or optimized (it refers to the latest SQL in the conversation). For "database" leave sql_query empty, set clarification_needed to false and tables_used to an empty list: a fixed analysis is run for you; set growth_factor to N when the user asks whether the database is ready for N times more data or traffic ("10x more bookings" = 10), otherwise 1. For "performance": if the user DESCRIBES a search or lookup ("if I search users by room, is it optimized?", "is filtering bookings by city fast?"), write that search as sql_query and fill tables_used, so its plan can be read, even when earlier queries exist in the conversation. If the user only refers to the query just run ("is this search optimized?", "is that fast?"), leave sql_query empty: the latest query of the conversation is checked. Never ask for clarification just because no query was run yet.
10. Words like revenue, sales, income, spend or total mean money columns (amount, price, total, fee, cost). Never sum, average or subtract date or time columns unless the user explicitly asks for durations, and never use a rating, score or id as the measure of "how much".

11. presentation says how the answer reads best, judged ONLY from the question (you never see the data): "trend" for change over time, "comparison" for categories side by side, "share" for parts of a whole, "ranking" for top or bottom N, "table" only when the user wants a list of individual records or details, otherwise "auto". Reports, summaries and anything grouped "by" something are visual: pick trend, comparison or share, never "table".

12. When the question asks WHICH users, customers, rooms or other things did or have something, return each one once: use DISTINCT or EXISTS, never a join that repeats the same entity once per related row.

13. assumptions lists, in plain words, every choice you made that the user did not state and that changes the numbers: which column you took for a word ("cancelled" = Status 2 is a guess when the column is a bare integer), which date you filtered or grouped on, what you counted as revenue. At most 4 short items; an empty list when nothing was guessed. The user reads them: write about their data in plain words, never about turns, turn numbers or how the conversation was used. If the guess could make the answer wrong and the schema gives no hint, ask (rule 8) instead.

14. refusal_reason is a short sentence when the request asks to change, delete or create data, to reveal passwords, tokens or other secrets, or is otherwise something you must not do. Then leave sql_query empty and set clarification_needed to false. Otherwise it is an empty string. A refusal is not a question: never use clarification for it.

15. For "per month", "over time", "last N months", "this year" and similar, group and filter on the date the business event happened (check-in, order date, payment date, start date), NOT on a bookkeeping column such as CreatedAt or UpdatedAt, unless the user asks about when records were created. Say which date column you used in assumptions. Filter dates with a range on the column itself (column >= first day AND column < first day of the next period); never wrap a filtered column in a function (EXTRACT, YEAR, DATE_TRUNC, strftime, CAST), which stops its index being used.

16. columns describes EVERY column your query returns, by its output name (the alias). role: "total" = an amount that makes sense when added up (a count, revenue, nights, quantity); "rate" = a value that must NOT be added up (an average, rating, ratio, share, a price per night, a minimum or maximum); "id" = an identifier or code (keys, ids, a status or type code, a year); "label" = a name or category; "time" = a date or time. unit: "money" for amounts of money, "percent" for percentages and shares, "count" for counts, "days" for durations in days, otherwise "none". Use [] only when sql_query is empty.

Respond with a JSON object containing: sql_query, tables_used, confidence_score, clarification_needed, clarification_question, presentation, intent, assumptions, refusal_reason, growth_factor, columns, based_on_turn.

### SCHEMA ###
{schema}{extras}"""

# The model has no clock. Relative periods stay as database functions so a pinned query does not freeze on today's date.
_TODAY_BLOCK = """

### TODAY ###
Today is {weekday}, {today}.
- For periods relative to now ("today", "this month", "last 30 days") use the database's current-date functions,
  not a typed date, so the query is still right when it is run again later.
- A month or quarter named without a year ("December") means the most recent one that has already started. Write
  its dates out and state the year in assumptions."""

_GLOSSARY_BLOCK = """

### BUSINESS DEFINITIONS (use these meanings) ###
{glossary}"""

_PROTECTED_BLOCK = """

### PROTECTED COLUMNS ###
These columns hold personal data and are masked for this user: {columns}.
You may select them (they appear as ***) or count them, but never filter, join, sort or compute on them."""


_HISTORY_BLOCK = """

### CONVERSATION SO FAR (oldest first) ###
First decide whether the new message stands on its own or builds on an earlier turn.
- It STANDS ON ITS OWN when it says what it is about and is complete without the conversation, even if the subject
  is related. Then ignore the conversation: carry over no filter, period, place or grouping from it.
- It BUILDS ON a turn when it only makes sense with it: it changes, narrows or corrects an earlier query, points
  back at one, or leaves out what it is about. Then start from that turn's SQL, apply the change, and keep every
  other filter and what was being measured (a count stays a count). This is usually the most recent turn; take an
  earlier one when the user points to it. Ask for clarification only when no turn can be the one meant.
Set based_on_turn to the number of the turn you built on, or 0 when the message stands on its own.
{turns}"""

_REPLY_BLOCK = """

### THE LAST TURN WAS YOUR OWN QUESTION BACK TO THE USER ###
The new message is EITHER the answer to it OR a completely different question.
- If it answers it (it gives the missing meaning, value or period), answer the original question using that
  detail, and do not ask again for what was just given.
- If it is a different question, ignore the unanswered turn completely: answer only the new message, never
  mix the two together, and do not mention the earlier one."""


_EXAMPLES_BLOCK = """

### VERIFIED EXAMPLES ###
Users confirmed these answers were correct. When the new question is similar, follow their joins and filters.
{examples}"""


def format_examples(examples: Sequence[Example]) -> str:
    return "\n".join(
        f"Question: {' '.join(e.question.split())}\nSQL: {' '.join(e.sql.split())}"
        for e in examples
    )


def format_history(history: Sequence[HistoryTurn]) -> str:
    def line(text: str) -> str:
        return " ".join(text.split())  # one line each: text from the client cannot start a heading of its own

    lines = []
    for number, turn in enumerate(history, 1):
        lines.append(f"{number}. Question: {line(turn.question)}")
        if turn.sql:
            lines.append(f"   SQL: {line(turn.sql)}")
        if turn.assumptions:
            lines.append(f"   You assumed (not confirmed by the user): {line('; '.join(turn.assumptions))}")
        if turn.asked and not turn.sql:
            waiting = "  (not answered yet)" if number == len(history) else ""
            lines.append(f"   You asked the user back: {line(turn.asked)}{waiting}")
        elif turn.outcome == "refused":
            lines.append(f"   You refused: {line(turn.note or '')}")
        elif turn.note:
            lines.append(f"   You told the user: {line(turn.note)}")
        elif turn.outcome == "failed":
            lines.append("   This could not be answered.")
    return "\n".join(lines)


def awaiting_reply(history: Sequence[HistoryTurn]) -> bool:
    """True when the last turn is a question the engine put back to the user and the new message follows it."""
    return bool(history) and not history[-1].sql and bool(history[-1].asked)


def retrieval_query(question: str, history: Sequence[HistoryTurn]) -> str:
    """What the table search is asked. A reply to a question back ("status 2") cannot find tables by itself, so the
    question it answers joins it. Otherwise the message is searched alone: earlier words would crowd out a new
    subject, and a follow-up gets its tables from the earlier SQL instead."""
    return f"{history[-1].question.strip()} {question.strip()}" if awaiting_reply(history) else question


def build_messages(
    question: str,
    matches: list[SchemaMatch],
    max_rows: int,
    dialect: Dialect,
    *,
    glossary: str = "",
    protected: Sequence[str] = (),
    history: Sequence[HistoryTurn] = (),
    examples: Sequence[Example] = (),
    today: date | None = None,
) -> list[dict[str, str]]:
    schema = "\n\n".join(m.schema_text for m in matches)
    today = today or date.today()  # the process's local date: set TZ to move the day boundary
    extras = _TODAY_BLOCK.format(weekday=today.strftime("%A"), today=today.isoformat())
    if glossary.strip():
        extras += _GLOSSARY_BLOCK.format(glossary=glossary.strip())
    if protected:
        extras += _PROTECTED_BLOCK.format(columns=", ".join(sorted(protected)))
    if examples:
        extras += _EXAMPLES_BLOCK.format(examples=format_examples(examples))
    if history:
        extras += _HISTORY_BLOCK.format(turns=format_history(history))
        if awaiting_reply(history):
            extras += _REPLY_BLOCK
    system = _SYSTEM_TEMPLATE.format(
        max_rows=max_rows,
        min_conf=MIN_CONFIDENCE,
        schema=schema,
        extras=extras,
        dialect=dialect.display_name,
        ties=dialect.ties_syntax,
        syntax_rule=dialect.syntax_rule,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question.strip()},
    ]


def _answered_turn(number: int, history: Sequence[HistoryTurn]) -> int:
    """The model's claim of which turn it built on, kept only if that turn had a query or something said; else 0."""
    built_on = history[number - 1] if 1 <= number <= len(history) else None
    return number if built_on and (built_on.sql or built_on.note) else 0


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


def _log_usage(completion: Any, model: str, kind: str, size: str) -> None:
    """One line of numbers per model call, to see what a question costs. Never any text of the prompt or the answer.

    ``cached`` and ``total`` are what the provider reports; not every server sends them, or any usage at all."""
    usage = getattr(completion, "usage", None)
    if usage is None:
        return
    details = getattr(usage, "prompt_tokens_details", None)
    log.info(
        "Tokens: kind=%s model=%s input=%s cached=%s output=%s total=%s %s",
        kind,
        model,
        getattr(usage, "prompt_tokens", None),
        getattr(details, "cached_tokens", None),
        getattr(usage, "completion_tokens", None),
        getattr(usage, "total_tokens", None),
        size,
    )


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
        dialect: Dialect,
        reasoning_effort: str | None = None,
        default_top_k: int,
        fallback_llm: AsyncOpenAI | None = None,
        fallback_model: str | None = None,
        catalog: SchemaCatalog | None = None,
        pii_patterns: Sequence[str] = (),
        knowledge: Knowledge | None = None,
        examples_per_question: int = 2,
        examples_min_score: float = 0.75,
    ) -> None:
        self._retriever = retriever
        self._dialect = dialect
        self._knowledge = knowledge
        self._examples_per_question = examples_per_question
        self._examples_min_score = examples_min_score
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
        self._suggestions: dict[tuple, list[str]] = {}
        self._default_top_k = default_top_k

    async def _visible_tables(self, allowed: list[str] | None) -> frozenset[str] | None:
        """Tables this caller may use: what the engine shows, narrowed by the caller's list."""
        if self._catalog is None:
            return None if allowed is None else frozenset(allowed)
        shown = {t.table_name for t in (await self._catalog.snapshot()).tables}
        return frozenset(shown if allowed is None else shown & set(allowed))

    async def _previous_tables(
        self, history: Sequence[HistoryTurn], visible: frozenset[str] | None
    ) -> list[str]:
        """Tables of every earlier query sent: the model may build on any of them without naming its tables."""
        if not any(turn.sql for turn in history) or self._catalog is None or not visible:
            return []
        policy, _ = await self._policy_for(sorted(visible), False)  # only reads the names; nothing is run
        found: list[str] = []
        for turn in reversed(history):
            if not turn.sql:
                continue
            try:
                found.extend(self._dialect.enforce(turn.sql, policy).relations)
            except UnsafeSqlError:  # history comes from the client: SQL the guard refuses adds nothing
                continue
        return list(dict.fromkeys(found))

    async def _relevant_schema(
        self,
        question: str,
        top_k: int | None,
        tables: frozenset[str] | None = None,
        history: Sequence[HistoryTurn] = (),
    ) -> list[SchemaMatch]:
        """The tables for the prompt, including those of the earlier queries in ``history``."""
        if tables is not None and not tables:
            raise EngineError(
                Stage.SCHEMA_RETRIEVAL, "No tables are available to this API client.", 403
            )
        previous = await self._previous_tables(history, tables)
        extra: dict[str, Any] = {"include": previous} if previous else {}
        matches = await self._retriever.retrieve(
            retrieval_query(question, history), top_k or self._default_top_k, tables, **extra
        )
        if not matches:
            raise EngineError(
                Stage.SCHEMA_RETRIEVAL,
                "No relevant schema could be found. Ensure the schema index has been built "
                "(POST /v1/schema/index).",
            )
        return matches

    async def _policy_for(
        self, table_names: Sequence[str], mask_pii: bool
    ) -> tuple[SqlPolicy, list[str]]:
        """The SQL policy over exactly these tables, and the protected column names."""
        assert self._catalog is not None
        snapshot = await self._catalog.snapshot()
        by_name = {t.table_name: t for t in snapshot.tables}
        shown = {
            name: tuple(c.name for c in by_name[name].columns)
            for name in table_names
            if name in by_name
        }
        everything = {t.table_name: [c.name for c in t.columns] for t in snapshot.tables}
        protected = (
            protected_column_names(self._pii_patterns, everything) if mask_pii else frozenset()
        )
        policy = SqlPolicy(
            tables=shown,
            schema=self._catalog.schema,
            protected=protected,
            hidden=self._catalog.visibility.hidden_for(shown),
        )
        return policy, sorted(protected)

    async def _policy(
        self, matches: list[SchemaMatch], mask_pii: bool
    ) -> tuple[SqlPolicy | None, str, list[str]]:
        """The SQL policy for these matches, the glossary text, and the protected column names."""
        if self._catalog is None:
            return None, "", []
        policy, protected = await self._policy_for([m.table_name for m in matches], mask_pii)
        return policy, self._catalog.visibility.notes.glossary_text(), protected

    async def check(
        self, sql: str, *, allowed_tables: list[str] | None = None, mask_pii: bool = False
    ) -> GuardResult:
        """Run SQL that did not come from the model (a saved question) through the same guard."""
        if self._catalog is None:
            try:
                self._dialect.assert_read_only(sql)
            except UnsafeSqlError as exc:
                raise EngineError(Stage.SQL_VALIDATION, str(exc)) from exc
            return GuardResult(sql=sql.strip().rstrip(";"), relations=(), masked_columns=())
        visible = await self._visible_tables(allowed_tables)
        if not visible:
            raise EngineError(
                Stage.SCHEMA_RETRIEVAL, "No tables are available to this API client.", 403
            )
        policy, _ = await self._policy_for(sorted(visible), mask_pii)
        try:
            return self._dialect.enforce(sql, policy)
        except UnsafeSqlError as exc:
            raise EngineError(Stage.SQL_VALIDATION, str(exc)) from exc

    async def _learned(
        self,
        question: str,
        history: Sequence[HistoryTurn],
        visible: frozenset[str] | None,
        mask_pii: bool,
    ) -> tuple[list[Example], str]:
        """Verified examples this caller may see, and learned definitions that match the question."""
        if self._knowledge is None:
            return [], ""
        text = retrieval_query(question, history)
        examples: list[Example] = []
        if self._examples_per_question and self._catalog is not None and visible:
            candidates = await self._knowledge.similar(
                text, self._examples_per_question * 3, self._examples_min_score
            )
            if candidates:
                policy, _ = await self._policy_for(sorted(visible), mask_pii)
                for candidate in candidates:
                    try:
                        self._dialect.enforce(candidate.sql, policy)  # only what this caller may query
                    except UnsafeSqlError:
                        continue
                    examples.append(candidate)
                    if len(examples) == self._examples_per_question:
                        break
        terms = matching_terms(await self._knowledge.list_terms(), " ".join([*(t.question for t in history), question]))
        glossary = "\n".join(f"- {term}: {meaning}" for term, meaning in terms.items())
        return examples, glossary

    async def visible_tables(self, allowed_tables: list[str] | None) -> frozenset[str] | None:
        return await self._visible_tables(allowed_tables)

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
        matches = await self._relevant_schema(question, top_k, tables, history)
        _, glossary, protected = await self._policy(matches, mask_pii)
        examples, learned = await self._learned(question, history, tables, mask_pii)
        system, user = build_messages(
            question,
            matches,
            self._max_rows,
            self._dialect,
            glossary="\n".join(part for part in (glossary, learned) if part),
            protected=protected,
            history=history,
            examples=examples,
        )
        return PromptPreview(
            system_prompt=system["content"],
            user_prompt=user["content"],
            relevant_tables=[m.table_name for m in matches],
        )

    async def _call(
        self,
        endpoint: LlmEndpoint,
        messages: list[dict[str, str]],
        schema: dict | None = None,
        schema_name: str = "sql_draft",
        size: str = "",
    ) -> str:
        try:
            completion = await endpoint.client.chat.completions.create(
                model=endpoint.model,
                messages=messages,  # type: ignore[arg-type]
                temperature=self._temperature,
                max_tokens=self._max_tokens,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": schema or SQL_DRAFT_JSON_SCHEMA,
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

        _log_usage(completion, endpoint.model, schema_name, size)
        choice = completion.choices[0] if completion.choices else None
        if choice is None or getattr(choice.message, "refusal", None):
            raise EngineError(Stage.SQL_GENERATION, "The model refused to answer.", 502)
        return choice.message.content or ""

    async def _complete(
        self,
        messages: list[dict[str, str]],
        start: int = 0,
        schema: dict | None = None,
        schema_name: str = "sql_draft",
        size: str = "",
    ) -> tuple[str, str, int]:
        """Ask the first usable model, falling back to the next only if it is unavailable.

        Returns (content, model_used, endpoint_index). The caller passes the index back as
        ``start`` so the self-correction retries stay on the model that is actually answering.
        """
        for index in range(start, len(self._endpoints)):
            endpoint = self._endpoints[index]
            try:
                return await self._call(endpoint, messages, schema, schema_name, size), endpoint.model, index
            except _ModelUnavailable as unavailable:
                if index == len(self._endpoints) - 1:
                    raise unavailable.error from unavailable
                log.warning(
                    "Model %s is unavailable; falling back to %s.",
                    endpoint.model,
                    self._endpoints[index + 1].model,
                )
        raise AssertionError("unreachable: at least one endpoint is always configured")

    async def suggest_questions(self, allowed_tables: list[str] | None, count: int = 6) -> list[str]:
        """Starter questions for the chat's first screen, written by the model from the SCHEMA only (never data).

        Cached per schema version and table list, so the model is asked once, not on every page load.
        """
        tables = await self._visible_tables(allowed_tables)
        snapshot = await self._catalog.snapshot() if self._catalog is not None else None
        if snapshot is None or not tables:
            return []
        key = (snapshot.version, tables)
        if key in self._suggestions:
            return self._suggestions[key]
        links = Counter(r.from_table for r in snapshot.relationships) + Counter(r.to_table for r in snapshot.relationships)
        chosen = sorted((t for t in snapshot.tables if t.table_name in tables), key=lambda t: -links[t.table_name])[:8]
        docs = "\n\n".join(snapshot.documents()[t.table_name] for t in chosen)
        messages = [
            {
                "role": "system",
                "content": "You write example questions for a chat that answers questions about a company's database. "
                f"Write {count} different questions a manager (not an engineer) would really ask about the data described "
                "below. Mix: a total or count, a ranking (top N), a trend over time, a comparison between groups, and one "
                "that combines two tables. Use plain business words, never table or column names in quotes, at most 80 "
                'characters each, no numbering. Reply as JSON: {"questions": ["...", ...]}.\n\n### SCHEMA ###\n' + docs,
            },
            {"role": "user", "content": "Write the questions."},
        ]
        schema = {
            "type": "object",
            "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
            "required": ["questions"],
            "additionalProperties": False,
        }
        try:
            content, _, _ = await self._complete(messages, 0, schema, "starter_questions")
            raw = json.loads(content).get("questions", [])
        except (EngineError, ValueError, AttributeError):
            return []  # suggestions are a nicety: never fail the page because of them
        questions = [" ".join(q.split())[:100] for q in raw if isinstance(q, str) and 8 <= len(q.strip())][:count]
        self._suggestions[key] = questions
        return questions

    async def generate(
        self,
        question: str,
        top_k: int | None,
        *,
        allowed_tables: list[str] | None = None,
        mask_pii: bool = False,
        history: Sequence[HistoryTurn] = (),
        failed_sql: str | None = None,
        failed_error: str | None = None,
    ) -> GenerateSqlResponse:
        tables = await self._visible_tables(allowed_tables)
        matches = await self._relevant_schema(question, top_k, tables, history)
        policy, glossary, protected = await self._policy(matches, mask_pii)
        examples, learned = await self._learned(question, history, tables, mask_pii)
        known_tables = {m.table_name.lower(): m.table_name for m in matches}
        messages = build_messages(
            question,
            matches,
            self._max_rows,
            self._dialect,
            glossary="\n".join(part for part in (glossary, learned) if part),
            protected=protected,
            history=history,
            examples=examples,
        )
        if failed_sql and failed_error:
            # The database rejected an earlier attempt: show the model that SQL and the message, once.
            messages = [
                *messages,
                {"role": "assistant", "content": json.dumps({"sql_query": failed_sql})},
                {
                    "role": "user",
                    "content": f"The database rejected that query: {failed_error} Write a corrected query "
                    "using the exact table and column names (and letter case) from the schema above. "
                    "Return the full JSON object.",
                },
            ]
        # How the prompt is made up, in characters, beside the provider's token count.
        size = (
            f"prompt_chars={len(messages[0]['content'])} schema_chars={sum(len(m.schema_text) for m in matches)} "
            f"history_chars={len(format_history(history))} turns={len(history)} tables={len(matches)}"
        )
        last_error = "no attempts made"
        endpoint_index = 0
        used_model = self._model

        for attempt in range(1, self._max_attempts + 1):
            content, used_model, endpoint_index = await self._complete(
                messages, endpoint_index, size=f"attempt={attempt} {size}"
            )
            try:
                draft = SqlDraft.model_validate_json(content)
                unknown = [t for t in draft.tables_used if t.lower() not in known_tables]
                refused = bool(draft.refusal_reason)
                if unknown and not draft.clarification_needed and draft.intent == "data" and not refused:
                    raise ValueError(
                        f"tables_used references tables not in the schema: {', '.join(unknown)}."
                    )
                guarded = None
                if policy is None and draft.sql_query and not draft.clarification_needed and not refused:
                    self._dialect.assert_read_only(draft.sql_query)  # no catalog: the structural check only
                if draft.sql_query:
                    draft.sql_query = self._dialect.stable_order(draft.sql_query)  # before the guard: it checks what runs
                if (
                    policy is not None
                    and not draft.clarification_needed
                    and not refused
                    and (draft.intent == "data" or (draft.intent == "performance" and draft.sql_query))
                ):
                    guarded = self._dialect.enforce(draft.sql_query, policy)  # UnsafeSqlError -> retry feedback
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
                if draft.clarification_needed or draft.intent == "database" or not draft.sql_query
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
                presentation=draft.presentation,
                based_on_turn=_answered_turn(draft.based_on_turn, history),
                intent=draft.intent,
                assumptions=draft.assumptions,
                refusal_reason=draft.refusal_reason,
                ordered=self._dialect.is_ordered(guarded.sql if guarded else draft.sql_query) if draft.sql_query else False,
                growth_factor=draft.growth_factor,
                columns=draft.columns if draft.sql_query and draft.intent == "data" else [],
            )

        raise EngineError(
            Stage.SQL_VALIDATION,
            f"The model did not produce a valid read-only query after {self._max_attempts} "
            f"attempt(s): {last_error}",
        )
