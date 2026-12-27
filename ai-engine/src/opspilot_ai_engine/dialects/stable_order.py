"""Pages of a grouped ranking must not overlap: rows with an equal measure need one fixed order.

Asking the model for this made it change queries that must keep their ties, so it is done here instead.
"""

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

# The row limit that ends a query: LIMIT / OFFSET, or OFFSET ... FETCH. "WITH TIES" does not match, on purpose.
_PAGE = re.compile(
    r"\s+(?:LIMIT\s+\d+(?:\s+OFFSET\s+\d+)?|OFFSET\s+\d+(?:\s+ROWS?)?(?:\s+LIMIT\s+\d+|\s+FETCH\s+(?:FIRST|NEXT)\s+\d+\s+ROWS?\s+ONLY)?"
    r"|FETCH\s+(?:FIRST|NEXT)\s+\d+\s+ROWS?\s+ONLY)\s*;?\s*$",
    re.IGNORECASE,
)


# FETCH FIRST n ROWS WITH TIES for n above 1, at the end of a query.
_TOP_WITH_TIES = re.compile(r"(FETCH\s+(?:FIRST|NEXT)\s+(?!1\s)\d+\s+ROWS?\s+)WITH\s+TIES(\s*;?\s*)$", re.IGNORECASE)


def stable_order(sql: str, dialect: str | None) -> str:
    """``sql`` with its GROUP BY keys added to the end of ORDER BY, when it is a limited, ordered, grouped query.

    The keys are unique per result row, so the order becomes total. Anything else is returned unchanged. A "top 50"
    written WITH TIES becomes exactly 50: ties are for "which has the most", and more rows than asked would be shown
    again on the next page.
    """
    exact = _TOP_WITH_TIES.sub(r"\1ONLY\2", sql)
    if exact != sql:
        ordered = stable_order(exact, dialect)
        return ordered if ordered != exact else sql  # not a grouped ranking: keep what the model wrote
    page = _PAGE.search(sql)
    if dialect is None or page is None:
        return sql
    try:
        query = sqlglot.parse_one(sql, read=dialect)
    except SqlglotError:
        return sql
    order, group = query.args.get("order"), query.args.get("group")
    if not isinstance(query, exp.Select) or order is None or group is None or not group.expressions:
        return sql  # also ROLLUP, CUBE and grouping sets, which are not in ``expressions``
    used = {o.this.sql(dialect=dialect) for o in order.expressions}
    keys = [k for k in (e.sql(dialect=dialect) for e in group.expressions) if k not in used]
    return f"{sql[:page.start()]}, {', '.join(keys)}{sql[page.start():]}" if keys else sql
