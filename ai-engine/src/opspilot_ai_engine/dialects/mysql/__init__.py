"""MySQL: the engine's third database. Every use of aiomysql / PyMySQL and of the MySQL SQL rules is in this package.

``schema`` and "database" are the same thing in MySQL, so the default schema is the database named in DATABASE_URL.
MariaDB speaks the same protocol and mostly the same SQL; it is not tested here.
"""

import asyncio
import logging
import ssl
import warnings
from urllib.parse import parse_qs, unquote, urlsplit

import aiomysql
from pymysql.err import MySQLError

from opspilot_ai_engine.contracts import Relationship, TableInfo
from opspilot_ai_engine.dialects.base import (
    ANSI_RESERVED,
    Advice,
    Dialect,
    ValueStatistic,
    quote_if_needed,
)
from opspilot_ai_engine.dialects.mysql import guard, health, introspection
from opspilot_ai_engine.errors import DatabaseUnavailable, SqlExecutionError
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy

log = logging.getLogger(__name__)

# Fixed for every session the engine opens, so the text is read by the server the way the guard read it
# (no ANSI_QUOTES, no NO_BACKSLASH_ESCAPES, strict grouping).
SQL_MODE = (
    "ONLY_FULL_GROUP_BY,STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION"
)

_RESERVED = ANSI_RESERVED | frozenset(
    "index key keys show range read write rank rows row groups lead lag function system condition dual explain schema "
    "schemas usage use xor div mod interval join left right like lock match rename replace regexp rlike delete insert "
    "update set values variables window with recursive over partition cube stored virtual lateral json_table "
    "accessible add alter analyze before between bigint binary blob call cascade change char collate convert create "
    "cross current_date current_time current_timestamp database databases day_hour decimal describe distinct double drop "
    "each elseif enclosed escaped exists fetch float float4 float8 force fulltext generated get high_priority if ignore "
    "infile inner inout int int1 int2 int3 int4 int8 integer iterate kill leave lines load localtime localtimestamp "
    "long longblob longtext loop low_priority maxvalue mediumblob mediumint mediumtext natural numeric optimize option "
    "optionally out outer outfile precision procedure purge release repeat require resignal restrict return revoke "
    "separator signal smallint spatial specific sql sqlexception sqlstate sqlwarning ssl starting straight_join "
    "terminated tinyblob tinyint tinytext trigger undo unlock unsigned varbinary varchar varcharacter varying while "
    "year_month zerofill".split()
)


def _create_index(table: str, columns) -> str:  # noqa: ANN001
    name = "idx_" + "_".join([table, *columns])[:55]
    return f"CREATE INDEX {introspection.quote(name)} ON {introspection.quote(table)} " \
           f"({', '.join(introspection.quote(c) for c in columns)});"


def parse_url(url: str) -> dict:
    """``mysql://user:password@host:3306/database?ssl=true`` (also ``mysql+aiomysql://``) into connection arguments."""
    parts = urlsplit(url.strip())
    if parts.scheme.split("+")[0] not in ("mysql", "mariadb"):
        raise ValueError("DATABASE_URL for MySQL must look like mysql://user:password@host:3306/database")
    query = {k: v[-1] for k, v in parse_qs(parts.query).items()}
    mode = (query.get("ssl") or query.get("ssl-mode") or query.get("sslmode") or "").lower()
    context: ssl.SSLContext | None = None
    if mode in ("1", "true", "yes", "require", "required", "verify_identity", "verify-full"):
        context = ssl.create_default_context()
    elif mode in ("skip-verify", "preferred", "prefer", "verify_ca"):
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return {
        "host": parts.hostname or "localhost",
        "port": parts.port or 3306,
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "db": unquote(parts.path.lstrip("/")),
        "ssl": context,
    }


class MySqlDialect(Dialect):
    name = "mysql"
    display_name = "MySQL"
    sqlglot_name = "mysql"
    syntax_rule = (
        "Use MySQL 8 syntax. Copy table and column names EXACTLY as written in the schema, wrapped in backticks "
        "(`Bookings`.`Total`): table names are case-sensitive. Text values go in single quotes. Dates: DATE_FORMAT(col, "
        "'%Y-%m') to group by month, DATEDIFF(a, b) for days, TIMESTAMPDIFF(HOUR, a, b), DATE_SUB(CURDATE(), INTERVAL "
        "30 DAY) for relative dates, YEAR(), MONTH(), DAYNAME(). Join strings with CONCAT(), never ||. There is no "
        "DATE_TRUNC, EXTRACT(... FROM) is fine, no ILIKE (LIKE ignores case already), no '::' cast (use CAST(x AS "
        "DECIMAL(12,2))), no FILTER (use SUM(CASE WHEN ...)). Every selected column that is not aggregated must be in "
        "GROUP BY. '/' already gives a decimal; DIV is integer division. Limit rows with LIMIT n."
    )
    ties_syntax = (
        "a subquery for the best value that returns every row equal to it "
        "(e.g. WHERE total = (SELECT MAX(total) FROM ...)), or RANK() OVER (ORDER BY ...) = 1 in a subquery"
    )
    code_types = frozenset(
        {"tinyint", "smallint", "mediumint", "int", "integer", "bigint", "bit", "boolean", "char", "varchar", "enum", "set"}
    )
    advice = Advice(create_index=_create_index, reclaim_space=lambda table: None)

    def __init__(self, url: str, *, pool_min: int = 1, pool_max: int = 5) -> None:
        # Nothing connects here, so the guard (which needs no connection) can be used on its own, as the tests do.
        self._args = parse_url(url)
        self._pool_max = pool_max
        self._pool: aiomysql.Pool | None = None
        self._lock = asyncio.Lock()

    @property
    def default_schema(self) -> str:  # type: ignore[override]
        return self._args["db"]

    # ── connection ──────────────────────────────────────────────────────────────
    async def open(self) -> None:
        """The pool is made on first use, so a server that is still starting never stops this service from starting."""
        return None

    async def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            await self._pool.wait_closed()
            self._pool = None

    async def _need_pool(self) -> aiomysql.Pool:
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    try:
                        self._pool = await aiomysql.create_pool(
                            **self._args, minsize=1, maxsize=self._pool_max, autocommit=True, charset="utf8mb4",
                            connect_timeout=5, pool_recycle=1800, init_command=f"SET SESSION sql_mode = '{SQL_MODE}'",
                        )
                    except (MySQLError, OSError, TimeoutError) as exc:
                        log.error("Database unavailable: %s", exc)
                        raise DatabaseUnavailable(self.describe_failure(exc)) from exc
        return self._pool

    async def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        pool = await self._need_pool()
        try:
            async with pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
                await cur.execute(sql, args or None)
                return list(await cur.fetchall())
        except (MySQLError, OSError, TimeoutError) as exc:
            raise DatabaseUnavailable(self.describe_failure(exc)) from exc

    async def ping(self, timeout: float = 3) -> None:
        try:
            await asyncio.wait_for(self._rows("SELECT 1 AS ok"), timeout)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            raise DatabaseUnavailable(self.describe_failure(exc)) from exc

    def describe_failure(self, exc: BaseException) -> str:
        if isinstance(exc, DatabaseUnavailable):
            return exc.reason
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else 0
        text = str(exc).lower()
        if code in (1045, 1044, 1698) or "access denied" in text:
            return "The database refused the user name or password."
        if code == 1049 or "unknown database" in text:
            return "The database name does not exist on that server."
        if code in (2005,) or "name or service not known" in text or "getaddrinfo" in text:
            return "The host name could not be found."
        if code in (2003, 2002) or "connection refused" in text or "can't connect" in text:
            return "Nothing is listening on that host and port."
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timed out" in text:
            return "The server did not answer in time (wrong host or port, a firewall, or the server is down)."
        if "ssl" in text:
            return "The server and this app disagree about SSL. Add ?ssl=true to DATABASE_URL, or remove it for a local server."
        return f"The database could not be used ({type(exc).__name__})."

    # ── schema ──────────────────────────────────────────────────────────────────
    async def tables(self, schema: str) -> list[TableInfo]:
        return introspection.tables_from_rows(await self._rows(introspection.TABLES_SQL, (schema,)))

    async def relationships(self, schema: str) -> list[Relationship]:
        rows = await self._rows(introspection.RELATIONSHIPS_SQL, (schema, schema))
        return [Relationship(**r) for r in rows]

    async def value_statistics(self, schema: str, max_values: int) -> list[ValueStatistic]:
        """Where MySQL already knows a column's distinct values (an ENUM, or a histogram the owner built) that is used.
        A small table's code-like column is read once for its distinct values; a big table is never scanned."""
        rows = await self._rows(introspection.TABLES_SQL, (schema,))
        out: list[ValueStatistic] = []
        estimates = {r["table_name"]: int(r["table_rows"]) for r in await self._rows(introspection.ROW_ESTIMATES_SQL, (schema,))}
        try:
            histograms = {(r["table_name"], r["column_name"]): r["histogram"] for r in await self._rows(introspection.HISTOGRAMS_SQL, (schema,))}
        except DatabaseUnavailable:
            histograms = {}  # MariaDB and older servers have no COLUMN_STATISTICS
        done: set[tuple[str, str]] = set()
        for r in rows:
            table, column = r["table_name"], r["column_name"]
            if column is None or r["column_key"] in ("PRI",) or r["is_foreign_key"]:
                continue
            members = introspection.enum_members(r["column_type"])
            if members and len(members) <= max_values:
                out.append((table, column, members, [1 / len(members)] * len(members)))
                done.add((table, column))
                continue
            histogram = histograms.get((table, column))
            hist = introspection.histogram_values(histogram, max_values) if histogram else None
            if hist:
                out.append((table, column, hist[0], hist[1]))
                done.add((table, column))
        pool = await self._need_pool()
        for r in rows:
            table, column = r["table_name"], r["column_name"]
            if (table, column) in done or column is None or r["data_type"].lower() not in self.code_types:
                continue
            if r["column_key"] == "PRI" or r["is_foreign_key"] or estimates.get(table, 0) > introspection.STAT_ROW_LIMIT:
                continue
            q = introspection.quote
            try:
                async with pool.acquire() as conn, conn.cursor() as cur:
                    await cur.execute(
                        f"SELECT {q(column)}, COUNT(*) FROM {q(schema)}.{q(table)} GROUP BY 1 ORDER BY 2 DESC LIMIT {max_values + 1}"
                    )
                    found = await cur.fetchall()
            except (MySQLError, OSError, TimeoutError):
                continue
            total = sum(n for _, n in found)
            if len(found) > max_values or not total or len(found) == total:
                continue  # too many distinct values, or every value appears once: a key or free text, not a code
            kept = [(str(v), n / total) for v, n in found if v is not None]
            if kept:
                out.append((table, column, [v for v, _ in kept], [f for _, f in kept]))
        return out

    def quote_ident(self, name: str) -> str:
        return quote_if_needed(name, _RESERVED, "`")

    # ── SQL ─────────────────────────────────────────────────────────────────────
    def enforce(self, sql: str, policy: SqlPolicy) -> GuardResult:
        return guard.enforce(sql, policy)

    def assert_read_only(self, sql: str) -> str:
        return guard.assert_read_only(sql)

    def is_ordered(self, sql: str) -> bool:
        return guard.is_ordered(sql)

    async def run_read_only(self, sql: str, *, timeout_seconds: float, max_rows: int) -> tuple[list[tuple], bool]:
        query = self.assert_read_only(sql)
        pool = await self._need_pool()
        try:
            async with pool.acquire() as conn:
                cur = await conn.cursor(aiomysql.SSCursor)  # streams: a huge result is never held in memory
                await cur.execute(f"SET SESSION sql_mode = '{SQL_MODE}'")
                await cur.execute("SET SESSION TRANSACTION READ ONLY")
                try:
                    await cur.execute(f"SET SESSION max_execution_time = {int(timeout_seconds * 1000)}")
                except MySQLError:  # MariaDB names it differently, in seconds
                    await cur.execute(f"SET SESSION max_statement_time = {int(timeout_seconds)}")
                await cur.execute("START TRANSACTION READ ONLY")
                await cur.execute(query)
                fetched = await cur.fetchmany(max_rows + 1)
                if len(fetched) > max_rows:
                    conn.close()  # abandon the rest of a huge result instead of reading it; the pool drops this connection
                    return [tuple(r) for r in fetched[:max_rows]], True
                await cur.close()
                await conn.rollback()
        except (MySQLError, OSError) as exc:
            raise SqlExecutionError(f"{type(exc).__name__}: {exc}".strip()) from exc
        return [tuple(r) for r in fetched], False

    # ── the database's own statistics ───────────────────────────────────────────
    async def health(self, schema: str, visible: frozenset[str] | None, growth: float = 1.0):  # noqa: ANN201
        tables = await self._rows(health.TABLE_FACTS_SQL, (schema,))
        indexes = await self._rows(health.INDEX_FACTS_SQL, (schema,))
        keys = await self._rows(health.FOREIGN_KEYS_SQL, (schema,))
        return health.database_health(tables, indexes, keys, visible, self.advice, growth)

    async def explain(self, schema: str, sql: str, visible: frozenset[str] | None):  # noqa: ANN201
        query = self.assert_read_only(sql)
        counts = {r["table_name"]: int(r["table_rows"]) for r in await self._rows(introspection.ROW_ESTIMATES_SQL, (schema,))}
        columns: dict[str, set[str]] = {}
        for t in introspection.tables_from_rows(await self._rows(introspection.TABLES_SQL, (schema,))):
            columns[t.table_name] = {c.name.lower() for c in t.columns}
        pool = await self._need_pool()
        try:
            async with pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute("SET SESSION TRANSACTION READ ONLY")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")  # EXPLAIN adds a "how the query was rewritten" note, not a problem
                    await cur.execute(f"EXPLAIN FORMAT=JSON {query}")
                plan = (await cur.fetchone())[0]
        except (MySQLError, OSError, TimeoutError) as exc:
            raise SqlExecutionError(f"{type(exc).__name__}: {exc}".strip()) from exc
        return health.explain_query(
            plan, counts, visible, self.advice, health.filter_columns(query, columns), health.table_aliases(query)
        )
