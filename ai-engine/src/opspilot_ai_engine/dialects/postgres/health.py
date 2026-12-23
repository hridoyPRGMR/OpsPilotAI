"""PostgreSQL's own statistics (pg_stat_*, pg_class, pg_index) read with fixed, read-only catalog queries."""

import json

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.analysis import HealthReport, build_report
from opspilot_ai_engine.dialects.base import Advice
from opspilot_ai_engine.dialects.postgres.legacy import ENGINE_TABLES
from opspilot_ai_engine.dialects.postgres.plan import analyze_plan

_TABLES_SQL = """
SELECT c.relname AS table_name,
       COALESCE(s.n_live_tup, 0)::bigint AS live_rows,
       COALESCE(s.n_dead_tup, 0)::bigint AS dead_rows,
       COALESCE(s.seq_scan, 0)::bigint   AS seq_scans,
       COALESCE(s.idx_scan, 0)::bigint   AS idx_scans,
       pg_total_relation_size(c.oid)::bigint AS total_bytes
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname = %(schema)s AND c.relkind = 'r' AND c.relname <> ALL(%(engine_tables)s)
"""

_INDEXES_SQL = """
SELECT t.relname AS table_name, i.relname AS index_name, x.indisunique AS is_unique,
       x.indisprimary AS is_primary, COALESCE(s.idx_scan, 0)::bigint AS scans,
       pg_relation_size(i.oid)::bigint AS bytes
FROM pg_index x
JOIN pg_class t ON t.oid = x.indrelid
JOIN pg_class i ON i.oid = x.indexrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
LEFT JOIN pg_stat_user_indexes s ON s.indexrelid = i.oid
WHERE n.nspname = %(schema)s AND t.relname <> ALL(%(engine_tables)s)
"""

# Foreign keys whose first column starts no index: joins and cascading deletes must scan the whole table.
_UNINDEXED_FK_SQL = """
SELECT t.relname AS table_name, a.attname AS column_name, r.relname AS references_table
FROM pg_constraint c
JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_class r ON r.oid = c.confrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
WHERE c.contype = 'f' AND n.nspname = %(schema)s AND t.relname <> ALL(%(engine_tables)s)
  AND NOT EXISTS (SELECT 1 FROM pg_index x WHERE x.indrelid = c.conrelid AND x.indkey[0] = c.conkey[1])
"""


async def explain_query(
    pool: AsyncConnectionPool, schema: str, sql: str, visible: frozenset[str] | None, advice: Advice
) -> HealthReport:
    """sql must already have passed the engine's guard. EXPLAIN without ANALYZE plans the query but never runs it."""
    params = {"schema": schema, "engine_tables": list(ENGINE_TABLES)}
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute(_TABLES_SQL, params)
                rows = {t["table_name"]: t["live_rows"] for t in await cur.fetchall()}
                await cur.execute("EXPLAIN (FORMAT JSON) " + sql)
                raw = (await cur.fetchone())["QUERY PLAN"]
    plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
    return analyze_plan(plan, rows, visible, advice.create_index)


async def database_health(
    pool: AsyncConnectionPool, schema: str, visible: frozenset[str] | None, advice: Advice, growth: float = 1.0
) -> HealthReport:
    params = {"schema": schema, "engine_tables": list(ENGINE_TABLES)}
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET TRANSACTION READ ONLY")
                await cur.execute(_TABLES_SQL, params)
                tables = await cur.fetchall()
                await cur.execute(_INDEXES_SQL, params)
                indexes = await cur.fetchall()
                await cur.execute(_UNINDEXED_FK_SQL, params)
                fks = await cur.fetchall()
    return build_report(tables, indexes, fks, visible, growth, advice=advice)
