"""MySQL schema introspection: information_schema for structure, enum members and (when present) histograms for value
hints. In MySQL a "schema" and a "database" are the same thing, so ``schema`` here is the database name."""

import json
from typing import Any

from opspilot_ai_engine.contracts import ColumnInfo, TableInfo

# A column that has no histogram is only scanned for its distinct values in tables smaller than this (estimated rows).
STAT_ROW_LIMIT = 200_000

TABLES_SQL = """
SELECT t.TABLE_NAME AS table_name, t.TABLE_COMMENT AS table_comment,
       c.COLUMN_NAME AS column_name, c.DATA_TYPE AS data_type, c.COLUMN_TYPE AS column_type,
       c.IS_NULLABLE AS is_nullable, c.COLUMN_KEY AS column_key, c.COLUMN_COMMENT AS column_comment,
       EXISTS (SELECT 1 FROM information_schema.KEY_COLUMN_USAGE k
                WHERE k.TABLE_SCHEMA = c.TABLE_SCHEMA AND k.TABLE_NAME = c.TABLE_NAME
                  AND k.COLUMN_NAME = c.COLUMN_NAME AND k.REFERENCED_TABLE_NAME IS NOT NULL) AS is_foreign_key
FROM information_schema.TABLES t
LEFT JOIN information_schema.COLUMNS c ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
WHERE t.TABLE_SCHEMA = %s AND t.TABLE_TYPE = 'BASE TABLE'
ORDER BY t.TABLE_NAME, c.ORDINAL_POSITION
"""

RELATIONSHIPS_SQL = """
SELECT TABLE_NAME AS from_table, COLUMN_NAME AS from_column,
       REFERENCED_TABLE_NAME AS to_table, REFERENCED_COLUMN_NAME AS to_column
FROM information_schema.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL
ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION
"""

ROW_ESTIMATES_SQL = """
SELECT TABLE_NAME AS table_name, COALESCE(TABLE_ROWS, 0) AS table_rows
FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
"""

HISTOGRAMS_SQL = """
SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name, HISTOGRAM AS histogram
FROM information_schema.COLUMN_STATISTICS WHERE SCHEMA_NAME = %s
"""


def quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def tables_from_rows(rows: list[dict[str, Any]]) -> list[TableInfo]:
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
                    is_nullable=row["is_nullable"] == "YES",
                    is_primary_key=row["column_key"] == "PRI",
                    is_foreign_key=bool(row["is_foreign_key"]),
                    description=row["column_comment"] or None,
                )
            )
    return list(tables.values())


def enum_members(column_type: str) -> list[str]:
    """``enum('Paid','Cancelled')`` -> ``['Paid', 'Cancelled']`` (the schema itself says what the column may hold)."""
    text = column_type.strip()
    if not text.lower().startswith(("enum(", "set(")):
        return []
    body = text[text.index("(") + 1 : text.rindex(")")]
    members: list[str] = []
    i = 0
    while i < len(body):
        if body[i] != "'":
            i += 1
            continue
        i += 1
        current: list[str] = []
        while i < len(body):
            if body[i] == "'":
                if body[i + 1 : i + 2] == "'":
                    current.append("'")
                    i += 2
                    continue
                i += 1
                break
            current.append(body[i])
            i += 1
        members.append("".join(current))
    return members


def histogram_values(histogram: Any, max_values: int) -> tuple[list[str], list[float]] | None:
    """Values and shares from a MySQL *singleton* histogram (one bucket per distinct value); None for an equi-height one."""
    data = json.loads(histogram) if isinstance(histogram, (str, bytes)) else histogram
    if not isinstance(data, dict) or data.get("histogram-type") != "singleton":
        return None
    buckets = data.get("buckets") or []
    if not buckets or len(buckets) > max_values:
        return None
    values = [str(b[0]) for b in buckets]
    # singleton buckets hold the cumulative frequency; the share of each value is the step between neighbours
    shares, previous = [], 0.0
    for bucket in buckets:
        shares.append(float(bucket[1]) - previous)
        previous = float(bucket[1])
    pairs = sorted(zip(values, shares, strict=True), key=lambda p: -p[1])
    return [v for v, _ in pairs], [s for _, s in pairs]
