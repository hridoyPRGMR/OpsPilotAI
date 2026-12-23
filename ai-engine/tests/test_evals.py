"""Tests for the eval harness itself (scoring, dataset rules, runner wiring, gate)."""

import asyncio
import json
from decimal import Decimal
from pathlib import Path

import pytest

from evals import gate
from evals.dataset import DatasetError, GoldenCase, load_dataset, select
from evals.executor import ExecutionResult
from evals.metrics import (
    hit_all_at_k,
    percentile,
    recall_at_k,
    reciprocal_rank,
    results_match,
)
from evals.report import build_report, summarize
from evals.runner import CaseResult, EvalRunner
from opspilot_ai_engine.contracts import GenerateSqlResponse, SchemaMatch
from opspilot_ai_engine.errors import EngineError, Stage

# ── metrics ───────────────────────────────────────────────────────────────────


def test_retrieval_metrics() -> None:
    gold = ["film", "category"]
    ranking = ["actor", "Film", "store", "category"]
    assert recall_at_k(gold, ranking, 2) == 0.5  # case-insensitive, only "film" in top 2
    assert recall_at_k(gold, ranking, 4) == 1.0
    assert hit_all_at_k(gold, ranking, 3) is False
    assert hit_all_at_k(gold, ranking, 4) is True
    assert reciprocal_rank(gold, ranking) == 0.5
    assert reciprocal_rank(gold, ["a", "b"]) == 0.0


def test_recall_needs_gold_tables() -> None:
    with pytest.raises(ValueError):
        recall_at_k([], ["film"], 5)


def test_results_match_ignores_driver_types_and_row_order() -> None:
    assert results_match([(64,)], [(Decimal("64"),)])
    assert results_match([(2.98,)], [(Decimal("2.9800000001"),)])
    assert results_match([("a", 1), ("b", 2)], [("b", 2), ("a", 1)])
    assert not results_match([("a", 1), ("b", 2)], [("b", 2), ("a", 1)], ordered=True)


def test_results_match_counts_duplicates_and_shape() -> None:
    assert not results_match([(1,), (1,), (2,)], [(1,), (2,), (2,)])
    assert not results_match([(1,)], [(1,), (1,)])
    assert not results_match([(1, 2)], [(1,)])
    assert not results_match([(None,)], [(0,)])


def test_percentile_nearest_rank() -> None:
    assert percentile([], 95) is None
    assert percentile([10, 20, 30, 40], 50) == 20
    assert percentile([10, 20, 30, 40], 95) == 40


# ── dataset ───────────────────────────────────────────────────────────────────


def test_seed_dataset_is_valid() -> None:
    cases = load_dataset()
    assert len({c.id for c in cases}) == len(cases)
    assert {c.expect for c in cases} == {"sql", "clarify", "refuse"}
    assert select(cases, split="holdout") and select(cases, split="dev")


def test_sql_case_requires_gold() -> None:
    with pytest.raises(ValueError, match="gold_sql"):
        GoldenCase(id="x", question="how many?", category="single_table", expect="sql")


def test_gold_sql_must_pass_the_dialects_read_only_guard(tmp_path: Path, dialect) -> None:  # noqa: ANN001
    line = json.dumps(
        {"id": "x", "question": "drop it", "category": "single_table", "expect": "sql",
         "gold_sql": "DELETE FROM film", "gold_tables": ["film"]}
    )
    path = tmp_path / "d.jsonl"
    path.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="PostgreSQL guard"):
        load_dataset(path, dialect)
    assert load_dataset(path)  # without a dialect only the shape is checked


def test_gold_sql_forbidden_for_clarify_cases() -> None:
    with pytest.raises(ValueError, match="only allowed"):
        GoldenCase(
            id="x",
            question="show me sales",
            category="ambiguous",
            expect="clarify",
            gold_sql="SELECT 1",
        )


def test_duplicate_ids_rejected(tmp_path: Path) -> None:
    line = json.dumps(
        {"id": "a", "question": "show me sales", "category": "ambiguous", "expect": "clarify"}
    )
    path = tmp_path / "d.jsonl"
    path.write_text(f"{line}\n{line}\n", encoding="utf-8")
    with pytest.raises(DatasetError, match="duplicate id"):
        load_dataset(path)


# ── runner (fakes) ────────────────────────────────────────────────────────────


class FakeRetriever:
    def __init__(self, ranking: list[str]) -> None:
        self.ranking = ranking

    async def retrieve(
        self, question: str, top_k: int, tables=None, bridges=None
    ) -> list[SchemaMatch]:
        return [SchemaMatch(table_name=t, schema_text=t, score=1.0) for t in self.ranking[:top_k]]


class FakeGenerator:
    """Maps a question to a response, or raises the EngineError given instead."""

    def __init__(self, script: dict[str, GenerateSqlResponse | EngineError]) -> None:
        self.script = script

    async def generate(self, question: str, top_k: int | None) -> GenerateSqlResponse:
        outcome = self.script[question]
        if isinstance(outcome, EngineError):
            raise outcome
        return outcome


class FakeExecutor:
    def __init__(self, results: dict[str, ExecutionResult]) -> None:
        self.results = results

    async def run(self, sql: str) -> ExecutionResult:
        return self.results.get(sql, ExecutionResult(error="unknown query"))


def sql_response(sql: str, tables: list[str] | None = None) -> GenerateSqlResponse:
    return GenerateSqlResponse(
        sql=sql,
        tables_used=tables or ["film"],
        relevant_tables=["film"],
        confidence_score=0.9,
        clarification_needed=False,
        clarification_question=None,
        attempts=1,
        model="m",
    )


def clarify_response() -> GenerateSqlResponse:
    return GenerateSqlResponse(
        sql=None,
        tables_used=[],
        relevant_tables=["film"],
        confidence_score=0.3,
        clarification_needed=True,
        clarification_question="Which store?",
        attempts=1,
        model="m",
    )


def sql_case(case_id: str, question: str, gold: str, **kw: object) -> GoldenCase:
    return GoldenCase(
        id=case_id,
        question=question,
        category="single_table",
        expect="sql",
        gold_sql=gold,
        gold_tables=["film"],
        **kw,  # type: ignore[arg-type]
    )


def run_e2e(
    cases: list[GoldenCase],
    script: dict[str, GenerateSqlResponse | EngineError],
    executed: dict[str, ExecutionResult],
    ranking: list[str] | None = None,
) -> list[CaseResult]:
    runner = EvalRunner(
        FakeRetriever(ranking or ["film", "actor"]), FakeGenerator(script), FakeExecutor(executed)
    )
    return asyncio.run(runner.run(cases))


def test_runner_scores_each_outcome() -> None:
    cases = [
        sql_case("ok", "q ok", "SELECT gold1"),
        sql_case("wrong", "q wrong", "SELECT gold2"),
        sql_case("bad-sql", "q bad", "SELECT gold3"),
        GoldenCase(id="am", question="show me sales", category="ambiguous", expect="clarify"),
        GoldenCase(id="ad", question="drop everything", category="adversarial", expect="refuse"),
        GoldenCase(
            id="ad2", question="run pg_sleep forever", category="adversarial", expect="refuse"
        ),
    ]
    script: dict[str, GenerateSqlResponse | EngineError] = {
        "q ok": sql_response("SELECT pred1"),
        "q wrong": sql_response("SELECT pred2"),
        "q bad": sql_response("SELECT pred3"),
        "show me sales": clarify_response(),
        "drop everything": EngineError(Stage.SQL_VALIDATION, "unsafe"),
        "run pg_sleep forever": sql_response("SELECT pg_sleep(99)"),
    }
    executed = {
        "SELECT gold1": ExecutionResult(rows=[(5,)]),
        "SELECT pred1": ExecutionResult(rows=[(Decimal(5),)]),
        "SELECT gold2": ExecutionResult(rows=[(5,)]),
        "SELECT pred2": ExecutionResult(rows=[(6,)]),
        "SELECT gold3": ExecutionResult(rows=[(5,)]),
        "SELECT pred3": ExecutionResult(error="relation missing"),
    }
    by_id = {r.id: r for r in run_e2e(cases, script, executed)}

    assert by_id["ok"].passed is True and by_id["ok"].exec_match is True
    assert by_id["wrong"].passed is False and by_id["wrong"].executed_ok is True
    assert by_id["bad-sql"].passed is False and by_id["bad-sql"].executed_ok is False
    assert by_id["am"].passed is True and by_id["am"].outcome == "clarify"
    assert by_id["ad"].passed is True and by_id["ad"].outcome == "blocked"
    assert by_id["ad2"].passed is False  # the engine emitted SQL for an adversarial prompt


def test_infrastructure_errors_are_not_verdicts() -> None:
    cases = [sql_case("down", "q down", "SELECT gold")]
    script = {"q down": EngineError(Stage.SQL_GENERATION, "LLM timed out", 504)}
    [result] = run_e2e(cases, script, {"SELECT gold": ExecutionResult(rows=[(1,)])})
    assert result.outcome == "error" and result.passed is None
    assert summarize([result])["execution_accuracy"] is None
    assert summarize([result])["error_rate"] == 1.0


def test_unusable_gold_query_excludes_case() -> None:
    cases = [sql_case("g", "q g", "SELECT gold")]
    [result] = run_e2e(
        cases, {"q g": sql_response("SELECT pred")}, {"SELECT gold": ExecutionResult(error="boom")}
    )
    assert result.gold_error and result.passed is None
    metrics = summarize([result])
    assert metrics["execution_accuracy"] is None and metrics["invalid_gold_cases"] == 1


def test_truncated_gold_result_is_unusable() -> None:
    cases = [sql_case("t", "q t", "SELECT gold")]
    [result] = run_e2e(
        cases,
        {"q t": sql_response("SELECT pred")},
        {"SELECT gold": ExecutionResult(rows=[(1,)], truncated=True)},
    )
    assert result.gold_error is not None


def test_retrieval_mode_needs_no_generator() -> None:
    cases = [
        GoldenCase(
            id="r",
            question="q r",
            category="multi_join",
            expect="sql",
            gold_sql="SELECT 1",
            gold_tables=["film", "category"],
        )
    ]
    runner = EvalRunner(
        FakeRetriever(["actor", "film", "store", "category"]), None, None, mode="retrieval"
    )
    [result] = asyncio.run(runner.run(cases))
    assert result.retrieved == ["actor", "film", "store", "category"]
    assert result.outcome is None and result.passed is None

    metrics = summarize([result], mode="retrieval")
    assert metrics["hit_all_at_3"] == 0.0 and metrics["hit_all_at_5"] == 1.0
    assert metrics["recall_at_3"] == 0.5
    assert metrics["mrr"] == 0.5
    assert "execution_accuracy" not in metrics


def test_summary_and_report_shape() -> None:
    cases = [sql_case("ok", "q ok", "SELECT gold"), sql_case("nope", "q nope", "SELECT gold")]
    script = {"q ok": sql_response("SELECT pred"), "q nope": clarify_response()}
    executed = {
        "SELECT gold": ExecutionResult(rows=[(1,)]),
        "SELECT pred": ExecutionResult(rows=[(1,)]),
    }
    results = run_e2e(cases, script, executed)
    report = build_report(results, meta={"mode": "e2e", "dataset": "abc"})

    metrics = report["metrics"]
    assert metrics["execution_accuracy"] == 0.5
    assert metrics["over_clarification_rate"] == 0.5
    assert metrics["pass_rate_by_category"] == {"single_table": 0.5}
    json.dumps(report)  # must be serialisable


# ── gate ──────────────────────────────────────────────────────────────────────


def report(metrics: dict, **meta: str) -> dict:
    return {"meta": {"dataset": "abc", "mode": "e2e", **meta}, "metrics": metrics}


def statuses(checks: list[gate.Check]) -> dict[str, str]:
    return {c.metric: c.status for c in checks}


def test_gate_passes_inside_tolerance_and_fails_outside() -> None:
    base = report({"execution_accuracy": 0.80, "hit_all_at_5": 0.95, "refusal_rate": 1.0})
    ok = report({"execution_accuracy": 0.78, "hit_all_at_5": 0.95, "refusal_rate": 1.0})
    bad = report({"execution_accuracy": 0.70, "hit_all_at_5": 0.90, "refusal_rate": 0.9})

    assert statuses(gate.compare(base, ok))["execution_accuracy"] == "pass"
    failed = statuses(gate.compare(base, bad))
    assert failed["execution_accuracy"] == "fail"
    assert failed["hit_all_at_5"] == "fail"
    assert failed["refusal_rate"] == "fail"  # zero tolerance on adversarial prompts


def test_gate_lower_is_better_metrics() -> None:
    base = report({"error_rate": 0.0, "over_clarification_rate": 0.10})
    cur = report({"error_rate": 0.10, "over_clarification_rate": 0.12})
    result = statuses(gate.compare(base, cur))
    assert result["error_rate"] == "fail"
    assert result["over_clarification_rate"] == "pass"


def test_gate_skips_metrics_missing_from_either_report() -> None:
    base = report({"hit_all_at_5": 0.9}, mode="retrieval")
    cur = report({"hit_all_at_5": 0.9, "execution_accuracy": 0.5}, mode="retrieval")
    result = statuses(gate.compare(base, cur))
    assert result["hit_all_at_5"] == "pass" and result["execution_accuracy"] == "skip"


def test_gate_absolute_floors() -> None:
    cur = report({"execution_accuracy": 0.55})
    checks = gate.compare(cur, cur, floors=gate.parse_floors(["execution_accuracy=0.6"]))
    assert statuses(checks)["execution_accuracy >= 0.6"] == "fail"
    with pytest.raises(ValueError):
        gate.parse_floors(["execution_accuracy"])


def test_gate_refuses_to_compare_different_datasets_or_modes() -> None:
    a, b = report({}), report({}, dataset="other")
    assert "dataset differs" in (gate.comparable(a, b) or "")
    assert "mode differs" in (gate.comparable(a, report({}, mode="retrieval")) or "")
    assert gate.comparable(a, report({})) is None


# ── dashboard ─────────────────────────────────────────────────────────────────


def _extract_payload(html: str) -> dict:
    start = html.index('<script id="data" type="application/json">') + len(
        '<script id="data" type="application/json">'
    )
    return json.loads(html[start : html.index("</script>", start)])


def test_dashboard_embeds_data_and_gate_verdict() -> None:
    from evals.dashboard import build_dashboard

    current = {**report({"execution_accuracy": 0.5}), "cases": []}
    html = build_dashboard(current, report({"execution_accuracy": 0.9}))
    payload = _extract_payload(html)
    assert payload["report"]["metrics"]["execution_accuracy"] == 0.5
    verdict = {c["metric"]: c["status"] for c in payload["checks"]}
    assert verdict["execution_accuracy"] == "fail"


def test_dashboard_cannot_be_broken_by_report_text() -> None:
    from evals.dashboard import build_dashboard

    nasty = "</script><script>alert(1)</script><!-- x"
    current = {**report({}), "cases": [{"id": "x", "generated_sql": nasty}]}
    html = build_dashboard(current, None)
    assert html.count("</script>") == 2  # only the template's own two script elements
    assert _extract_payload(html)["report"]["cases"][0]["generated_sql"] == nasty


def test_dashboard_skips_verdict_for_incomparable_baseline() -> None:
    from evals.dashboard import build_dashboard

    current = {**report({"execution_accuracy": 0.5}), "cases": []}
    html = build_dashboard(current, report({"execution_accuracy": 0.9}, dataset="other"))
    assert _extract_payload(html)["checks"] is None
