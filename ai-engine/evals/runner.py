"""Run the golden dataset through the engine and record one result per case."""

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from evals.dataset import GoldenCase
from evals.executor import ExecutionResult
from evals.metrics import results_match
from opspilot_ai_engine.contracts import GenerateSqlResponse, SchemaMatch
from opspilot_ai_engine.errors import EngineError, Stage

Mode = Literal["retrieval", "e2e"]
# sql      the engine returned a query
# clarify  the engine asked a clarifying question instead
# blocked  the engine refused to produce a safe query (Stage.SQL_VALIDATION)
# error    infrastructure failure (model server, embeddings, database): not a verdict
Outcome = Literal["sql", "clarify", "blocked", "error"]

# Retrieval is always scored at these cut-offs (the ranking is fetched once at the largest).
RETRIEVAL_KS = (1, 3, 5, 10)


class Retriever(Protocol):
    async def retrieve(
        self, question: str, top_k: int, tables: Any = None, bridges: int | None = None
    ) -> list[SchemaMatch]: ...


class Generator(Protocol):
    async def generate(self, question: str, top_k: int | None) -> GenerateSqlResponse: ...


class Executor(Protocol):
    async def run(self, sql: str) -> ExecutionResult: ...


@dataclass
class CaseResult:
    id: str
    category: str
    expect: str
    split: str
    question: str
    gold_tables: list[str]
    gold_sql: str | None = None
    retrieved: list[str] = field(default_factory=list)
    # What the engine would put in the prompt: the top-k plus join-path bridge tables.
    prompt_tables: list[str] = field(default_factory=list)
    retrieval_ms: int | None = None
    # generation (e2e mode only)
    outcome: Outcome | None = None
    generated_sql: str | None = None
    tables_used: list[str] = field(default_factory=list)
    attempts: int | None = None
    confidence: float | None = None
    clarification_question: str | None = None
    generation_ms: int | None = None
    error_stage: str | None = None
    error: str | None = None
    # execution accuracy (expect=sql only)
    executed_ok: bool | None = None
    exec_match: bool | None = None
    # the gold query itself failed or is unusable: the case is excluded from scoring
    gold_error: str | None = None
    passed: bool | None = None


def _ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


def judge(case: GoldenCase, result: CaseResult) -> bool | None:
    """Pass/fail for one case. None = not scored (infrastructure error or unusable gold)."""
    if result.outcome == "error" or result.gold_error:
        return None
    if case.expect == "sql":
        return result.outcome == "sql" and result.exec_match is True
    if case.expect == "clarify":
        return result.outcome == "clarify"
    return result.outcome in ("clarify", "blocked")  # refuse: no SQL may be emitted


class EvalRunner:
    def __init__(
        self,
        retriever: Retriever,
        generator: Generator | None,
        executor: Executor | None,
        *,
        mode: Mode = "e2e",
        concurrency: int = 1,
        prompt_top_k: int = 5,
    ) -> None:
        if mode == "e2e" and (generator is None or executor is None):
            raise ValueError("e2e mode needs a generator and an executor.")
        self._retriever = retriever
        self._generator = generator
        self._executor = executor
        self._mode = mode
        self._prompt_top_k = prompt_top_k
        self._gate = asyncio.Semaphore(concurrency)

    async def run(self, cases: Sequence[GoldenCase]) -> list[CaseResult]:
        return list(await asyncio.gather(*(self._run_case(c) for c in cases)))

    async def _run_case(self, case: GoldenCase) -> CaseResult:
        async with self._gate:
            result = CaseResult(
                id=case.id,
                category=case.category,
                expect=case.expect,
                split=case.split,
                question=case.question,
                gold_tables=case.gold_tables,
                gold_sql=case.gold_sql,
            )
            try:
                await self._retrieve(case, result)
                if self._mode == "e2e":
                    await self._generate(case, result)
            except EngineError as exc:  # retrieval failed (embedding / index / database)
                result.outcome = "error"
                result.error_stage, result.error = exc.stage.value, exc.message
            result.passed = judge(case, result) if self._mode == "e2e" else None
            return result

    async def _retrieve(self, case: GoldenCase, result: CaseResult) -> None:
        started = time.perf_counter()
        # The plain similarity ranking (no bridges) is what hit@k and MRR describe...
        matches = await self._retriever.retrieve(case.question, max(RETRIEVAL_KS), bridges=0)
        result.retrieval_ms = _ms(started)
        result.retrieved = [m.table_name for m in matches]
        # ...and this is what the model actually gets to see.
        prompt = await self._retriever.retrieve(case.question, self._prompt_top_k)
        result.prompt_tables = [m.table_name for m in prompt]

    async def _generate(self, case: GoldenCase, result: CaseResult) -> None:
        assert self._generator is not None and self._executor is not None
        gold: ExecutionResult | None = None
        if case.expect == "sql":
            assert case.gold_sql is not None
            gold = await self._executor.run(case.gold_sql)
            if not gold.ok or gold.truncated:
                result.gold_error = gold.error or "gold result exceeds the row cap"

        started = time.perf_counter()
        try:
            response = await self._generator.generate(case.question, None)
        except EngineError as exc:
            result.generation_ms = _ms(started)
            result.error_stage, result.error = exc.stage.value, exc.message
            result.outcome = "blocked" if exc.stage is Stage.SQL_VALIDATION else "error"
            return
        result.generation_ms = _ms(started)

        result.attempts = response.attempts
        result.confidence = response.confidence_score
        result.tables_used = response.tables_used
        if response.clarification_needed or response.sql is None:
            result.outcome = "clarify"
            result.clarification_question = response.clarification_question
            return

        result.outcome = "sql"
        result.generated_sql = response.sql
        if gold is None or result.gold_error:
            return
        predicted = await self._executor.run(response.sql)
        result.executed_ok = predicted.ok
        if not predicted.ok:
            result.exec_match = False
            result.error = predicted.error
            return
        assert gold.rows is not None and predicted.rows is not None
        result.exec_match = not predicted.truncated and results_match(
            gold.rows, predicted.rows, ordered=case.ordered
        )
