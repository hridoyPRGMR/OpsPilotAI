"""Database health analysis: what a DBA would check first, done by code, not by a language model.

The questions it answers ("which tables need an index?", "what is slow or bloated?") are about the
database itself, so the engine reads PostgreSQL's own statistics with a handful of fixed, read-only
catalog queries. No language model is involved and no row of user data is read: only sizes, counts
and index definitions. Findings are advice (text and suggested statements); nothing is ever executed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from opspilot_ai_engine.schema_catalog import ENGINE_TABLES

BIG_TABLE_ROWS = 10_000          # below this a full scan is cheap and an index is rarely worth it
SEQ_SCAN_MIN = 100               # ignore tables that were hardly ever read
UNUSED_INDEX_MIN_BYTES = 1 << 20  # 1 MB: tiny unused indexes are not worth mentioning
DEAD_ROWS_MIN = 1_000
DEAD_RATIO = 0.20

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


@dataclass(frozen=True)
class Finding:
    severity: str  # high | medium | low | info
    table: str | None
    title: str
    detail: str
    suggestion: str | None = None


@dataclass
class HealthReport:
    summary: str
    findings: list[Finding] = field(default_factory=list)
    tables: list[dict[str, Any]] = field(default_factory=list)


def _mb(size_bytes: int) -> float:
    return round(size_bytes / (1 << 20), 2)


def build_report(
    tables: list[dict[str, Any]],
    indexes: list[dict[str, Any]],
    unindexed_fks: list[dict[str, Any]],
    visible: frozenset[str] | None,
    growth: float = 1.0,
) -> HealthReport:
    """Pure function over catalog rows, so every rule is testable without a database.

    ``growth`` > 1 answers "is it ready for N times more data?": every table also shows its projected rows and size.
    """

    def shown(name: str) -> bool:
        return visible is None or name in visible

    tables = [t for t in tables if shown(t["table_name"])]
    by_name = {t["table_name"]: t for t in tables}
    findings: list[Finding] = []

    for fk in unindexed_fks:
        table = fk["table_name"]
        if table not in by_name:
            continue
        rows = by_name[table]["live_rows"]
        findings.append(
            Finding(
                "high" if rows >= BIG_TABLE_ROWS else "low",
                table,
                f'"{table}"."{fk["column_name"]}" has no index',
                f'Joins to "{fk["references_table"]}", and deletes there, have to read all {rows:,} rows '
                f'of "{table}" to find the matches.',
                f'CREATE INDEX ON "{table}" ("{fk["column_name"]}");',
            )
        )

    for t in tables:
        name, live, dead = t["table_name"], t["live_rows"], t["dead_rows"]
        if live >= BIG_TABLE_ROWS and t["seq_scans"] >= SEQ_SCAN_MIN and t["seq_scans"] > 5 * t["idx_scans"]:
            findings.append(
                Finding(
                    "medium",
                    name,
                    f'"{name}" is mostly read by full scans',
                    f'{t["seq_scans"]:,} full-table scans against {t["idx_scans"]:,} index scans on {live:,} rows.',
                    "Find the columns your queries filter or join on and index them.",
                )
            )
        if dead >= DEAD_ROWS_MIN and dead / max(live + dead, 1) >= DEAD_RATIO:
            findings.append(
                Finding(
                    "medium",
                    name,
                    f'"{name}" carries {dead / (live + dead):.0%} dead rows',
                    f"{dead:,} dead rows next to {live:,} live ones waste space and slow scans.",
                    f'VACUUM (ANALYZE) "{name}";',
                )
            )

    primary = {i["table_name"] for i in indexes if i["is_primary"]}
    for t in tables:
        if t["table_name"] not in primary:
            findings.append(
                Finding(
                    "medium",
                    t["table_name"],
                    f'"{t["table_name"]}" has no primary key',
                    "Without one, rows cannot be addressed reliably and many tools and replicas struggle.",
                    None,
                )
            )

    for i in indexes:
        if (
            shown(i["table_name"])
            and not i["is_primary"]
            and not i["is_unique"]
            and i["scans"] == 0
            and i["bytes"] >= UNUSED_INDEX_MIN_BYTES
        ):
            findings.append(
                Finding(
                    "low",
                    i["table_name"],
                    f'Index "{i["index_name"]}" was never used',
                    f"{_mb(i['bytes'])} MB kept up to date on every write, with no reads since statistics were last reset.",
                    "Check it is not needed for rare reports before dropping it.",
                )
            )

    if tables and sum(t["seq_scans"] + t["idx_scans"] for t in tables) == 0:
        findings.append(
            Finding(
                "info",
                None,
                "Usage statistics are empty",
                "The database has not recorded any reads yet (new or just reset), so scan-based checks "
                "had nothing to go on. Run the application for a while and ask again.",
            )
        )

    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: (order[f.severity], f.table or ""))
    rows = [
        {
            "table": t["table_name"],
            "size_mb": _mb(t["total_bytes"]),
            "rows": t["live_rows"],
            **(
                {
                    f"size_mb_at_{growth:g}x": round(_mb(t["total_bytes"]) * growth, 1),
                    f"rows_at_{growth:g}x": int(t["live_rows"] * growth),
                }
                if growth > 1
                else {}
            ),
            "dead_rows": t["dead_rows"],
            "full_scans": t["seq_scans"],
            "index_scans": t["idx_scans"],
        }
        for t in sorted(tables, key=lambda t: -t["total_bytes"])
    ]
    counts = {s: sum(1 for f in findings if f.severity == s) for s in order}
    if tables and growth > 1:
        big = rows[0]
        over_gb = [r["table"] for r in rows if r["size_mb"] * growth >= 1024]
        scanned = [
            t["table_name"] for t in tables
            if t["live_rows"] >= BIG_TABLE_ROWS and t["seq_scans"] >= SEQ_SCAN_MIN and t["seq_scans"] > 5 * t["idx_scans"]
        ]
        problems = counts["high"] + counts["medium"] + counts["low"]
        summary = (
            f"At {growth:g}x the data, {big['table']} would grow from {big['size_mb']:,} MB and {big['rows']:,} rows to about "
            f"{big['size_mb'] * growth:,.0f} MB and {int(big['rows'] * growth):,} rows."
            + (f" {len(over_gb)} table{'s' if len(over_gb) != 1 else ''} would pass 1 GB ({', '.join(over_gb[:4])})." if over_gb else " No table would pass 1 GB.")
            + (f" Mostly full-scanned today, so each scan would read {growth:g}x more: {', '.join(scanned[:4])}." if scanned else "")
            + (
                f" {problems} problem{'s' if problems != 1 else ''} found today would get worse; see the findings."
                if problems
                else " No indexing, dead-row or key problem found today that the growth would make worse."
            )
            + " This is a projection from current sizes and statistics, not a load test: index depth, memory and "
            "query shapes decide the real result."
        )
        return HealthReport(summary, findings, rows)
    if not tables:
        summary = "No tables to check."
    elif not (counts["high"] or counts["medium"] or counts["low"]):
        summary = (
            f"Checked {len(tables)} tables and found no problems in: foreign-key indexes, full-table scans, dead rows, "
            "unused indexes and primary keys. That is a general check only: to know whether a particular search is fast, "
            'run it and then ask "is this search optimized?" and I will read its execution plan.'
        )
    else:
        parts = [f"{counts[s]} {s}" for s in ("high", "medium", "low") if counts[s]]
        biggest = rows[0]
        summary = (
            f"Checked {len(tables)} tables and found {', '.join(parts)} "
            f"issue{'s' if sum(counts[s] for s in ('high', 'medium', 'low')) != 1 else ''}. "
            f"Largest table: {biggest['table']} ({biggest['size_mb']:,} MB, {biggest['rows']:,} rows)."
        )
    return HealthReport(summary, findings, rows)


# ── how one particular query will run (its execution plan) ───────────────────

_NODE_SCANS = ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan")
_QUOTED = None


def _filter_columns(text: str | None) -> list[str]:
    import re

    if not text:
        return []
    quoted = re.findall(r'"([A-Za-z_][\w]*)"', text)
    return list(dict.fromkeys(quoted or re.findall(r"\(?\(?([a-z_][a-z0-9_]*)\)?(?:::\w+)? (?:=|<|>|<=|>=|~~|<>) ", text)))


def _walk(node: dict[str, Any]):
    yield node
    for child in node.get("Plans", []) or []:
        yield from _walk(child)


def analyze_plan(
    plan: dict[str, Any], table_rows: dict[str, int], visible: frozenset[str] | None
) -> HealthReport:
    """Reads an EXPLAIN (FORMAT JSON) plan (estimates only: the query is NOT executed) and says, in plain words,
    whether it will read far more than it returns and which index would change that."""
    nodes = list(_walk(plan))
    # A bitmap scan names its index on a child node, so read the names from every node.
    index_uses = list(dict.fromkeys(f'"{n["Index Name"]}"' for n in nodes if n.get("Index Name")))
    findings: list[Finding] = []
    steps: list[dict[str, Any]] = []
    for node in nodes:
        kind, rel = node.get("Node Type", ""), node.get("Relation Name")
        if kind in _NODE_SCANS and rel and (visible is None or rel in visible):
            total = table_rows.get(rel, 0)
            est = int(node.get("Plan Rows", 0))
            steps.append({"step": f"{kind} on {rel}", "method": kind, "cost": round(float(node.get("Total Cost", 0)), 1),
                          "estimated_rows": est, "table_rows": total, "table": rel})
            if kind != "Seq Scan":
                continue
            columns = _filter_columns(node.get("Filter"))
            if node.get("Filter") and total >= BIG_TABLE_ROWS and est <= max(total * 0.1, 1):
                findings.append(
                    Finding(
                        "high" if total >= 100_000 else "medium",
                        rel,
                        f'"{rel}" is read in full to find about {est:,} rows',
                        f"The filter {node['Filter']} cannot use an index, so all ~{total:,} rows are read every time.",
                        f'CREATE INDEX ON "{rel}" ({", ".join(chr(34) + c + chr(34) for c in columns)});'
                        if columns else "Index the columns this filter tests.",
                    )
                )
            elif not node.get("Filter") and total >= 100_000:
                findings.append(
                    Finding(
                        "low", rel, f'"{rel}" is read completely',
                        f"All ~{total:,} rows are read because the query has no filter on it. Fine for a full report; "
                        "for a lookup, add a filter or a LIMIT.",
                    )
                )
    for node in nodes:
        if node.get("Node Type") == "Nested Loop" and len(node.get("Plans", [])) == 2:
            outer, inner = node["Plans"]
            if (
                inner.get("Node Type") == "Seq Scan"
                and table_rows.get(inner.get("Relation Name"), 0) >= BIG_TABLE_ROWS
                and int(outer.get("Plan Rows", 0)) >= 100
            ):
                rel = inner["Relation Name"]
                findings.append(
                    Finding(
                        "high", rel, f'"{rel}" is scanned again for every row of the outer side',
                        f"About {int(outer.get('Plan Rows', 0)):,} repeats of a full read of ~{table_rows[rel]:,} rows.",
                        "Index the column this join matches on.",
                    )
                )
    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: (order[f.severity], f.table or ""))
    cost = round(float(plan.get("Total Cost", 0)), 1)
    bad = [f for f in findings if f.severity in ("high", "medium")]
    if not steps:
        summary = "The query does not read any table, so there is nothing to optimize."
    elif bad:
        summary = (
            f"This query has {len(bad)} performance problem{'s' if len(bad) != 1 else ''}: "
            f"it reads far more rows than it returns. Estimated cost {cost:,}."
        )
    else:
        using = f" Index used: {', '.join(index_uses[:3])}." if index_uses else ""
        top = max(steps, key=lambda r: r["cost"])
        what = (
            f'reading all ~{top["table_rows"]:,} rows of "{top["table"]}"'
            if top["method"] == "Seq Scan"
            else f'an index lookup in "{top["table"]}"'
        )
        advice = (
            " For a report that scans most of a table a full read is normal, but if it runs often on a big table, "
            "check whether an index or a precomputed summary would help."
            if top["method"] == "Seq Scan"
            else ""
        )
        summary = (
            f"This query's plan shows no clear problem. Its biggest step is {what} "
            f"(expecting ~{top['estimated_rows']:,} rows back).{using} Estimated cost {cost:,}.{advice} "
            "(Estimates from the planner's statistics: the query was not run again.)"
        )
    return HealthReport(summary, findings, sorted(steps, key=lambda r: -r["cost"]))


async def explain_query(
    pool: AsyncConnectionPool, schema: str, sql: str, visible: frozenset[str] | None
) -> HealthReport:
    """sql must already have passed the engine's guard. EXPLAIN without ANALYZE plans the query but never runs it."""
    import json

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
    return analyze_plan(plan, rows, visible)


async def database_health(
    pool: AsyncConnectionPool, schema: str, visible: frozenset[str] | None, growth: float = 1.0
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
    return build_report(tables, indexes, fks, visible, growth)
