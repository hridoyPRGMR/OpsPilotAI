"""The engine's own memory: one SQLite file, never your database.

It holds what the engine derives or is taught, and nothing else:
  * the schema index (one embedding per table, rebuilt from your schema at any time),
  * verified question -> SQL examples (from thumbs-up answers and corrections),
  * learned definitions (the glossary).

Your database is only ever read. Nothing here needs an extension, a write privilege or a table in it, so the engine
works with a read-only login and does not care which database engine is on the other side.

Similarity is an exact cosine scan over unit vectors (``math.sumprod`` runs in C). A schema catalogue holds tens to a
few thousand rows, where an exact scan takes milliseconds and, unlike an approximate index, always sees every row.
The file is read on every search, so a second process sharing it never sees stale data.
"""

import array
import logging
import math
import sqlite3
import threading
from collections.abc import Collection, Iterable
from pathlib import Path

log = logging.getLogger(__name__)

_DDL = """
CREATE TABLE IF NOT EXISTS schema_index (
    table_name  TEXT PRIMARY KEY,
    schema_text TEXT NOT NULL,
    embedding   BLOB NOT NULL,
    dims        INTEGER NOT NULL,
    metadata    TEXT
);
CREATE TABLE IF NOT EXISTS examples (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    question       TEXT NOT NULL,
    question_key   TEXT NOT NULL UNIQUE,
    sql_text       TEXT NOT NULL,
    schema_version TEXT,
    embedding      BLOB NOT NULL,
    dims           INTEGER NOT NULL,
    created_at     TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS glossary (
    term       TEXT PRIMARY KEY,
    definition TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def pack(vector: Iterable[float]) -> bytes:
    """A unit-length float32 vector as bytes (cosine similarity is then a plain dot product)."""
    values = array.array("f", vector)
    norm = math.sqrt(math.sumprod(values, values))
    if norm > 0:
        values = array.array("f", (v / norm for v in values))
    return values.tobytes()


def unpack(blob: bytes) -> array.array:
    values = array.array("f")
    values.frombytes(blob)
    return values


def similarity(query: array.array, stored: array.array) -> float:
    return float(math.sumprod(query, stored))


class StateDb:
    """A thread-safe handle on the engine's SQLite file."""

    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_DDL)
        self._conn.commit()

    def execute(self, sql: str, params: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            self._conn.commit()
            return rows

    def executemany(self, sql: str, rows: Iterable[Iterable]) -> None:
        with self._lock:
            self._conn.executemany(sql, [tuple(r) for r in rows])
            self._conn.commit()

    def transaction(self, statements: list[tuple[str, list[tuple]]]) -> None:
        """Several statements that succeed or fail together."""
        with self._lock:
            try:
                for sql, rows in statements:
                    if rows:
                        self._conn.executemany(sql, rows)
                    else:
                        self._conn.execute(sql)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def rowcount(self, sql: str, params: Iterable = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur.rowcount

    def meta(self, key: str) -> str | None:
        rows = self.execute("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        self.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def best_matches(
    query: list[float],
    rows: Iterable[tuple[str, bytes]],
    top_k: int,
    allowed: Collection[str] | None = None,
) -> list[tuple[str, float]]:
    """(key, cosine similarity) of the ``top_k`` closest rows, best first; ``allowed`` limits which keys count."""
    q = unpack(pack(query))
    scored = [
        (key, similarity(q, unpack(blob)))
        for key, blob in rows
        if allowed is None or key in allowed
    ]
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:top_k]
