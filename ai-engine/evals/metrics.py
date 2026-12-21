"""Pure scoring functions: no I/O, fully unit-tested."""

import math
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any


def _norm_names(names: Sequence[str]) -> list[str]:
    return [n.lower() for n in names]


# ── Retrieval ─────────────────────────────────────────────────────────────────


def recall_at_k(gold: Sequence[str], retrieved: Sequence[str], k: int) -> float:
    """Share of gold tables found in the top-k retrieved tables."""
    wanted = set(_norm_names(gold))
    if not wanted:
        raise ValueError("recall needs at least one gold table.")
    return len(wanted & set(_norm_names(retrieved[:k]))) / len(wanted)


def hit_all_at_k(gold: Sequence[str], retrieved: Sequence[str], k: int) -> bool:
    """True when EVERY gold table is in the top-k: the condition generation needs."""
    return recall_at_k(gold, retrieved, k) == 1.0


def reciprocal_rank(gold: Sequence[str], retrieved: Sequence[str]) -> float:
    """1 / rank of the first gold table in the ranking (0 if none was retrieved)."""
    wanted = set(_norm_names(gold))
    for rank, name in enumerate(_norm_names(retrieved), start=1):
        if name in wanted:
            return 1 / rank
    return 0.0


# ── Execution accuracy ────────────────────────────────────────────────────────

_FLOAT_DIGITS = 4


def normalize_cell(value: Any) -> Any:
    """Make cells comparable across driver types: COUNT(*) as int vs numeric, dates, floats."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int | float | Decimal):
        number = float(value)
        return number if math.isnan(number) else round(number, _FLOAT_DIGITS) + 0.0  # -0.0 -> 0.0
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    return str(value)


def _normalize_rows(rows: Sequence[Sequence[Any]]) -> list[tuple[Any, ...]]:
    return [tuple(normalize_cell(c) for c in row) for row in rows]


def results_match(
    gold_rows: Sequence[Sequence[Any]],
    predicted_rows: Sequence[Sequence[Any]],
    *,
    ordered: bool = False,
) -> bool:
    """Do two result sets hold the same data?

    Column names are ignored (aliases are the model's choice), column order is not. Rows are
    compared as a multiset unless ``ordered``, so duplicates still count.
    """
    gold = _normalize_rows(gold_rows)
    predicted = _normalize_rows(predicted_rows)
    if len(gold) != len(predicted):
        return False
    if ordered:
        return gold == predicted
    return Counter(gold) == Counter(predicted)


# ── Aggregation helpers ───────────────────────────────────────────────────────


def mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile, p in [0, 100]."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]
