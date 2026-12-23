"""What SQL Server can say about itself without special rights: sizes and indexes from the catalog, and a query's plan from
``SET SHOWPLAN_XML ON`` (estimates only: the query is not executed; it needs the SHOWPLAN permission). Scan counters live in
views that need VIEW DATABASE STATE, which a read-only login does not have, so those checks are not made."""

import xml.etree.ElementTree as ET
from typing import Any

import sqlglot
from sqlglot import exp

from opspilot_ai_engine.analysis import BIG_TABLE_ROWS, Advice, Finding, HealthReport, build_report

TABLE_FACTS_SQL = """
SELECT t.name AS table_name, SUM(CASE WHEN p.index_id IN (0, 1) THEN p.rows ELSE 0 END) AS live_rows,
       (SELECT COALESCE(SUM(a.used_pages), 0) * 8192 FROM sys.partitions pp
          JOIN sys.allocation_units a ON a.container_id = pp.partition_id
         WHERE pp.object_id = t.object_id) AS total_bytes
FROM sys.tables t
JOIN sys.schemas s ON s.schema_id = t.schema_id
JOIN sys.partitions p ON p.object_id = t.object_id
WHERE s.name = %s AND t.is_ms_shipped = 0
GROUP BY t.name, t.object_id
"""

INDEX_FACTS_SQL = """
SELECT t.name AS table_name, COALESCE(i.name, '(heap)') AS index_name, i.is_unique AS is_unique,
       i.is_primary_key AS is_primary,
       (SELECT TOP 1 c.name FROM sys.index_columns ic JOIN sys.columns c
          ON c.object_id = ic.object_id AND c.column_id = ic.column_id
         WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.key_ordinal = 1) AS first_column
FROM sys.indexes i
JOIN sys.tables t ON t.object_id = i.object_id
JOIN sys.schemas s ON s.schema_id = t.schema_id
WHERE s.name = %s AND t.is_ms_shipped = 0 AND i.type > 0
"""

FOREIGN_KEYS_SQL = """
SELECT pt.name AS table_name, pc.name AS column_name, rt.name AS references_table
FROM sys.foreign_key_columns fkc
JOIN sys.tables pt ON pt.object_id = fkc.parent_object_id
JOIN sys.schemas ps ON ps.schema_id = pt.schema_id
JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id
JOIN sys.tables rt ON rt.object_id = fkc.referenced_object_id
WHERE ps.name = %s
"""


def facts(
    table_rows: list[dict[str, Any]], index_rows: list[dict[str, Any]], fk_rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    tables = [
        {"table_name": r["table_name"], "live_rows": int(r["live_rows"] or 0), "dead_rows": 0, "seq_scans": 0,
         "idx_scans": 0, "total_bytes": int(r["total_bytes"] or 0)}
        for r in table_rows
    ]
    indexes: list[dict[str, Any]] = []
    first_columns: dict[str, set[str]] = {}
    for r in index_rows:
        primary = bool(r["is_primary"])
        indexes.append({"table_name": r["table_name"], "index_name": "(primary key)" if primary else r["index_name"],
                        "is_unique": bool(r["is_unique"]), "is_primary": primary, "scans": 0, "bytes": 0})
        if r["first_column"]:
            first_columns.setdefault(r["table_name"], set()).add(str(r["first_column"]).lower())
    unindexed = [
        {"table_name": r["table_name"], "column_name": r["column_name"], "references_table": r["references_table"]}
        for r in fk_rows
        if r["column_name"].lower() not in first_columns.get(r["table_name"], set())
    ]
    return tables, indexes, unindexed


def database_health(
    table_rows: list[dict[str, Any]], index_rows: list[dict[str, Any]], fk_rows: list[dict[str, Any]],
    visible: frozenset[str] | None, advice: Advice, growth: float = 1.0,
) -> HealthReport:
    tables, indexes, unindexed = facts(table_rows, index_rows, fk_rows)
    return build_report(tables, indexes, unindexed, visible, growth, advice=advice, usage_stats=False)


# ── how one particular query will run ────────────────────────────────────────

_NS = {"p": "http://schemas.microsoft.com/sqlserver/2004/07/showplan"}
_SCANS = {"Table Scan", "Clustered Index Scan", "Index Scan", "Columnstore Index Scan"}
_SEEKS = {"Index Seek", "Clustered Index Seek", "Key Lookup", "RID Lookup", "Clustered Index Seek (Clustered)"}


def filter_columns(sql: str, columns_by_table: dict[str, set[str]]) -> dict[str, list[str]]:
    """Per table, the columns the query compares or joins on: the ones an index would help."""
    try:
        tree = sqlglot.parse_one(sql, read="tsql")
    except sqlglot.errors.SqlglotError:
        return {}
    used: list[str] = []
    for place in (*tree.find_all(exp.Where), *tree.find_all(exp.Join)):
        for column in place.find_all(exp.Column):
            if column.name not in used:
                used.append(column.name)
    return {t: [c for c in used if c.lower() in cols] for t, cols in columns_by_table.items()}


def _name(bracketed: str | None) -> str:
    return (bracketed or "").strip("[]")


def explain_plan(
    plan_xml: str, row_counts: dict[str, int], visible: frozenset[str] | None, advice: Advice,
    filters: dict[str, list[str]],
) -> HealthReport:
    root = ET.fromstring(plan_xml)
    steps: list[dict[str, Any]] = []
    findings: list[Finding] = []
    indexes: list[str] = []
    scanned: list[str] = []
    for op in root.iter(f"{{{_NS['p']}}}RelOp"):
        physical = op.get("PhysicalOp") or ""
        if physical not in _SCANS and physical not in _SEEKS:
            continue
        obj = op.find(".//p:Object", _NS)
        name = _name(obj.get("Table")) if obj is not None else ""
        table = next((n for n in row_counts if n.lower() == name.lower()), None)
        if table is None or (visible is not None and table not in visible):
            continue
        method = "SCAN" if physical in _SCANS else "SEARCH"
        if method == "SEARCH" and obj is not None and obj.get("Index"):
            indexes.append(f"[{_name(obj.get('Index'))}]")
        steps.append({"step": f"{method} {table}", "method": method, "cost": float(op.get("EstimatedTotalSubtreeCost") or 0),
                      "estimated_rows": int(float(op.get("EstimateRows") or 0)),
                      "table_rows": row_counts[table], "table": table})
        if method == "SCAN":
            scanned.append(table)
    first_scan = scanned[0] if scanned else None
    for table in dict.fromkeys(scanned):
        total = row_counts[table]
        if total < BIG_TABLE_ROWS:
            continue
        cols = filters.get(table, [])
        repeated = scanned.count(table) > 1 or table != first_scan
        findings.append(
            Finding(
                "high" if total >= 100_000 and (cols or repeated) else "medium",
                table,
                f"[{table}] is read in full ({total:,} rows)",
                ("It is scanned once for every row of the other side of the join. " if repeated and table != first_scan else "")
                + "No index serves this part of the query, so every row is read each time it runs.",
                advice.create_index(table, cols) if cols else "Index the columns this query filters or joins on.",
            )
        )
    bad = [f for f in findings if f.severity in ("high", "medium")]
    if not steps:
        summary = "The query does not read any table, so there is nothing to optimize."
    elif bad:
        summary = (
            f"This query has {len(bad)} performance problem{'s' if len(bad) != 1 else ''}: it reads whole tables where "
            "an index could find the rows."
        )
    else:
        using = f" Index used: {', '.join(dict.fromkeys(indexes))}." if indexes else ""
        summary = (
            f"This query's plan shows no clear problem: {len(steps)} step{'s' if len(steps) != 1 else ''}, "
            f"none of them reads a big table in full.{using} (Row counts are SQL Server's estimates. The query was not run.)"
        )
    return HealthReport(summary, findings, steps)


NEEDS_SHOWPLAN = (
    "SQL Server only describes a query plan to a login that has the SHOWPLAN permission, and this login does not. "
    "Grant it with GRANT SHOWPLAN TO <login user>; (it does not allow reading or writing any data)."
)
