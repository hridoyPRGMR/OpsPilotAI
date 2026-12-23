"""Command line: ``python -m evals {validate-dataset|run|gate|dashboard}`` (run from ``ai-engine/``)."""

import argparse
import asyncio
import json
import os
import sys
import webbrowser
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from evals import gate as gate_mod
from evals.dashboard import build_dashboard
from evals.dataset import DEFAULT_DATASET, DatasetError, fingerprint, load_dataset, select
from evals.executor import ReadOnlyExecutor
from evals.report import REPORTS_DIR, build_report, render_markdown, write_report
from evals.runner import EvalRunner

BASELINE_PATH = Path(__file__).parent / "baseline.json"


@asynccontextmanager
async def _open_engine() -> AsyncIterator[tuple[Any, Any, Any]]:
    # Imported lazily so `gate` and `validate-dataset --offline` need no database settings.
    from opspilot_ai_engine.config import get_settings
    from opspilot_ai_engine.dialects import create_dialect
    from opspilot_ai_engine.main import build_engine
    from opspilot_ai_engine.state import StateDb

    # Settings requires the gateway secret even though the HTTP layer is not used here.
    os.environ.setdefault("ENGINE_API_KEY", "eval-harness-key-0123456789")
    settings = get_settings()
    dialect = create_dialect(settings.db_dialect, settings.database_url, pool_max=settings.db_pool_max_size)
    await dialect.open()
    # The harness measures the model, so it never reads or writes the engine's learned state.
    state = StateDb(":memory:")
    try:
        yield settings, build_engine(settings, dialect, state), dialect
    finally:
        await dialect.close()
        state.close()


def _guard_dialect() -> Any:
    """The dialect whose guard checks the gold queries. It never connects, so it works without a database."""
    from opspilot_ai_engine.dialects import create_dialect

    return create_dialect(os.environ.get("DB_DIALECT", "postgresql"), "unused://offline")


def _run_async(coro: Coroutine[Any, Any, int]) -> int:
    # the database driver's async mode needs a selector loop on Windows (same as the engine's entry point).
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


# ── validate-dataset ──────────────────────────────────────────────────────────


async def _validate(args: argparse.Namespace) -> int:
    cases = load_dataset(args.dataset, _guard_dialect())
    print(f"{len(cases)} cases parsed OK (dataset {fingerprint(args.dataset)}).")
    by_expect: dict[str, int] = {}
    for c in cases:
        by_expect[c.expect] = by_expect.get(c.expect, 0) + 1
    print("  by expectation:", ", ".join(f"{k}={v}" for k, v in sorted(by_expect.items())))
    if args.offline:
        return 0

    problems = 0
    async with _open_engine() as (_, engine, dialect):
        known = {t.table_name.lower() for t in (await engine.catalog.snapshot()).tables}
        executor = ReadOnlyExecutor(dialect)
        for case in cases:
            for table in case.gold_tables:
                if table.lower() not in known:
                    print(f"  FAIL {case.id}: gold table '{table}' does not exist in the schema.")
                    problems += 1
            if case.gold_sql is None:
                continue
            result = await executor.run(case.gold_sql)
            if not result.ok:
                print(f"  FAIL {case.id}: gold SQL did not run: {result.error}")
                problems += 1
            elif result.truncated:
                print(f"  FAIL {case.id}: gold result exceeds the row cap; make it deterministic.")
                problems += 1
            elif not result.rows or all(all(v is None for v in r) for r in result.rows):
                print(f"  WARN {case.id}: gold result is empty/NULL; a wrong query could match it.")
    print("Dataset is consistent with the database." if not problems else f"{problems} problem(s).")
    return 1 if problems else 0


# ── run ───────────────────────────────────────────────────────────────────────


async def _run(args: argparse.Namespace) -> int:
    cases = select(
        load_dataset(args.dataset), split=args.split, category=args.category, limit=args.limit
    )
    if not cases:
        print("No cases match the filters.", file=sys.stderr)
        return 2

    async with _open_engine() as (settings, engine, dialect):
        runner = EvalRunner(
            engine.retriever,
            engine.generator if args.mode == "e2e" else None,
            ReadOnlyExecutor(dialect) if args.mode == "e2e" else None,
            mode=args.mode,
            concurrency=args.concurrency,
            prompt_top_k=settings.retrieval_top_k,
        )
        results = await runner.run(cases)
        meta = {
            "mode": args.mode,
            "dataset": fingerprint(args.dataset),
            "split": args.split,
            "llm_model": settings.llm_model if args.mode == "e2e" else None,
            "embedding_model": settings.embedding_model,
            "embedding_dimensions": settings.embedding_dimensions,
            "top_k": settings.retrieval_top_k,
            "max_attempts": settings.llm_max_attempts,
        }

    report = build_report(results, meta=meta)
    path = write_report(report, args.out)
    print(render_markdown(report))
    print(f"\nFull report: {path}")
    if args.save_baseline:
        BASELINE_PATH.write_text(
            json.dumps({"meta": report["meta"], "metrics": report["metrics"]}, indent=2),
            encoding="utf-8",
        )
        print(f"Baseline saved: {BASELINE_PATH}")
    return 0


# ── gate ──────────────────────────────────────────────────────────────────────


def _latest_report(directory: Path) -> Path:
    reports = sorted(directory.glob("*.json"))
    if not reports:
        raise SystemExit(f"No reports in {directory}; run `python -m evals run` first.")
    return reports[-1]


def _gate(args: argparse.Namespace) -> int:
    baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
    current_path = args.current or _latest_report(REPORTS_DIR)
    current = json.loads(current_path.read_text(encoding="utf-8"))

    if reason := gate_mod.comparable(baseline, current):
        print(f"Cannot compare {current_path.name} with the baseline: {reason}", file=sys.stderr)
        return 2

    checks = gate_mod.compare(baseline, current, floors=gate_mod.parse_floors(args.min))
    table = gate_mod.render(checks)
    print(f"Gate: {current_path.name} vs {args.baseline.name}\n\n{table}")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"### Eval gate\n\n{table}\n")

    failed = [c for c in checks if c.status == "fail"]
    print("\nGATE FAILED" if failed else "\nGate passed.")
    return 1 if failed else 0


# ── entry ─────────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)

    p = sub.add_parser("validate-dataset", help="Check the dataset (and gold SQL against the DB).")
    common(p)
    p.add_argument("--offline", action="store_true", help="Only parse; do not touch the database.")

    p = sub.add_parser("run", help="Score the engine on the dataset and write a report.")
    common(p)
    p.add_argument(
        "--mode",
        choices=["retrieval", "e2e"],
        default="e2e",
        help="retrieval: embeddings + pgvector only (no LLM). e2e: full generation.",
    )
    p.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    p.add_argument("--category")
    p.add_argument("--limit", type=int, help="Smoke run: only the first N matching cases.")
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument("--out", type=Path, default=REPORTS_DIR)
    p.add_argument("--save-baseline", action="store_true", help="Store this run as the baseline.")

    p = sub.add_parser("gate", help="Fail if a report regressed against the baseline.")
    p.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    p.add_argument("--current", type=Path, help="Report JSON (default: newest in reports/).")
    p.add_argument(
        "--min",
        action="append",
        default=[],
        metavar="METRIC=VALUE",
        help="Absolute floor, repeatable, e.g. --min execution_accuracy=0.6",
    )

    p = sub.add_parser("dashboard", help="Build a self-contained HTML page for a report.")
    p.add_argument("--current", type=Path, help="Report JSON (default: newest in reports/).")
    p.add_argument("--baseline", type=Path, default=BASELINE_PATH)
    p.add_argument("--out", type=Path, default=REPORTS_DIR / "dashboard.html")
    p.add_argument("--open", action="store_true", help="Open the page in the default browser.")
    return parser


def _dashboard(args: argparse.Namespace) -> int:
    current_path = args.current or _latest_report(REPORTS_DIR)
    report = json.loads(current_path.read_text(encoding="utf-8"))
    baseline = (
        json.loads(args.baseline.read_text(encoding="utf-8")) if args.baseline.exists() else None
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(build_dashboard(report, baseline), encoding="utf-8")
    print(f"Dashboard for {current_path.name}: {args.out}")
    if baseline is None:
        print("No baseline found; deltas and the gate verdict will be missing.")
    if args.open:
        webbrowser.open(args.out.resolve().as_uri())
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "dashboard":
            return _dashboard(args)
        if args.command == "gate":
            return _gate(args)
        return _run_async(_validate(args) if args.command == "validate-dataset" else _run(args))
    except DatasetError as exc:
        print(f"Dataset error: {exc}", file=sys.stderr)
        return 2
