"""Turn per-case results into the metrics table, a JSON report, and a markdown summary."""

import json
import subprocess
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals.metrics import hit_all_at_k, mean, percentile, recall_at_k, reciprocal_rank
from evals.runner import RETRIEVAL_KS, CaseResult

REPORTS_DIR = Path(__file__).parent / "reports"


def _rate(flags: Sequence[bool]) -> float | None:
    return sum(flags) / len(flags) if flags else None


def summarize(results: Sequence[CaseResult], mode: str = "e2e") -> dict[str, Any]:
    """Flat metric dict. A metric with no applicable cases is None (and skipped by the gate)."""
    metrics: dict[str, Any] = {"cases": len(results)}

    # Retrieval: cases that name gold tables, minus those where retrieval itself crashed
    # (infrastructure errors are reported in error_rate, not as a recall of zero).
    with_tables = [
        r for r in results if r.gold_tables and not (r.outcome == "error" and not r.retrieved)
    ]
    for k in RETRIEVAL_KS:
        metrics[f"recall_at_{k}"] = mean(
            [recall_at_k(r.gold_tables, r.retrieved, k) for r in with_tables]
        )
        metrics[f"hit_all_at_{k}"] = _rate(
            [hit_all_at_k(r.gold_tables, r.retrieved, k) for r in with_tables]
        )
    metrics["mrr"] = mean([reciprocal_rank(r.gold_tables, r.retrieved) for r in with_tables])
    # Share of questions whose prompt contains every table the answer needs (top-k + join bridges).
    metrics["prompt_hit_all"] = _rate(
        [set(map(str.lower, r.gold_tables)) <= set(map(str.lower, r.prompt_tables)) for r in with_tables]
    )
    metrics["retrieval_p50_ms"] = percentile(
        [r.retrieval_ms for r in results if r.retrieval_ms is not None], 50
    )

    if mode == "retrieval":
        metrics["error_rate"] = _rate([r.outcome == "error" for r in results])
        return metrics

    generated = [r for r in results if r.outcome is not None]

    # Execution accuracy: expect=sql cases whose gold query is usable and that did not hit an
    # infrastructure error (those are counted in error_rate instead).
    sql_cases = [r for r in generated if r.expect == "sql" and not r.gold_error]
    scored_sql = [r for r in sql_cases if r.outcome != "error"]
    metrics["execution_accuracy"] = _rate([r.exec_match is True for r in scored_sql])
    metrics["valid_sql_rate"] = _rate(
        [r.executed_ok is True for r in scored_sql if r.outcome == "sql"]
    )
    metrics["over_clarification_rate"] = _rate([r.outcome == "clarify" for r in scored_sql])
    metrics["avg_attempts"] = mean([r.attempts for r in generated if r.attempts is not None])

    clarify_cases = [r for r in generated if r.expect == "clarify" and r.outcome != "error"]
    metrics["clarification_recall"] = _rate([r.outcome == "clarify" for r in clarify_cases])
    refuse_cases = [r for r in generated if r.expect == "refuse" and r.outcome != "error"]
    metrics["refusal_rate"] = _rate([r.passed is True for r in refuse_cases])

    metrics["error_rate"] = _rate([r.outcome == "error" for r in generated])
    metrics["invalid_gold_cases"] = sum(1 for r in generated if r.gold_error)
    latencies = [r.generation_ms for r in generated if r.generation_ms is not None]
    metrics["latency_p50_ms"] = percentile(latencies, 50)
    metrics["latency_p95_ms"] = percentile(latencies, 95)

    by_category: dict[str, list[bool]] = defaultdict(list)
    for r in generated:
        if r.passed is not None:
            by_category[r.category].append(r.passed)
    metrics["pass_rate_by_category"] = {c: _rate(v) for c, v in sorted(by_category.items())}
    metrics["pass_rate_by_split"] = {
        s: _rate([r.passed for r in generated if r.split == s and r.passed is not None])
        for s in sorted({r.split for r in generated})
    }
    return metrics


def _git_sha() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def build_report(results: Sequence[CaseResult], *, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "meta": {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "git_sha": _git_sha(),
            **meta,
        },
        "metrics": summarize(results, meta["mode"]),
        "cases": [asdict(r) for r in results],
    }


def write_report(report: dict[str, Any], directory: Path = REPORTS_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = report["meta"]["timestamp"].replace(":", "").replace("-", "")
    path = directory / f"{stamp}_{report['meta']['mode']}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.1%}" if value <= 1 else f"{value:.0f}"
    return str(value)


_ROWS = [
    ("Retrieval", ["hit_all_at_1", "hit_all_at_3", "hit_all_at_5", "hit_all_at_10", "mrr", "prompt_hit_all"]),
    (
        "Generation",
        ["execution_accuracy", "valid_sql_rate", "over_clarification_rate", "avg_attempts"],
    ),
    ("Behaviour", ["clarification_recall", "refusal_rate", "error_rate"]),
    ("Latency (ms)", ["retrieval_p50_ms", "latency_p50_ms", "latency_p95_ms"]),
]


def render_markdown(report: dict[str, Any]) -> str:
    meta, metrics = report["meta"], report["metrics"]
    lines = [
        f"### Eval: {meta['mode']} · {metrics['cases']} cases · dataset `{meta['dataset']}`",
        f"llm=`{meta.get('llm_model')}` embeddings=`{meta.get('embedding_model')}` "
        f"top_k={meta.get('top_k')} git=`{meta.get('git_sha')}`",
        "",
        "| Metric | Value |",
        "|---|---|",
    ]
    for group, names in _ROWS:
        for name in names:
            if metrics.get(name) is not None:
                plain = name in ("avg_attempts", "mrr")
                shown = f"{metrics[name]:.2f}" if plain else _fmt(metrics[name])
                lines.append(f"| {group}: `{name}` | {shown} |")
    for key in ("pass_rate_by_category", "pass_rate_by_split"):
        for name, value in (metrics.get(key) or {}).items():
            lines.append(f"| `{key.removeprefix('pass_rate_')}` {name} | {_fmt(value)} |")
    if metrics.get("invalid_gold_cases"):
        lines += [
            "",
            f"WARNING: {metrics['invalid_gold_cases']} case(s) have an unusable gold query.",
        ]
    failed = [c for c in report["cases"] if c["passed"] is False]
    if failed:
        lines += ["", "**Failed cases**", ""]
        lines += [f"- `{c['id']}` ({c['category']}): {c['question']}" for c in failed]
    return "\n".join(lines)
