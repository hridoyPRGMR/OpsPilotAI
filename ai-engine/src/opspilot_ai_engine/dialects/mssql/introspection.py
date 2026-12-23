"""SQL Server schema introspection from the ``sys`` catalog (names, keys, descriptions) and the row counts it keeps. A login that
can only read sees metadata for the objects it may select from, which is what the assistant should see."""

from opspilot_ai_engine.contracts import ColumnInfo, TableInfo

# Small tables only: reading a big table for its distinct values is not worth a slow first question.
STAT_ROW_LIMIT = 200_000

TABLES_SQL = """
SELECT t.name AS table_name, CAST(tp.value AS NVARCHAR(MAX)) AS table_comment,
       c.name AS column_name, ty.name AS data_type, c.is_nullable AS is_nullable,
       CASE WHEN EXISTS (SELECT 1 FROM sys.index_columns ic JOIN sys.indexes i
                           ON i.object_id = ic.object_id AND i.index_id = ic.index_id
                          WHERE i.is_primary_key = 1 AND ic.object_id = c.object_id AND ic.column_id = c.column_id)
            THEN 1 ELSE 0 END AS is_primary_key,
       CASE WHEN EXISTS (SELECT 1 FROM sys.foreign_key_columns fk
                          WHERE fk.parent_object_id = c.object_id AND fk.parent_column_id = c.column_id)
            THEN 1 ELSE 0 END AS is_foreign_key,
       CAST(cp.value AS NVARCHAR(MAX)) AS column_comment
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
LEFT JOIN sys.columns c ON c.object_id = t.object_id
LEFT JOIN sys.types ty ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.extended_properties tp ON tp.class = 1 AND tp.major_id = t.object_id AND tp.minor_id = 0 AND tp.name = 'MS_Description'
LEFT JOIN sys.extended_properties cp ON cp.class = 1 AND cp.major_id = c.object_id AND cp.minor_id = c.column_id AND cp.name = 'MS_Description'
WHERE s.name = %s AND t.is_ms_shipped = 0 AND t.temporal_type <> 1
ORDER BY t.name, c.column_id
"""

RELATIONSHIPS_SQL = """
SELECT pt.name AS from_table, pc.name AS from_column, rt.name AS to_table, rc.name AS to_column
FROM sys.foreign_key_columns fkc
JOIN sys.tables pt ON pt.object_id = fkc.parent_object_id
JOIN sys.schemas ps ON ps.schema_id = pt.schema_id
JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id
JOIN sys.tables rt ON rt.object_id = fkc.referenced_object_id
JOIN sys.schemas rs ON rs.schema_id = rt.schema_id
JOIN sys.columns rc ON rc.object_id = fkc.referenced_object_id AND rc.column_id = fkc.referenced_column_id
WHERE ps.name = %s AND rs.name = %s
ORDER BY pt.name, fkc.constraint_object_id, fkc.constraint_column_id
"""

ROW_COUNTS_SQL = """
SELECT t.name AS table_name, SUM(p.rows) AS table_rows
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
JOIN sys.partitions p ON p.object_id = t.object_id AND p.index_id IN (0, 1)
WHERE s.name = %s AND t.is_ms_shipped = 0
GROUP BY t.name
"""


def quote(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def tables_from_rows(rows: list[dict]) -> list[TableInfo]:
    tables: dict[str, TableInfo] = {}
    for row in rows:
        table = tables.get(row["table_name"])
        if table is None:
            table = TableInfo(table_name=row["table_name"], description=row["table_comment"] or None)
            tables[row["table_name"]] = table
        if row["column_name"] is not None:
            table.columns.append(
                ColumnInfo(
                    name=row["column_name"],
                    data_type=str(row["data_type"]).lower(),
                    is_nullable=bool(row["is_nullable"]),
                    is_primary_key=bool(row["is_primary_key"]),
                    is_foreign_key=bool(row["is_foreign_key"]),
                    description=row["column_comment"] or None,
                )
            )
    return list(tables.values())
