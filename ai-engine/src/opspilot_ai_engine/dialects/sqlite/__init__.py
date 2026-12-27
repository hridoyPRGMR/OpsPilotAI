"""SQLite: a database in one file, which is also how uploaded CSV and Excel files are served. Every use of sqlite3 for
the user's data and of sqlglot in the engine is in this package."""

import asyncio
import logging
import sqlite3
from pathlib import Path
from urllib.parse import unquote

from opspilot_ai_engine.contracts import Relationship, TableInfo
from opspilot_ai_engine.dialects.base import (
    ANSI_RESERVED,
    Advice,
    Dialect,
    ImportedTable,
    ImportNotSupported,
    ValueStatistic,
    quote_if_needed,
)
from opspilot_ai_engine.dialects.sqlite import guard, health, importer, introspection
from opspilot_ai_engine.errors import DatabaseUnavailable, SqlExecutionError
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy

log = logging.getLogger(__name__)

_RESERVED = ANSI_RESERVED | frozenset(
    "index key transaction replace view trigger virtual with without values window glob match regexp like between "
    "abort action after analyze attach autoincrement before begin by cascade collate commit conflict cross database "
    "deferrable deferred delete detach each escape except exclusive exists explain fail full if ignore immediate "
    "indexed initially inner insert instead intersect isnull join left natural notnull nothing of outer plan pragma "
    "query raise recursive reindex release rename restrict right rollback row savepoint set temp temporary update "
    "vacuum".split()
)


def path_from_url(url: str) -> Path:
    """``sqlite:///data/x.db`` (relative), ``sqlite:////abs/x.db``, ``sqlite:///C:/x.db`` or a bare path."""
    text = url.strip()
    if text.lower().startswith("sqlite://"):
        text = text[len("sqlite://") :]
        text = text[1:] if text.startswith("/") else text  # the one slash that separates the (empty) host
    elif text.lower().startswith("sqlite:"):
        text = text[len("sqlite:") :]
    return Path(unquote(text))


def _create_index(table: str, columns) -> str:  # noqa: ANN001
    name = "idx_" + "_".join([table, *columns])[:60]
    return f'CREATE INDEX "{name}" ON "{table}" ({", ".join(chr(34) + c + chr(34) for c in columns)});'


class SqliteDialect(Dialect):
    name = "sqlite"
    display_name = "SQLite"
    default_schema = "main"
    sqlglot_name = "sqlite"
    syntax_rule = (
        "Use SQLite syntax. Copy table and column names EXACTLY as written in the schema, including any double "
        "quotes. Dates are stored as text ('2024-05-31' or '2024-05-31 14:30:00'): use date(), datetime() and "
        "strftime('%Y-%m', col) to group by month, julianday(a) - julianday(b) for a number of days, and "
        "date('now', '-30 days') for relative dates. There is no DATE_TRUNC, EXTRACT, ILIKE or '::' cast. "
        "Integer / integer is a whole number: write CAST(x AS REAL) / y for a ratio or an average. "
        "Write text values in single quotes ('Paid'); a double-quoted word is a column name."
    )
    ties_syntax = (
        "a subquery for the best value that returns every row equal to it "
        "(e.g. WHERE total = (SELECT max(total) FROM ...); SQLite has no WITH TIES)"
    )
    code_types = frozenset(
        {"integer", "int", "smallint", "bigint", "tinyint", "boolean", "bool", "text", "varchar", "char", "character",
         "nvarchar", "nchar", "string", "enum"}
    )
    advice = Advice(create_index=_create_index, reclaim_space=lambda table: None)

    def __init__(self, url: str, *, file_import: bool = False) -> None:
        self._path = path_from_url(url)
        self._file_import = file_import

    @property
    def path(self) -> Path:
        return self._path

    # ── connection ──────────────────────────────────────────────────────────────
    async def open(self) -> None:
        """A data file this service manages is created empty on first start, so "no data yet" is a normal, answerable
        state (zero tables) and not a connection error."""
        if self._file_import and not self._path.exists():
            self._path.parent.mkdir(parents=True, exist_ok=True)
            sqlite3.connect(self._path).close()
            log.info("Created an empty data file at %s; upload a CSV or Excel file to fill it", self._path)

    async def close(self) -> None:
        return None

    def _connect(self, *, strict: bool = False) -> sqlite3.Connection:
        """The file is opened read only and the connection refuses writes. ``strict`` adds an authorizer that allows
        nothing but reading columns and calling safe functions: used for every statement that came from outside."""
        if not self._path.exists():
            raise DatabaseUnavailable("The data file does not exist (check the path in DATABASE_URL).")
        conn = sqlite3.connect(f"file:{self._path.resolve().as_posix()}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA query_only = ON")
        if hasattr(conn, "setconfig"):
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        if strict:
            conn.set_authorizer(guard.authorizer_for(None))
        return conn

    async def _run(self, work, *, strict: bool = False):  # noqa: ANN001, ANN202
        def call():  # noqa: ANN202
            conn = self._connect(strict=strict)
            try:
                return work(conn)
            except sqlite3.OperationalError as exc:
                if strict:
                    raise  # the caller's own query failed: its message is the answer
                raise DatabaseUnavailable(self.describe_failure(exc)) from exc
            finally:
                conn.close()

        return await asyncio.to_thread(call)

    async def ping(self, timeout: float = 3) -> None:
        await self._run(lambda conn: conn.execute("SELECT 1").fetchone())

    def describe_failure(self, exc: BaseException) -> str:
        if isinstance(exc, DatabaseUnavailable):
            return exc.reason
        text = str(exc).lower()
        if "unable to open" in text:
            return "The data file could not be opened (is the path right, and is the folder readable?)."
        if "locked" in text or "busy" in text:
            return "The data file is busy (an upload is being written). Try again in a moment."
        if "not a database" in text or "malformed" in text:
            return "That file is not a valid SQLite database."
        return f"The data file could not be used ({type(exc).__name__})."

    # ── schema ──────────────────────────────────────────────────────────────────
    async def tables(self, schema: str) -> list[TableInfo]:
        return await self._run(introspection.extract_tables)

    async def relationships(self, schema: str) -> list[Relationship]:
        return await self._run(introspection.extract_relationships)

    async def value_statistics(self, schema: str, max_values: int) -> list[ValueStatistic]:
        def work(conn: sqlite3.Connection):  # noqa: ANN202
            return introspection.extract_value_statistics(
                conn, introspection.extract_tables(conn), self.code_types, max_values
            )

        return await self._run(work)

    def quote_ident(self, name: str) -> str:
        return quote_if_needed(name, _RESERVED)

    # ── SQL ─────────────────────────────────────────────────────────────────────
    def enforce(self, sql: str, policy: SqlPolicy) -> GuardResult:
        return guard.enforce(sql, policy)

    def assert_read_only(self, sql: str) -> str:
        return guard.assert_read_only(sql)

    def is_ordered(self, sql: str) -> bool:
        return guard.is_ordered(sql)

    async def run_read_only(self, sql: str, *, timeout_seconds: float, max_rows: int) -> tuple[list[tuple], bool]:
        query = self.assert_read_only(sql)

        def work(conn: sqlite3.Connection):  # noqa: ANN202
            import time

            deadline = time.monotonic() + timeout_seconds
            conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
            fetched = conn.execute(query).fetchmany(max_rows + 1)
            return [tuple(r) for r in fetched[:max_rows]], len(fetched) > max_rows

        try:
            return await self._run(work, strict=True)
        except sqlite3.Error as exc:
            raise SqlExecutionError(f"{type(exc).__name__}: {exc}") from exc

    # ── the file's own facts ────────────────────────────────────────────────────
    async def health(self, schema: str, visible: frozenset[str] | None, growth: float = 1.0):  # noqa: ANN201
        return await self._run(lambda conn: health.database_health(conn, visible, self.advice, growth))

    async def explain(self, schema: str, sql: str, visible: frozenset[str] | None):  # noqa: ANN201
        return await self._run(lambda conn: health.explain_query(conn, sql, visible, self.advice))

    # ── uploaded files ──────────────────────────────────────────────────────────
    @property
    def accepts_files(self) -> bool:
        return self._file_import

    async def import_file(self, filename: str, content: bytes, *, replace: bool = False) -> list[ImportedTable]:
        if not self._file_import:
            raise ImportNotSupported(
                "Uploading files is switched off. It only works on a data file that OpsPilot manages itself "
                "(set FILE_IMPORT=true and let DATABASE_URL point at a new file); your own database file is never written to."
            )

        def work() -> list[ImportedTable]:
            conn = sqlite3.connect(self._path, timeout=15)
            try:
                return importer.import_into(conn, filename, content, replace=replace)
            finally:
                conn.close()

        return await asyncio.to_thread(work)
