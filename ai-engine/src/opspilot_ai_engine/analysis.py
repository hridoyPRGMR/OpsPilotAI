"""Database health analysis: what a DBA would check first, done by code, not by a language model.

The questions it answers ("which tables need an index?", "what is slow or bloated?") are about the
database itself, so the engine reads the database's own statistics (each dialect has its handful of fixed,
read-only catalog queries) and this module turns those facts into findings, the same way for every database. No language model is involved and no row of user data is read: only sizes, counts
and index definitions. Findings are advice (text and suggested statements); nothing is ever executed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from opspilot_ai_engine.dialects.base import Advice

BIG_TABLE_ROWS = 10_000          # below this a full scan is cheap and an index is rarely worth it
SEQ_SCAN_MIN = 100               # ignore tables that were hardly ever read
UNUSED_INDEX_MIN_BYTES = 1 << 20  # 1 MB: tiny unused indexes are not worth mentioning
DEAD_ROWS_MIN = 1_000
DEAD_RATIO = 0.20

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
    *,
    advice: Advice,
    usage_stats: bool = True,
) -> HealthReport:
    """Pure function over catalog rows, so every rule is testable without a database.

    ``usage_stats`` is False for a database that keeps no scan or dead-row counters (a file database): those checks are
    then not run, and the report says only what was checked.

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
                advice.create_index(table, [fk["column_name"]]),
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
        if dead >= DEAD_ROWS_MIN and advice.reclaim_space(name) and dead / max(live + dead, 1) >= DEAD_RATIO:
            findings.append(
                Finding(
                    "medium",
                    name,
                    f'"{name}" carries {dead / (live + dead):.0%} dead rows',
                    f"{dead:,} dead rows next to {live:,} live ones waste space and slow scans.",
                    advice.reclaim_space(name),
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

    if usage_stats and tables and sum(t["seq_scans"] + t["idx_scans"] for t in tables) == 0:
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
            **(
                {"dead_rows": t["dead_rows"], "full_scans": t["seq_scans"], "index_scans": t["idx_scans"]}
                if usage_stats
                else {}
            ),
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
            f"Checked {len(tables)} tables and found no problems in: "
            + ("foreign-key indexes, full-table scans, dead rows, unused indexes and primary keys" if usage_stats
               else "foreign-key indexes and primary keys")
            + ". That is a general check only: to know whether a particular search is fast, "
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
