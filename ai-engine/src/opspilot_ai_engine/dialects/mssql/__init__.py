"""SQL Server: the engine's fourth database. Every use of pymssql and of the T-SQL rules is in this package.

pymssql is synchronous (FreeTDS), so each operation runs on a worker thread with its own short-lived connection; a query
keeps one for its whole length and always ends in a ROLLBACK. ``schema`` is a SQL Server schema (``dbo`` by default) inside
the one database named in DATABASE_URL.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pymssql

from opspilot_ai_engine.contracts import Relationship, TableInfo
from opspilot_ai_engine.dialects.base import Advice, Dialect, ValueStatistic
from opspilot_ai_engine.dialects.mssql import guard, health, introspection
from opspilot_ai_engine.errors import DatabaseUnavailable, SqlExecutionError
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy

log = logging.getLogger(__name__)

# Applied to every session so the server reads the text the way the guard did, and dates mean the same thing everywhere.
SESSION_SETUP = (
    "SET NOCOUNT ON; SET QUOTED_IDENTIFIER ON; SET ANSI_NULLS ON; SET ARITHABORT ON; SET LANGUAGE us_english; "
    "SET DATEFIRST 7; SET LOCK_TIMEOUT 5000;"
)

_RESERVED = frozenset(
    "add all alter and any as asc authorization backup begin between break browse bulk by cascade case check checkpoint close "
    "clustered coalesce collate column commit compute constraint contains continue convert create cross current "
    "current_date current_time current_timestamp current_user cursor database dbcc deallocate declare default delete deny desc "
    "disk distinct distributed double drop dump else end errlvl escape except exec execute exists exit external fetch file "
    "fillfactor for foreign freetext from full function goto grant group having holdlock identity identity_insert identitycol "
    "if in index inner insert intersect into is join key kill left like lineno load merge national nocheck nonclustered not "
    "null nullif of off offsets on open opendatasource openquery openrowset openxml option or order outer over percent pivot "
    "plan precision primary print proc procedure public raiserror read readtext reconfigure references replication restore "
    "restrict return revert revoke right rollback rowcount rowguidcol rule save schema securityaudit select semantickeyphrasetable "
    "semanticsimilaritydetailstable semanticsimilaritytable session_user set setuser shutdown some statistics system_user "
    "table tablesample textsize then to top tran transaction trigger truncate try_convert tsequal union unique unpivot update "
    "updatetext use user values varying view waitfor when where while with within writetext rank type name status "
    "number date time year month day value user".split()
)


def quote_bracketed(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _create_index(table: str, columns) -> str:  # noqa: ANN001
    name = "IX_" + "_".join([table, *columns])[:100]
    return f"CREATE INDEX {quote_bracketed(name)} ON {quote_bracketed(table)} ({', '.join(quote_bracketed(c) for c in columns)});"


def parse_url(url: str) -> dict[str, Any]:
    """``mssql://user:password@host:1433/database`` (also ``sqlserver://`` and ``mssql+pymssql://``) into connect arguments."""
    parts = urlsplit(url.strip())
    if parts.scheme.split("+")[0] not in ("mssql", "sqlserver"):
        raise ValueError("DATABASE_URL for SQL Server must look like mssql://user:password@host:1433/database")
    query = {k.lower(): v[-1] for k, v in parse_qs(parts.query).items()}
    return {
        "server": parts.hostname or "localhost",
        "port": str(parts.port or 1433),
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "database": unquote(parts.path.lstrip("/")),
        "encrypt": query.get("encrypt", "").lower() in ("1", "true", "yes", "mandatory", "strict"),
    }


class MsSqlDialect(Dialect):
    name = "sqlserver"
    display_name = "SQL Server"
    default_schema = "dbo"
    sqlglot_name = "tsql"
    syntax_rule = (
        "Use SQL Server (T-SQL) syntax. Copy table and column names EXACTLY as written in the schema, wrapped in square "
        "brackets ([Bookings].[Total]). Text values go in single quotes. Limit rows with SELECT TOP (n) ..., or ORDER BY ... "
        "OFFSET 0 ROWS FETCH NEXT n ROWS ONLY; there is no LIMIT. Dates: DATEPART(month, d) / MONTH(d), FORMAT(d, 'yyyy-MM') "
        "to group by month, DATEDIFF(day, a, b) for days, DATEADD(day, -30, CAST(GETDATE() AS date)) for relative dates, "
        "EOMONTH(d). Join strings with + or CONCAT(). There is no ILIKE, no '::' cast (use CAST(x AS decimal(12,2))), no "
        "FILTER (use SUM(CASE WHEN ...)). Integer / integer is a whole number: write CAST(x AS decimal(18,4)) / y for a ratio "
        "or an average. Every selected column that is not aggregated must be in GROUP BY. ORDER BY is not allowed inside a "
        "subquery or CTE unless it has TOP or OFFSET."
    )
    ties_syntax = "SELECT TOP (1) WITH TIES ... ORDER BY ..."
    code_types = frozenset({"tinyint", "smallint", "int", "bigint", "bit", "char", "varchar", "nchar", "nvarchar"})
    advice = Advice(create_index=_create_index, reclaim_space=lambda table: None)

    def __init__(self, url: str, *, pool_min: int = 1, pool_max: int = 5) -> None:
        # Nothing connects here, so the guard (which needs no connection) can be used on its own, as the tests do.
        self._args = parse_url(url)
        self._slots = asyncio.Semaphore(pool_max)

    # ── connection ──────────────────────────────────────────────────────────────
    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def _connect(self, timeout: float) -> Any:
        a = self._args
        conn = pymssql.connect(
            server=a["server"], port=a["port"], user=a["user"], password=a["password"], database=a["database"],
            login_timeout=5, timeout=int(timeout), autocommit=True, charset="UTF-8", appname="OpsPilotAI",
            as_dict=True, tds_version="7.4",
        )
        try:
            with conn.cursor() as cur:
                cur.execute(SESSION_SETUP)
        except Exception:
            conn.close()
            raise
        return conn

    async def _run(self, work: Callable[[Any], Any], *, timeout: float = 30, translate: bool = True) -> Any:
        """Run ``work(connection)`` on a worker thread. A connection problem becomes DatabaseUnavailable; the caller's own
        SQL errors are left alone when ``translate`` is false."""

        def call() -> Any:
            conn = self._connect(timeout)
            try:
                return work(conn)
            finally:
                conn.close()

        async with self._slots:
            try:
                return await asyncio.to_thread(call)
            except pymssql.Error as exc:
                if not translate:
                    raise
                log.error("Database unavailable: %s", exc)
                raise DatabaseUnavailable(self.describe_failure(exc)) from exc

    @staticmethod
    def _query(conn: Any, sql: str, args: tuple = ()) -> list[dict]:
        with conn.cursor() as cur:
            cur.execute(sql, args or None)
            return list(cur.fetchall())

    async def ping(self, timeout: float = 3) -> None:
        try:
            await asyncio.wait_for(self._run(lambda c: self._query(c, "SELECT 1 AS ok"), timeout=timeout), timeout + 6)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            raise DatabaseUnavailable(self.describe_failure(exc)) from exc

    def describe_failure(self, exc: BaseException) -> str:
        if isinstance(exc, DatabaseUnavailable):
            return exc.reason
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else 0
        text = " ".join(str(a) for a in exc.args).lower()
        if code in (18456, 18452) or "login failed" in text:
            return "The database refused the user name or password."
        if code == 4060 or "cannot open database" in text:
            return "The database name does not exist on that server, or this login may not open it."
        if "unknown host" in text or "name or service not known" in text or "getaddrinfo" in text:
            return "The host name could not be found."
        if "connection refused" in text or "unable to connect" in text or code == 20009:
            return "Nothing is listening on that host and port."
        if "timed out" in text or "timeout" in text or code in (20003, 20002):
            return "The server did not answer in time (wrong host or port, a firewall, or the server is down)."
        if "ssl" in text or "tls" in text or "certificate" in text:
            return "The server and this app disagree about encryption (TLS)."
        return f"The database could not be used ({type(exc).__name__})."

    # ── schema ──────────────────────────────────────────────────────────────────
    async def tables(self, schema: str) -> list[TableInfo]:
        rows = await self._run(lambda c: self._query(c, introspection.TABLES_SQL, (schema,)))
        return introspection.tables_from_rows(rows)

    async def relationships(self, schema: str) -> list[Relationship]:
        rows = await self._run(lambda c: self._query(c, introspection.RELATIONSHIPS_SQL, (schema, schema)))
        return [Relationship(**r) for r in rows]

    async def value_statistics(self, schema: str, max_values: int) -> list[ValueStatistic]:
        """SQL Server's statistics need rights a read-only login lacks, so a small table's code-like column is read once for
        its distinct values; a big table is never scanned."""

        def work(conn: Any) -> list[ValueStatistic]:
            rows = self._query(conn, introspection.TABLES_SQL, (schema,))
            counts = {r["table_name"]: int(r["table_rows"] or 0) for r in self._query(conn, introspection.ROW_COUNTS_SQL, (schema,))}
            out: list[ValueStatistic] = []
            q = introspection.quote
            for r in rows:
                table, column = r["table_name"], r["column_name"]
                if column is None or r["data_type"].lower() not in self.code_types or r["is_primary_key"] or r["is_foreign_key"]:
                    continue
                if counts.get(table, 0) > introspection.STAT_ROW_LIMIT:
                    continue
                try:
                    found = self._query(
                        conn,
                        f"SELECT TOP ({max_values + 1}) {q(column)} AS v, COUNT(*) AS n FROM {q(schema)}.{q(table)} "
                        f"GROUP BY {q(column)} ORDER BY COUNT(*) DESC",
                    )
                except pymssql.Error:
                    continue
                total = sum(f["n"] for f in found)
                if len(found) > max_values or not total or len(found) == total:
                    continue  # too many distinct values, or every value appears once: a key or free text, not a code
                kept = [(str(f["v"]), f["n"] / total) for f in found if f["v"] is not None]
                if kept:
                    out.append((table, column, [v for v, _ in kept], [s for _, s in kept]))
            return out

        return await self._run(work)

    def quote_ident(self, name: str) -> str:
        if name.isidentifier() and name.isascii() and name == name.lower() and name.lower() not in _RESERVED:
            return name
        return quote_bracketed(name)

    # ── SQL ─────────────────────────────────────────────────────────────────────
    def enforce(self, sql: str, policy: SqlPolicy) -> GuardResult:
        return guard.enforce(sql, policy)

    def assert_read_only(self, sql: str) -> str:
        return guard.assert_read_only(sql)

    def is_ordered(self, sql: str) -> bool:
        return guard.is_ordered(sql)

    async def run_read_only(self, sql: str, *, timeout_seconds: float, max_rows: int) -> tuple[list[tuple], bool]:
        query = self.assert_read_only(sql)

        def work(conn: Any) -> tuple[list[tuple], bool]:
            with conn.cursor(as_dict=False) as cur:
                # SQL Server has no READ ONLY transaction. Everything runs in one that is rolled back, so even a write that
                # slipped past every check is undone; the login is meant to be unable to write at all.
                cur.execute("BEGIN TRANSACTION")
                cur.execute(query)
                fetched = cur.fetchmany(max_rows + 1)
                if len(fetched) <= max_rows:
                    cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION")
                # else: a huge result is abandoned, not read to the end. Closing the connection ends the transaction.
            return [tuple(r) for r in fetched[:max_rows]], len(fetched) > max_rows

        try:
            return await self._run(work, timeout=timeout_seconds, translate=False)
        except pymssql.Error as exc:
            raise SqlExecutionError(f"{type(exc).__name__}: {_message(exc)}") from exc

    # ── the database's own statistics ───────────────────────────────────────────
    async def health(self, schema: str, visible: frozenset[str] | None, growth: float = 1.0):  # noqa: ANN201
        def work(conn: Any):  # noqa: ANN202
            return (
                self._query(conn, health.TABLE_FACTS_SQL, (schema,)),
                self._query(conn, health.INDEX_FACTS_SQL, (schema,)),
                self._query(conn, health.FOREIGN_KEYS_SQL, (schema,)),
            )

        tables, indexes, keys = await self._run(work)
        return health.database_health(tables, indexes, keys, visible, self.advice, growth)

    async def explain(self, schema: str, sql: str, visible: frozenset[str] | None):  # noqa: ANN201
        from opspilot_ai_engine.analysis import HealthReport

        query = self.assert_read_only(sql)

        def work(conn: Any) -> tuple[str | None, dict[str, int], dict[str, set[str]]]:
            counts = {r["table_name"]: int(r["table_rows"] or 0) for r in self._query(conn, introspection.ROW_COUNTS_SQL, (schema,))}
            columns = {
                t.table_name: {c.name.lower() for c in t.columns}
                for t in introspection.tables_from_rows(self._query(conn, introspection.TABLES_SQL, (schema,)))
            }
            with conn.cursor(as_dict=False) as cur:
                try:
                    cur.execute("SET SHOWPLAN_XML ON")
                except pymssql.Error:
                    return None, counts, columns
                try:
                    cur.execute(query)  # with SHOWPLAN on, the plan comes back and nothing is executed
                    row = cur.fetchone()
                finally:
                    cur.execute("SET SHOWPLAN_XML OFF")
            return (row[0] if row else None), counts, columns

        try:
            plan, counts, columns = await self._run(work, translate=False)
        except pymssql.Error as exc:
            if _code(exc) == 262:  # SHOWPLAN permission denied
                return HealthReport(health.NEEDS_SHOWPLAN)
            raise SqlExecutionError(f"{type(exc).__name__}: {_message(exc)}") from exc
        if plan is None:
            return HealthReport(health.NEEDS_SHOWPLAN)
        return health.explain_plan(plan, counts, visible, self.advice, health.filter_columns(query, columns))


def _code(exc: BaseException) -> int:
    return exc.args[0] if exc.args and isinstance(exc.args[0], int) else 0


def _message(exc: BaseException) -> str:
    """The server's own sentence (pymssql keeps it as bytes in the second argument)."""
    raw = exc.args[1] if len(exc.args) > 1 else (exc.args[0] if exc.args else "")
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    return text.split("DB-Lib error", 1)[0].strip().replace("\n", " ")
