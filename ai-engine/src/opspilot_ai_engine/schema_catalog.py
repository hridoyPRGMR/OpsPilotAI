"""PostgreSQL schema introspection, relationship graph and semantic documents.

Ported from the .NET Schema feature (SchemaExtractorService, RelationshipGraphService,
SchemaBuilderService). Graph/document builders are pure functions so they are unit-testable
without a database.
"""

import asyncio
import hashlib
import logging
import re
import time
from collections import Counter, deque
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.contracts import ColumnInfo, Relationship, TableInfo
from opspilot_ai_engine.schema_policy import SchemaVisibility
from opspilot_ai_engine.sql_safety import protected_column_names

log = logging.getLogger(__name__)

# The engine's own tables live in the same database; never index them as user data.
VECTOR_TABLE = "schema_embeddings"
EXAMPLES_TABLE = "verified_examples"
GLOSSARY_TABLE = "learned_glossary"
# Tables an earlier version created inside the user's database. The engine no longer writes anything there, but old
# installs still have them, so they stay hidden from the schema the model reads.
ENGINE_TABLES = (VECTOR_TABLE, EXAMPLES_TABLE, GLOSSARY_TABLE)

Graph = dict[str, list[Relationship]]

_TABLES_SQL = """
SELECT
    t.table_name,
    c.column_name,
    c.data_type,
    c.is_nullable,
    EXISTS (
        SELECT 1 FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema   = kcu.table_schema
        WHERE tc.table_schema    = c.table_schema
          AND tc.table_name      = c.table_name
          AND tc.constraint_type = 'PRIMARY KEY'
          AND kcu.column_name    = c.column_name
    ) AS is_primary_key,
    EXISTS (
        SELECT 1 FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema   = kcu.table_schema
        WHERE tc.table_schema    = c.table_schema
          AND tc.table_name      = c.table_name
          AND tc.constraint_type = 'FOREIGN KEY'
          AND kcu.column_name    = c.column_name
    ) AS is_foreign_key,
    obj_description(format('%%I.%%I', t.table_schema, t.table_name)::regclass, 'pg_class')
        AS table_comment,
    col_description(format('%%I.%%I', t.table_schema, t.table_name)::regclass,
                    c.ordinal_position::int) AS column_comment
FROM information_schema.tables t
LEFT JOIN information_schema.columns c
       ON t.table_name   = c.table_name
      AND t.table_schema = c.table_schema
WHERE t.table_schema = %(schema)s
  AND t.table_type   = 'BASE TABLE'
  AND t.table_name  <> ALL(%(engine_tables)s)
  -- Partitions are storage detail: the parent table is the one to query, and dozens of
  -- near-identical partition documents would drown the real tables in retrieval.
  AND NOT COALESCE(
        (SELECT relispartition FROM pg_class
          WHERE oid = format('%%I.%%I', t.table_schema, t.table_name)::regclass), false)
ORDER BY t.table_name, c.ordinal_position
"""

_STATS_SQL = """
SELECT tablename AS table_name, attname AS column_name,
       most_common_vals::text::text[] AS vals, most_common_freqs AS freqs
FROM pg_stats
WHERE schemaname = %(schema)s
  AND most_common_vals IS NOT NULL
  AND cardinality(most_common_vals::text::text[]) <= %(max_values)s
"""

# Column types that can hold a status / type / flag code.
_CODE_TYPES = frozenset(
    {"integer", "smallint", "bigint", "boolean", "text", "character varying", "character", "USER-DEFINED"}
)
MAX_HINT_VALUES = 12
MAX_HINT_LENGTH = 40

_RELATIONSHIPS_SQL = """
SELECT
    tc.table_name   AS from_table,
    kcu.column_name AS from_column,
    ccu.table_name  AS to_table,
    ccu.column_name AS to_column
FROM information_schema.table_constraints tc
JOIN information_schema.key_column_usage kcu
  ON tc.constraint_name = kcu.constraint_name
 AND tc.table_schema    = kcu.table_schema
JOIN information_schema.constraint_column_usage ccu
  ON ccu.constraint_name = tc.constraint_name
 AND ccu.table_schema    = tc.table_schema
WHERE tc.constraint_type = 'FOREIGN KEY'
  AND tc.table_schema    = %(schema)s
"""


# ── Introspection ─────────────────────────────────────────────────────────────


def apply_value_hints(
    tables: list[TableInfo],
    stats: Iterable[tuple[str, str, list[str], list[float]]],
    pii_patterns: Sequence[str],
) -> None:
    """Attach the distinct values of code-like columns (from the planner's statistics) to the columns.

    Only a column whose listed values cover (nearly) all rows is described, so the list is complete.
    Keys, personal-data columns, long values and anything that looks like an address are left out.
    """
    by_name = {t.table_name: t for t in tables}
    protected = protected_column_names(pii_patterns, {t.table_name: [c.name for c in t.columns] for t in tables})
    for table_name, column_name, vals, freqs in stats:
        table = by_name.get(table_name)
        if table is None or column_name.lower() in protected or not vals or len(vals) != len(freqs):
            continue
        col = next((c for c in table.columns if c.name == column_name), None)
        if col is None or col.is_primary_key or col.is_foreign_key or col.data_type not in _CODE_TYPES:
            continue
        if sum(freqs) < 0.98 or any(v is None or len(v) > MAX_HINT_LENGTH or "@" in v for v in vals):
            continue
        ranked = sorted(zip(vals, freqs, strict=True), key=lambda p: -p[1])
        col.values = [f"{v} ({round(f * 100)}%)" for v, f in ranked]


async def extract_value_hints(
    pool: AsyncConnectionPool, schema: str
) -> list[tuple[str, str, list[str], list[float]]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_STATS_SQL, {"schema": schema, "max_values": MAX_HINT_VALUES})
        return [(r["table_name"], r["column_name"], r["vals"], r["freqs"]) for r in await cur.fetchall()]


async def extract_tables(pool: AsyncConnectionPool, schema: str) -> list[TableInfo]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_TABLES_SQL, {"schema": schema, "engine_tables": list(ENGINE_TABLES)})
        rows = await cur.fetchall()

    tables: dict[str, TableInfo] = {}
    for row in rows:
        table = tables.get(row["table_name"])
        if table is None:
            table = TableInfo(table_name=row["table_name"], description=row["table_comment"])
            tables[row["table_name"]] = table
        if row["column_name"] is not None:
            table.columns.append(
                ColumnInfo(
                    name=row["column_name"],
                    data_type=row["data_type"],
                    is_nullable=row["is_nullable"] == "YES",
                    is_primary_key=row["is_primary_key"],
                    is_foreign_key=row["is_foreign_key"],
                    description=row["column_comment"],
                )
            )
    return list(tables.values())


async def extract_relationships(pool: AsyncConnectionPool, schema: str) -> list[Relationship]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_RELATIONSHIPS_SQL, {"schema": schema})
        rows = await cur.fetchall()
    return [Relationship(**row) for row in rows]


# ── Relationship graph ────────────────────────────────────────────────────────


def _infer_target_table(fk_column: str, table_names: Iterable[str]) -> str | None:
    base = fk_column[:-3]  # strip "_id"
    candidates = {base, f"{base}s", f"{base}es"}
    if base.endswith("y"):
        candidates.add(f"{base[:-1]}ies")  # category_id -> categories
    lowered = {c.lower() for c in candidates}
    return next((t for t in table_names if t.lower() in lowered), None)


def build_graph(tables: list[TableInfo], relationships: list[Relationship]) -> Graph:
    """Bidirectional adjacency list from explicit FKs plus inferred ``*_id`` relationships."""
    graph: Graph = {t.table_name: [] for t in tables}
    seen: set[str] = set()

    def add_edge(rel: Relationship) -> None:
        if rel.key in seen:
            return
        seen.add(rel.key)
        graph.setdefault(rel.from_table, []).append(rel)

    for rel in relationships:
        add_edge(rel)
        add_edge(rel.reversed())

    explicit = {(r.from_table.lower(), r.from_column.lower()) for r in relationships}
    by_name = {t.table_name: t for t in tables}

    for table in tables:
        for col in table.columns:
            if not col.name.lower().endswith("_id"):
                continue
            if (table.table_name.lower(), col.name.lower()) in explicit:
                continue
            target = _infer_target_table(col.name, by_name)
            if target is None or target == table.table_name:
                continue
            pk = next((c.name for c in by_name[target].columns if c.is_primary_key), "id")
            inferred = Relationship(
                from_table=table.table_name,
                from_column=col.name,
                to_table=target,
                to_column=pk,
                is_inferred=True,
            )
            add_edge(inferred)
            add_edge(inferred.reversed())

    return graph


def bridge_tables(
    anchors: Sequence[str],
    graph: Graph,
    allowed: Collection[str] | None = None,
    limit: int = 3,
    max_hops: int = 3,
) -> list[str]:
    """Tables that join the anchors together along foreign keys (schema linking by join path).

    Similarity search finds the tables a question *mentions*; "customers from India" never names
    ``address`` or ``city``, yet they sit between ``customer`` and ``country``. For every pair of
    anchors this walks the shortest foreign-key path (at most ``max_hops`` edges) and counts the
    intermediate tables that are not anchors themselves; the ``limit`` most-used ones are returned.
    """
    anchor_set = set(anchors)
    adjacency = {t: sorted({r.to_table for r in rels}) for t, rels in graph.items()}
    votes: Counter[str] = Counter()

    for i, start in enumerate(anchors):
        parent: dict[str, str | None] = {start: None}
        queue = deque([(start, 0)])
        while queue:
            node, depth = queue.popleft()
            if depth == max_hops:
                continue
            for neighbour in adjacency.get(node, ()):
                if neighbour in parent or (allowed is not None and neighbour not in allowed):
                    continue
                parent[neighbour] = node
                queue.append((neighbour, depth + 1))
        for target in anchors[i + 1 :]:
            step = parent.get(target)
            while step is not None and step != start:
                if step not in anchor_set:
                    votes[step] += 1
                step = parent[step]

    return [t for t, _ in sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]


# ── Semantic documents (what gets embedded) ───────────────────────────────────


def _qualifiers(col: ColumnInfo) -> list[str]:
    q = []
    if col.is_primary_key:
        q.append("primary key")
    if col.is_foreign_key:
        q.append("foreign key")
    if not col.is_nullable:
        q.append("not null")
    return q


_SIMPLE_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_RESERVED = frozenset(
    "user order group table select from where limit offset column check default end "
    "desc asc primary references references grant all analyse analyze both case cast "
    "constraint current_user do else for foreign having in into leading not null on only "
    "or placeholder session_user some symmetric then to trailing union unique using when".split()
)


def quote_ident(name: str) -> str:
    """Return the identifier as it must be written in SQL (double-quoted when Postgres needs it)."""
    if _SIMPLE_IDENT.match(name) and name not in _RESERVED:
        return name
    return '"' + name.replace('"', '""') + '"'


def build_semantic_document(table: TableInfo, graph: Graph) -> str:
    lines = [f"Table: {quote_ident(table.table_name)}"]
    if table.description and table.description.strip():
        lines.append(f"Description: {table.description.strip()}")

    lines.append("Columns:")
    for col in table.columns:
        q = _qualifiers(col)
        suffix = f" ({', '.join(q)})" if q else ""
        note = f" -- {col.description.strip()}" if col.description else ""
        if col.values:
            note += f"{' ' if note else ' -- '}values: {', '.join(col.values)}"
        lines.append(f"  - {quote_ident(col.name)} ({col.data_type}){suffix}{note}")

    edges = graph.get(table.table_name, [])
    if edges:
        lines.append("Relationships:")
        lines.extend(
            f"  - {quote_ident(r.from_table)}.{quote_ident(r.from_column)} -> "
            f"{quote_ident(r.to_table)}.{quote_ident(r.to_column)}"
            for r in edges
        )

    keywords = {table.table_name.lower()}
    for col in table.columns:
        clean = col.name.lower().replace("_id", "").replace("_", " ").strip()
        if clean:
            keywords.add(clean)
    for r in edges:
        keywords.update((r.from_table.lower(), r.to_table.lower()))
    lines.append("Business Keywords:")
    lines.append(f"  - {', '.join(sorted(keywords))}")

    return "\n".join(lines)


# ── Cached snapshot ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SchemaSnapshot:
    tables: list[TableInfo]
    relationships: list[Relationship]
    graph: Graph

    @cached_property
    def _documents(self) -> dict[str, str]:
        return {t.table_name: build_semantic_document(t, self.graph) for t in self.tables}

    def documents(self) -> dict[str, str]:
        return self._documents

    @cached_property
    def version(self) -> str:
        """Short fingerprint of the schema text; changes when tables, columns or notes change."""
        digest = hashlib.sha256()
        for name in sorted(self._documents):
            digest.update(name.encode())
            digest.update(self._documents[name].encode())
        return digest.hexdigest()[:12]


class SchemaCatalog:
    """Introspects the database and caches the result for ``ttl_seconds``."""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        schema: str,
        ttl_seconds: int,
        visibility: SchemaVisibility | None = None,
        *,
        value_hints: bool = False,
        pii_patterns: Sequence[str] = (),
    ) -> None:
        self._value_hints = value_hints
        self._pii_patterns = tuple(pii_patterns)
        self.visibility = visibility or SchemaVisibility()
        self.schema = schema
        self._pool = pool
        self._schema = schema
        self._ttl = ttl_seconds
        self._lock = asyncio.Lock()
        self._snapshot: SchemaSnapshot | None = None
        self._loaded_at = 0.0

    async def snapshot(self, *, refresh: bool = False) -> SchemaSnapshot:
        async with self._lock:
            fresh = time.monotonic() - self._loaded_at < self._ttl
            if self._snapshot is not None and fresh and not refresh:
                return self._snapshot

            log.info("Introspecting PostgreSQL schema '%s'", self._schema)
            tables = await extract_tables(self._pool, self._schema)
            if self._value_hints:
                try:
                    apply_value_hints(
                        tables, await extract_value_hints(self._pool, self._schema), self._pii_patterns
                    )
                except Exception:  # statistics are a bonus: never fail the schema because of them
                    log.warning("Column value hints unavailable", exc_info=True)
            relationships = await extract_relationships(self._pool, self._schema)
            tables, relationships = self.visibility.apply(tables, relationships)
            self._snapshot = SchemaSnapshot(
                tables, relationships, build_graph(tables, relationships)
            )
            self._loaded_at = time.monotonic()
            secrets_hidden = sum(len(v) for v in self.visibility.resolved_secrets.values())
            log.info(
                "Schema snapshot: %d tables, %d FKs, %d secret columns hidden",
                len(tables),
                len(relationships),
                secrets_hidden,
            )
            return self._snapshot
