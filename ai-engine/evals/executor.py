"""Run a query read-only against the evaluation database, to compare result sets."""

from dataclasses import dataclass
from typing import Any

from psycopg import Error as PsycopgError
from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.sql_safety import UnsafeSqlError, assert_read_only


@dataclass(frozen=True)
class ExecutionResult:
    rows: list[tuple[Any, ...]] | None = None
    error: str | None = None
    # True when the result hit the row cap, so it cannot be compared reliably.
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and self.rows is not None


class ReadOnlyExecutor:
    """The eval harness's own guard rails, independent of the system under test: the query must
    pass the read-only check, then runs in a READ ONLY transaction with a statement timeout."""

    def __init__(
        self, pool: AsyncConnectionPool, *, timeout_seconds: float = 30, max_rows: int = 1000
    ) -> None:
        self._pool = pool
        self._timeout_ms = int(timeout_seconds * 1000)
        self._max_rows = max_rows

    async def run(self, sql: str) -> ExecutionResult:
        try:
            query = assert_read_only(sql)
        except UnsafeSqlError as exc:
            return ExecutionResult(error=str(exc))
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute("SET TRANSACTION READ ONLY")
                await conn.execute(f"SET LOCAL statement_timeout = {self._timeout_ms}")  # type: ignore[arg-type]
                cursor = await conn.execute(query)  # type: ignore[arg-type]
                fetched = await cursor.fetchmany(self._max_rows + 1)
        except PsycopgError as exc:
            return ExecutionResult(error=f"{type(exc).__name__}: {exc}".strip())
        truncated = len(fetched) > self._max_rows
        return ExecutionResult(
            rows=[tuple(r) for r in fetched[: self._max_rows]], truncated=truncated
        )
