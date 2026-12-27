"""PostgreSQL's execution plans (EXPLAIN FORMAT JSON) turned into plain-words findings."""

import re
from collections.abc import Callable, Sequence
from typing import Any

from opspilot_ai_engine.analysis import BIG_TABLE_ROWS, Finding, HealthReport

_NODE_SCANS = ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan")


# A column inside a function or a date cast, as PostgreSQL prints it in a plan's filter. An ordinary index on the
# column cannot serve such a condition, so suggesting one would send the user to build an index that changes nothing.
_COLUMN = r'\(?"?([A-Za-z_]\w*)"?\)?(?:::text)?'
_WRAPPED = re.compile(
    rf"(?:EXTRACT\(\w+ FROM {_COLUMN}\)"
    rf"|\b(?:date_trunc|date_part)\('[^']*'::text, {_COLUMN}\)"
    rf"|\b(?:date|lower|upper|btrim|to_char)\({_COLUMN}(?:, '[^']*'::text)?\)"
    r'|\("?([A-Za-z_]\w*)"?\)::date\b)'
)


def _split_filter(text: str | None) -> tuple[list[str], str]:
    """(columns an ordinary index could serve, the first column wrapped in a function or "")."""
    wrapped = [next(g for g in m.groups() if g) for m in _WRAPPED.finditer(text or "")]
    return _filter_columns(_WRAPPED.sub("?", text or "")), wrapped[0] if wrapped else ""


def _filter_columns(text: str | None) -> list[str]:
    if not text:
        return []
    quoted = re.findall(r'"([A-Za-z_][\w]*)"', text)
    return list(dict.fromkeys(quoted or re.findall(r"\(?\(?([a-z_][a-z0-9_]*)\)?(?:::\w+)? (?:=|<|>|<=|>=|~~|<>) ", text)))


def _walk(node: dict[str, Any]):
    yield node
    for child in node.get("Plans", []) or []:
        yield from _walk(child)


def analyze_plan(
    plan: dict[str, Any],
    table_rows: dict[str, int],
    visible: frozenset[str] | None,
    create_index: Callable[[str, Sequence[str]], str],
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
            columns, wrapped = _split_filter(node.get("Filter"))
            if node.get("Filter") and total >= BIG_TABLE_ROWS and est <= max(total * 0.1, 1):
                reason = f"The filter {node['Filter']} cannot use an index, so all ~{total:,} rows are read every time."
                if wrapped:
                    reason += (
                        f' It applies a function to "{wrapped}", so an ordinary index on that column does not help, '
                        "even if one already exists."
                    )
                if columns:
                    suggestion = create_index(rel, columns)
                elif wrapped:
                    suggestion = (
                        f'Compare "{wrapped}" itself, without a function: for a year or month use a range '
                        "(from its first day, to before the next one), then ask the question again."
                    )
                else:
                    suggestion = "Index the columns this filter tests."
                findings.append(
                    Finding(
                        "high" if total >= 100_000 else "medium",
                        rel,
                        f'"{rel}" is read in full to find about {est:,} rows',
                        reason,
                        suggestion,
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
