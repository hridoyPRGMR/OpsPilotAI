"""PostgreSQL: the first dialect. Every use of psycopg and pglast in the engine is in this package."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg import Error as PsycopgError
from psycopg import OperationalError
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from opspilot_ai_engine.contracts import Relationship, TableInfo
from opspilot_ai_engine.dialects.base import Advice, Dialect, ValueStatistic, quote_if_needed
from opspilot_ai_engine.dialects.postgres import guard, health, introspection
from opspilot_ai_engine.dialects.postgres.legacy import import_legacy
from opspilot_ai_engine.errors import DatabaseUnavailable, SqlExecutionError
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy

log = logging.getLogger(__name__)

# Words PostgreSQL needs quoted that an unquoted lower-case name could still collide with.
_RESERVED = frozenset(
    "user order group table select from where limit offset column check default end "
    "desc asc primary references references grant all analyse analyze both case cast "
    "constraint current_user do else for foreign having in into leading not null on only "
    "or placeholder session_user some symmetric then to trailing union unique using when".split()
)


def _quote_ident(name: str) -> str:
    return quote_if_needed(name, _RESERVED)


def _create_index(table: str, columns) -> str:  # noqa: ANN001
    return f"CREATE INDEX ON {_quote_always(table)} ({', '.join(_quote_always(c) for c in columns)});"


def _quote_always(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _vacuum(table: str) -> str:
    return f"VACUUM (ANALYZE) {_quote_always(table)};"


class PostgresDialect(Dialect):
    name = "postgresql"
    display_name = "PostgreSQL"
    default_schema = "public"
    sqlglot_name = "postgres"
    syntax_rule = (
        "Use standard PostgreSQL syntax. Copy table and column names EXACTLY as written in the schema, including the "
        'double quotes: a name shown as "Bookings" must be written "Bookings" (unquoted, Postgres lowercases it and '
        "the query fails)."
    )
    ties_syntax = "ORDER BY ... FETCH FIRST 1 ROWS WITH TIES"
    code_types = frozenset(
        {"integer", "smallint", "bigint", "boolean", "text", "character varying", "character", "USER-DEFINED"}
    )
    advice = Advice(create_index=_create_index, reclaim_space=_vacuum)

    def __init__(self, url: str, *, pool_min: int = 1, pool_max: int = 5) -> None:
        # No connection is made here, so the guard (which needs none) can be used on its own, as the tests do.
        self._url = url
        self._pool_min, self._pool_max = pool_min, pool_max
        self._pool: AsyncConnectionPool | None = None

    # ── connection ──────────────────────────────────────────────────────────────
    async def open(self) -> None:
        self._pool = AsyncConnectionPool(self._url, min_size=self._pool_min, max_size=self._pool_max, open=False)
        # wait=False: start even if PostgreSQL is still booting; readiness reports the database state.
        await self._pool.open(wait=False)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()

    def _need_pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise RuntimeError("The dialect was not opened.")
        return self._pool

    @asynccontextmanager
    async def _translated(self) -> AsyncIterator[None]:
        """Connection trouble from the driver becomes DatabaseUnavailable, whose text is safe to show."""
        try:
            yield
        except (OperationalError, PoolTimeout) as exc:
            log.error("Database unavailable: %s", exc)
            raise DatabaseUnavailable(self.describe_failure(exc)) from exc

    async def ping(self, timeout: float = 3) -> None:
        try:
            async with self._need_pool().connection(timeout=timeout) as conn:
                await conn.execute("SELECT 1")
        except Exception as exc:
            raise DatabaseUnavailable(self.describe_failure(exc)) from exc

    def describe_failure(self, exc: BaseException) -> str:
        if isinstance(exc, DatabaseUnavailable):
            return exc.reason
        text = str(exc).lower()
        if "password authentication failed" in text or "authentication" in text:
            return "The database refused the user name or password."
        if "does not exist" in text and "database" in text:
            return "The database name does not exist on that server."
        if "timeout" in text or "timed out" in text or "couldn't get a connection" in text:
            return "The server did not answer in time (wrong host or port, a firewall, or the server is down)."
        if "name or service not known" in text or "could not translate host" in text or "getaddrinfo" in text:
            return "The host name could not be found."
        if "connection refused" in text:
            return "Nothing is listening on that host and port."
        return f"The database could not be used ({type(exc).__name__})."

    # ── schema ──────────────────────────────────────────────────────────────────
    async def tables(self, schema: str) -> list[TableInfo]:
        async with self._translated():
            return await introspection.extract_tables(self._need_pool(), schema)

    async def relationships(self, schema: str) -> list[Relationship]:
        async with self._translated():
            return await introspection.extract_relationships(self._need_pool(), schema)

    async def value_statistics(self, schema: str, max_values: int) -> list[ValueStatistic]:
        async with self._translated():
            return await introspection.extract_value_hints(self._need_pool(), schema, max_values)

    def quote_ident(self, name: str) -> str:
        return _quote_ident(name)

    # ── SQL ─────────────────────────────────────────────────────────────────────
    def enforce(self, sql: str, policy: SqlPolicy) -> GuardResult:
        return guard.enforce(sql, policy)

    def assert_read_only(self, sql: str) -> str:
        return guard.assert_read_only(sql)

    def is_ordered(self, sql: str) -> bool:
        return guard.is_ordered(sql)

    async def run_read_only(self, sql: str, *, timeout_seconds: float, max_rows: int) -> tuple[list[tuple], bool]:
        query = self.assert_read_only(sql)
        try:
            async with self._need_pool().connection() as conn, conn.transaction():
                await conn.execute("SET TRANSACTION READ ONLY")
                await conn.execute(f"SET LOCAL statement_timeout = {int(timeout_seconds * 1000)}")  # type: ignore[arg-type]
                cursor = await conn.execute(query)  # type: ignore[arg-type]
                fetched = await cursor.fetchmany(max_rows + 1)
        except PsycopgError as exc:
            raise SqlExecutionError(f"{type(exc).__name__}: {exc}".strip()) from exc
        return [tuple(r) for r in fetched[:max_rows]], len(fetched) > max_rows

    # ── the database's own statistics ───────────────────────────────────────────
    async def health(self, schema: str, visible: frozenset[str] | None, growth: float = 1.0):  # noqa: ANN201
        async with self._translated():
            return await health.database_health(self._need_pool(), schema, visible, self.advice, growth)

    async def explain(self, schema: str, sql: str, visible: frozenset[str] | None):  # noqa: ANN201
        async with self._translated():
            return await health.explain_query(self._need_pool(), schema, sql, visible, self.advice)

    # ── earlier versions ────────────────────────────────────────────────────────
    async def import_legacy(self, state, dimensions: int) -> None:  # noqa: ANN001
        await import_legacy(self._need_pool(), state, dimensions)
