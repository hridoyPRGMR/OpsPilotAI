"""PostgreSQL schema introspection: information_schema for structure, pg_stats for value hints."""

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.contracts import ColumnInfo, Relationship, TableInfo
from opspilot_ai_engine.dialects.postgres.legacy import ENGINE_TABLES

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



async def extract_value_hints(
    pool: AsyncConnectionPool, schema: str, max_values: int
) -> list[tuple[str, str, list[str], list[float]]]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(_STATS_SQL, {"schema": schema, "max_values": max_values})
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
