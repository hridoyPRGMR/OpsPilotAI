"""What every dialect's SQL guard shares: the policy a caller is held to, the result of a check, and the error.

The guard itself is dialect-specific (it needs that database's own parser) and lives with the dialect, for example
``dialects/postgres/guard.py``. This module has no database driver or parser in it.
"""

import fnmatch
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

MASK = "***"

_FENCE = re.compile(r"^```(?:sql)?\s*|\s*```$", flags=re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")


class UnsafeSqlError(ValueError):
    """The SQL is not allowed (or not valid). The message is shown to the model for correction."""


# ── Policy ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SqlPolicy:
    """What the caller may see. ``tables`` None means "do not restrict relations"."""

    # Visible tables -> their visible columns (exact names). Anything else is refused.
    tables: Mapping[str, tuple[str, ...]] | None = None
    # Schema qualifier allowed on table names (e.g. "public"); no qualifier is always fine.
    schema: str | None = None
    # Lower-case column names that are masked in output and refused anywhere else.
    protected: frozenset[str] = frozenset()
    # table -> lower-case names of columns that must not be used at all.
    hidden: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardResult:
    sql: str  # the query to run; rewritten only when protected columns were masked
    relations: tuple[str, ...]  # base tables the query reads
    masked_columns: tuple[str, ...]  # output columns replaced by a mask


def protected_column_names(
    patterns: Iterable[str], columns_by_table: Mapping[str, Iterable[str]]
) -> frozenset[str]:
    """Resolve glob patterns (``*email*``, ``users.dob``) to lower-case column names.

    A pattern without a dot matches a column name in any table. ``table.column`` matches that
    column only in tables of that name. Matching ignores case.
    """
    protected: set[str] = set()
    for raw in patterns:
        pattern = raw.strip().lower()
        if not pattern:
            continue
        table_pat, _, column_pat = pattern.rpartition(".")
        for table, columns in columns_by_table.items():
            if table_pat and not fnmatch.fnmatchcase(table.lower(), table_pat):
                continue
            protected.update(
                c.lower() for c in columns if fnmatch.fnmatchcase(c.lower(), column_pat)
            )
    return frozenset(protected)


# ── Helpers ───────────────────────────────────────────────────────────────────


def normalize_sql(raw: str) -> str:
    """Strip markdown fences, collapse all whitespace (incl. \\r and \\n) to single spaces."""
    without_fences = _FENCE.sub("", raw.strip())
    return _WHITESPACE.sub(" ", without_fences).strip()
