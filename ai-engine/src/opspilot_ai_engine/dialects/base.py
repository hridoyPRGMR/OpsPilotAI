"""What the engine needs from a database, and nothing about which database it is.

Everything that differs between PostgreSQL, MySQL, SQL Server and the rest sits behind :class:`Dialect`: how to
connect, how to read the schema, how to parse and check SQL, how to quote a name, what the model should be told about
the syntax, and how to read the database's own statistics. No module outside ``dialects/`` may import a database
driver or a SQL parser; ``tests/test_architecture.py`` enforces that.

A new dialect is a new package under ``dialects/``, one class here to subclass, and an entry in ``create_dialect``.
It ships only when it passes the same guard test suite and end-to-end scenarios as the first one.
"""

import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from opspilot_ai_engine.contracts import Relationship, TableInfo
from opspilot_ai_engine.dialects.stable_order import stable_order
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy

# What a check can say about a column's stored values: (table, column, values, share of rows each one holds).
ValueStatistic = tuple[str, str, list[str], list[float]]


@dataclass(frozen=True)
class ImportedTable:
    """One table a file import created."""

    name: str
    rows: int
    columns: list[str]
    source: str  # the sheet or file it came from
    note: str | None = None


class ImportNotSupported(Exception):
    """This database cannot take uploaded files (or the operator has not enabled it). The message says why."""


@dataclass(frozen=True)
class Advice:
    """Statements the health report suggests (never runs). Their syntax is the dialect's."""

    create_index: Callable[[str, Sequence[str]], str]
    # None when the database has nothing to reclaim (no dead rows to vacuum).
    reclaim_space: Callable[[str], str | None]


class Dialect(ABC):
    # ── identity, and what the model is told ────────────────────────────────────
    name: str  # "postgresql": the value of DB_DIALECT
    display_name: str  # "PostgreSQL": how the prompt names it
    default_schema: str  # "public": where the user's tables are unless DB_SCHEMA says otherwise
    # One prompt rule about syntax and naming for this database.
    syntax_rule: str
    sqlglot_name: str | None = None  # how sqlglot names this SQL; None leaves the model's text as it is

    def stable_order(self, sql: str) -> str:
        """``sql`` with one fixed order for rows that are paged through (see ``stable_order.py``)."""
        return stable_order(sql, self.sqlglot_name)

    # How to write "the top row, and every row tied with it" in this database.
    ties_syntax: str
    # Column data types that can hold a status, type or flag code (for value hints).
    code_types: frozenset[str]
    advice: Advice

    # ── connection ──────────────────────────────────────────────────────────────
    @abstractmethod
    async def open(self) -> None:
        """Prepare the connection pool. Must not fail because the database is still starting."""

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def ping(self, timeout: float = 3) -> None:
        """Return when a trivial query works; raise DatabaseUnavailable otherwise."""

    @abstractmethod
    def describe_failure(self, exc: BaseException) -> str:
        """One short line about a failure, safe to show anyone (kind only: never host, user or driver text)."""

    # ── schema ──────────────────────────────────────────────────────────────────
    @abstractmethod
    async def tables(self, schema: str) -> list[TableInfo]:
        """Base tables with their columns, keys and comments. Never the engine's own legacy tables, nor partitions."""

    @abstractmethod
    async def relationships(self, schema: str) -> list[Relationship]: ...

    @abstractmethod
    async def value_statistics(self, schema: str, max_values: int) -> list[ValueStatistic]:
        """Distinct values of low-cardinality columns, from the database's own statistics (no table is scanned)."""

    @abstractmethod
    def quote_ident(self, name: str) -> str:
        """The name as it must be written in this database's SQL."""

    # ── SQL ─────────────────────────────────────────────────────────────────────
    @abstractmethod
    def enforce(self, sql: str, policy: SqlPolicy) -> GuardResult:
        """Parse with this database's own parser; refuse anything that is not one read-only query over the
        caller's tables; mask protected columns. Raises UnsafeSqlError."""

    @abstractmethod
    def assert_read_only(self, sql: str) -> str:
        """Structural check only (no table policy). Returns the query without a trailing semicolon."""

    @abstractmethod
    def is_ordered(self, sql: str) -> bool:
        """True when the outermost query has an ORDER BY."""

    @abstractmethod
    async def run_read_only(
        self, sql: str, *, timeout_seconds: float, max_rows: int
    ) -> tuple[list[tuple], bool]:
        """Run one checked query read only. Returns (rows, truncated). Raises SqlExecutionError.

        The gateway executes user queries in production; this is for tools that need rows inside the engine
        (the evaluation harness)."""

    # ── advice about the database itself (no model, no user rows) ───────────────
    @abstractmethod
    async def health(self, schema: str, visible: frozenset[str] | None, growth: float = 1.0):  # -> HealthReport
        ...

    @abstractmethod
    async def explain(self, schema: str, sql: str, visible: frozenset[str] | None):  # -> HealthReport
        """The plan of a query that has already passed the guard, estimates only: the query is not executed."""

    # ── files (only a file database can take them) ──────────────────────────────
    @property
    def accepts_files(self) -> bool:
        return False

    async def import_file(self, filename: str, content: bytes, *, replace: bool = False) -> list[ImportedTable]:
        """Turn an uploaded CSV or Excel file into tables. Raises ImportNotSupported or ValueError (with a plain message)."""
        raise ImportNotSupported("This database type does not take uploaded files.")

    # ── earlier versions ────────────────────────────────────────────────────────
    async def import_legacy(self, state, dimensions: int) -> None:  # noqa: ANN001
        """Copy what an earlier version stored inside the user's database. Nothing to do unless that database
        ever held it."""
        return None


_SIMPLE_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")


def quote_if_needed(name: str, reserved: frozenset[str], quote: str = '"') -> str:
    """Quote a name only when it is not a plain lower-case word or is reserved (the ANSI way: a doubled quote escapes)."""
    if _SIMPLE_IDENT.match(name) and name not in reserved:
        return name
    return quote + name.replace(quote, quote * 2) + quote


# Words that need quoting in practically every SQL database. A dialect adds its own.
ANSI_RESERVED = frozenset(
    "user order group table select from where limit offset column check default end "
    "desc asc primary references grant all both case cast constraint current_user do else for foreign "
    "having in into leading not null on only or union unique using when then to".split()
)


def ansi_quote_ident(name: str) -> str:
    return quote_if_needed(name, ANSI_RESERVED)
