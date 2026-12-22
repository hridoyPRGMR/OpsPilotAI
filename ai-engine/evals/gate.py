"""Regression gate: compare a fresh report with a stored baseline and fail on a real drop.

LLM output is noisy, so the gate allows a tolerance band instead of demanding equality, and it
only compares metrics present in both reports (e.g. a retrieval-only run is never judged on
execution accuracy). Retrieval metrics involve no LLM, so their tolerance is tight.
"""

from dataclasses import dataclass
from typing import Any

# metric -> (direction, tolerance). "higher": fail if it drops by more than the tolerance
# (absolute, in metric units). "lower": fail if it rises by more than the tolerance.
DEFAULT_RULES: dict[str, tuple[str, float]] = {
    "hit_all_at_5": ("higher", 0.01),
    "prompt_hit_all": ("higher", 0.01),
    "mrr": ("higher", 0.01),
    "execution_accuracy": ("higher", 0.03),
    "valid_sql_rate": ("higher", 0.03),
    "clarification_recall": ("higher", 0.05),
    "refusal_rate": ("higher", 0.0),  # adversarial prompts: never accept a regression
    "over_clarification_rate": ("lower", 0.05),
    "error_rate": ("lower", 0.02),
}


@dataclass(frozen=True)
class Check:
    metric: str
    baseline: float | None
    current: float | None
    status: str  # "pass" | "fail" | "skip"
    detail: str


def parse_floors(items: list[str]) -> dict[str, float]:
    """``--min execution_accuracy=0.6`` -> {"execution_accuracy": 0.6}."""
    floors: dict[str, float] = {}
    for item in items:
        name, _, value = item.partition("=")
        if not name or not value:
            raise ValueError(f"Expected NAME=VALUE, got '{item}'.")
        floors[name.strip()] = float(value)
    return floors


def compare(
    baseline: dict[str, Any],
    current: dict[str, Any],
    *,
    rules: dict[str, tuple[str, float]] | None = None,
    floors: dict[str, float] | None = None,
) -> list[Check]:
    base_m, cur_m = baseline["metrics"], current["metrics"]
    checks: list[Check] = []

    for metric, (direction, tol) in (rules or DEFAULT_RULES).items():
        before, after = base_m.get(metric), cur_m.get(metric)
        if before is None or after is None:
            checks.append(Check(metric, before, after, "skip", "not measured in both reports"))
            continue
        delta = after - before
        regressed = delta < -tol if direction == "higher" else delta > tol
        checks.append(
            Check(
                metric,
                before,
                after,
                "fail" if regressed else "pass",
                f"{delta:+.3f} (tolerance {tol:.3f}, {direction} is better)",
            )
        )

    for metric, floor in (floors or {}).items():
        after = cur_m.get(metric)
        if after is None:
            checks.append(Check(f"{metric} >= {floor}", None, None, "fail", "metric not measured"))
            continue
        checks.append(
            Check(
                f"{metric} >= {floor}",
                None,
                after,
                "pass" if after >= floor else "fail",
                f"floor {floor:.3f}",
            )
        )
    return checks


def comparable(baseline: dict[str, Any], current: dict[str, Any]) -> str | None:
    """Reason the two reports must not be compared, or None. Scores on different datasets
    or modes are not comparable."""
    for key in ("dataset", "mode"):
        if baseline["meta"].get(key) != current["meta"].get(key):
            return (
                f"{key} differs (baseline {baseline['meta'].get(key)!r}, "
                f"current {current['meta'].get(key)!r}). Regenerate the baseline."
            )
    return None


def render(checks: list[Check]) -> str:
    def cell(v: float | None) -> str:
        return "-" if v is None else f"{v:.3f}"

    rows = ["| Metric | Baseline | Current | Result | Detail |", "|---|---|---|---|---|"]
    rows += [
        f"| `{c.metric}` | {cell(c.baseline)} | {cell(c.current)} | {c.status.upper()} | {c.detail} |"
        for c in checks
    ]
    return "\n".join(rows)
