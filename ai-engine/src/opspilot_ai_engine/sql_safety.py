"""Read-only SQL guard for LLM output, built on PostgreSQL's own parser (libpg_query via pglast).

This is the engine's first line of defence: unsafe drafts are rejected, and the reason is fed
back to the model so it can correct itself, before the SQL leaves the service. The .NET
gateway validates again and executes inside a READ ONLY transaction (optionally under a
least-privilege role), so this check is never the only barrier.

What the guard proves about a query, structurally (no keyword guessing, so a value such as
``WHERE status = 'delete'`` is fine):

* exactly one statement, and it is a plain SELECT (no DML anywhere, including in CTEs, no
  ``SELECT INTO``, no ``FOR UPDATE``);
* it only calls functions that are safe: file, large-object, dblink, advisory-lock, sleep and
  query-as-string functions (``query_to_xml``, ``database_to_xml`` ...) are refused;
* with a :class:`SqlPolicy`: it only reads tables the caller may see (system catalogs are never
  visible), and protected (PII) columns are masked or refused.
"""

import fnmatch
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream

MASK = "***"

_FENCE = re.compile(r"^```(?:sql)?\s*|\s*```$", flags=re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")


class UnsafeSqlError(ValueError):
    """The SQL is not allowed (or not valid). The message is shown to the model for correction."""


# ── Function policy ───────────────────────────────────────────────────────────

# Functions that read the server's files, run SQL given as a string (bypassing every check
# here), change session settings, hold locks, sleep, or dump whole tables or databases.
_DENIED_FUNCTIONS = frozenset(
    {
        "set_config",
        "current_setting",
        "nextval",
        "currval",
        "setval",
        "lastval",
        "ts_stat",
        "inet_server_addr",
        "inet_server_port",
        "inet_client_addr",
        "inet_client_port",
        "version_info",
        "loread",
        "lowrite",
        "lo_import",
        "lo_export",
        "lo_get",
        "lo_put",
        "lo_open",
        "lo_creat",
        "lo_create",
        "lo_unlink",
        "dblink",
    }
)
_DENIED_PREFIXES = (
    "lo_",
    "dblink",
    "query_to_",
    "table_to_",
    "cursor_to_",
    "schema_to_",
    "database_to_",
    "xmlforest_sql",
)
# Harmless built-ins that happen to start with pg_. Every other pg_* function (pg_read_file,
# pg_ls_dir, pg_sleep, pg_terminate_backend, pg_advisory_lock, pg_reload_conf ...) is refused.
_SAFE_PG_FUNCTIONS = frozenset(
    {
        "pg_typeof",
        "pg_size_pretty",
        "pg_size_bytes",
        "pg_column_size",
        "pg_relation_size",
        "pg_total_relation_size",
        "pg_table_size",
        "pg_indexes_size",
        "pg_database_size",
        "pg_input_is_valid",
        "pg_collation_for",
        "pg_client_encoding",
    }
)


def denied_function(name: str) -> bool:
    """True if a function (bare name, any schema) may not be called from generated SQL."""
    lowered = name.lower()
    if lowered in _DENIED_FUNCTIONS or lowered.startswith(_DENIED_PREFIXES):
        return True
    return lowered.startswith("pg_") and lowered not in _SAFE_PG_FUNCTIONS


# ── Policy ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SqlPolicy:
    """What the caller may see. ``tables`` None means "do not restrict relations"."""

    # Visible tables -> their visible columns (exact names). Anything else is refused.
    tables: Mapping[str, tuple[str, ...]] | None = None
    # Schema qualifier allowed on table names (e.g. "public"); no qualifier is always fine.
    schema: str | None = None
    # Lower-case column names that are masked in output and refused anywhere else.
    protected: frozenset[str] = frozenset()
    # table -> lower-case names of columns that must not be used at all.
    hidden: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardResult:
    sql: str  # the query to run; rewritten only when protected columns were masked
    relations: tuple[str, ...]  # base tables the query reads
    masked_columns: tuple[str, ...]  # output columns replaced by a mask


def protected_column_names(
    patterns: Iterable[str], columns_by_table: Mapping[str, Iterable[str]]
) -> frozenset[str]:
    """Resolve glob patterns (``*email*``, ``users.dob``) to lower-case column names.

    A pattern without a dot matches a column name in any table. ``table.column`` matches that
    column only in tables of that name. Matching ignores case.
    """
    protected: set[str] = set()
    for raw in patterns:
        pattern = raw.strip().lower()
        if not pattern:
            continue
        table_pat, _, column_pat = pattern.rpartition(".")
        for table, columns in columns_by_table.items():
            if table_pat and not fnmatch.fnmatchcase(table.lower(), table_pat):
                continue
            protected.update(
                c.lower() for c in columns if fnmatch.fnmatchcase(c.lower(), column_pat)
            )
    return frozenset(protected)


# ── Helpers ───────────────────────────────────────────────────────────────────


def normalize_sql(raw: str) -> str:
    """Strip markdown fences, collapse all whitespace (incl. \\r and \\n) to single spaces."""
    without_fences = _FENCE.sub("", raw.strip())
    return _WHITESPACE.sub(" ", without_fences).strip()


def _children(node: ast.Node) -> Iterable[ast.Node]:
    for attr in type(node).__slots__:
        value = getattr(node, attr, None)
        if isinstance(value, ast.Node):
            yield value
        elif isinstance(value, (tuple, list)):
            for item in value:
                if isinstance(item, ast.Node):
                    yield item
                elif isinstance(item, (tuple, list)):  # lists of lists (VALUES rows)
                    yield from (i for i in item if isinstance(i, ast.Node))


def _func_name(call: ast.FuncCall) -> tuple[str | None, str]:
    parts = [p.sval for p in call.funcname or () if isinstance(p, ast.String)]
    return (parts[-2] if len(parts) > 1 else None), (parts[-1] if parts else "")


def _col_name(ref: ast.ColumnRef) -> str | None:
    last = ref.fields[-1] if ref.fields else None
    return last.sval if isinstance(last, ast.String) else None


def _is_star(ref: ast.ColumnRef) -> bool:
    return bool(ref.fields) and isinstance(ref.fields[-1], ast.A_Star)


def _qualifier(ref: ast.ColumnRef) -> str | None:
    """The table/alias part of ``t.col`` / ``t.*`` (schema part ignored)."""
    names = [f.sval for f in ref.fields[:-1] if isinstance(f, ast.String)]
    return names[-1] if names else None


def _mask_literal() -> ast.A_Const:
    return ast.A_Const(isnull=False, val=ast.String(sval=MASK))


_DML = (ast.InsertStmt, ast.UpdateStmt, ast.DeleteStmt, ast.MergeStmt)


# ── The analyser ──────────────────────────────────────────────────────────────


class _Query:
    """One parsed statement: structural checks first, then (optionally) policy enforcement."""

    def __init__(self, stmt: ast.SelectStmt) -> None:
        self.stmt = stmt
        self.relations: list[ast.RangeVar] = []
        self.cte_refs: set[int] = set()  # ids of RangeVar nodes that name a CTE, not a table
        self.selects: list[ast.SelectStmt] = []
        self.rewritten = False  # set when protect() changed the tree
        self._check(stmt, frozenset())

    # -- structure ---------------------------------------------------------------------

    def _check(self, node: ast.Node, ctes: frozenset[str]) -> None:
        if isinstance(node, _DML):
            keyword = type(node).__name__.removesuffix("Stmt").upper()
            raise UnsafeSqlError(
                f"Unsafe SQL blocked: {keyword} is not allowed; only read-only SELECT queries "
                "are permitted."
            )
        if isinstance(node, ast.SelectStmt):
            self.selects.append(node)
            if node.intoClause is not None:
                raise UnsafeSqlError("Unsafe SQL blocked: SELECT ... INTO is not allowed.")
            if node.lockingClause:
                raise UnsafeSqlError("Unsafe SQL blocked: FOR UPDATE/SHARE locking is not allowed.")
            if node.withClause is not None:
                ctes = self._check_with(node.withClause, ctes)
            for child in _children(node):
                if child is not node.withClause:
                    self._check(child, ctes)
            return
        if isinstance(node, ast.RangeVar):
            if node.schemaname is None and node.relname in ctes:
                self.cte_refs.add(id(node))
            else:
                self.relations.append(node)
        elif isinstance(node, ast.FuncCall):
            _, name = _func_name(node)
            if denied_function(name):
                raise UnsafeSqlError(
                    f"Function {name}() is not allowed in generated SQL "
                    "(file, large-object, locking, sleep and query-as-text functions are blocked)."
                )
        for child in _children(node):
            self._check(child, ctes)

    def _check_with(self, clause: ast.WithClause, ctes: frozenset[str]) -> frozenset[str]:
        visible = ctes
        for cte in clause.ctes or ():
            # Only a RECURSIVE query may refer to itself; later CTEs see earlier ones.
            own = visible | {cte.ctename} if clause.recursive else visible
            self._check(cte.ctequery, own)
            visible = visible | {cte.ctename}
        return visible

    # -- relations -----------------------------------------------------------------------

    def check_relations(self, policy: SqlPolicy) -> None:
        if policy.tables is None:
            return
        exact = set(policy.tables)
        by_lower = {t.lower(): t for t in exact}
        for rel in self.relations:
            if rel.schemaname and (policy.schema is None or rel.schemaname != policy.schema):
                raise UnsafeSqlError(
                    f'Schema "{rel.schemaname}" is not available. Use only the tables in the '
                    "schema below, without a schema prefix."
                )
            if rel.relname in exact:
                continue
            hint = by_lower.get(rel.relname.lower())
            if hint:
                raise UnsafeSqlError(
                    f'Table "{rel.relname}" does not exist; the table is named "{hint}". '
                    "Copy table and column names exactly as written in the schema, including "
                    "the double quotes."
                )
            raise UnsafeSqlError(
                f'Table "{rel.relname}" is not available. Use ONLY the tables listed in the schema.'
            )
        for table, hidden in policy.hidden.items():
            if not hidden or not any(r.relname == table for r in self.relations):
                continue
            for node in self._all(ast.ColumnRef):
                name = _col_name(node)
                if name and name.lower() in hidden:
                    raise UnsafeSqlError(
                        f'Column "{name}" is not available. Use only the columns listed in the schema.'
                    )

    def _all(self, kind: type[ast.Node]) -> Iterable[ast.Node]:
        stack: list[ast.Node] = [self.stmt]
        while stack:
            node = stack.pop()
            if isinstance(node, kind):
                yield node
            stack.extend(_children(node))

    # -- protected columns -----------------------------------------------------------------

    def protect(self, policy: SqlPolicy) -> list[str]:
        """Mask protected columns in every target list; refuse any other use of them.

        Returns the output column names that were masked. The tree is rewritten in place.
        """
        tables = policy.tables or {}
        needs_expansion = {
            t
            for t, cols in tables.items()
            if any(c.lower() in policy.protected for c in cols) or policy.hidden.get(t)
        }
        if not policy.protected and not needs_expansion:
            return []

        alias_to_table = self._alias_map(tables)
        self._refuse_whole_row(alias_to_table, needs_expansion, policy)

        for select in self.selects:
            self._expand_stars(select, tables, needs_expansion, policy)

        masked: list[str] = []
        for select in self.selects:
            for target in select.targetList or ():
                if self._exposes_protected(target.val, policy.protected):
                    masked.append(self._mask_target(target))
                    self.rewritten = True

        self._refuse_leftover_references(policy.protected)
        return masked

    def _alias_map(self, tables: Mapping[str, tuple[str, ...]]) -> dict[str, set[str]]:
        mapping: dict[str, set[str]] = {}
        for rel in self.relations:
            if rel.relname in tables:
                key = rel.alias.aliasname if rel.alias else rel.relname
                mapping.setdefault(key.lower(), set()).add(rel.relname)
        return mapping

    def _refuse_whole_row(
        self, alias_to_table: dict[str, set[str]], needs: set[str], policy: SqlPolicy
    ) -> None:
        """``SELECT u FROM users u`` / ``row_to_json(u)`` would return every column."""
        direct_stars = {
            id(t.val)
            for select in self.selects
            for t in select.targetList or ()
            if isinstance(t.val, ast.ColumnRef) and _is_star(t.val)
        }
        for node in self._all(ast.ColumnRef):
            if len(node.fields) == 1 and isinstance(node.fields[0], ast.String):
                label = node.fields[0].sval  # a bare name: maybe a table alias (whole row)
            elif _is_star(node) and id(node) not in direct_stars and _qualifier(node):
                label = _qualifier(node)  # alias.* used as a value, e.g. row_to_json(u.*)
            else:
                continue
            if alias_to_table.get(label.lower(), set()) & needs:
                raise UnsafeSqlError(
                    f'"{label}" refers to a whole row of a table with protected columns. '
                    "List the columns you need explicitly."
                )

    def _expand_stars(
        self,
        select: ast.SelectStmt,
        tables: Mapping[str, tuple[str, ...]],
        needs: set[str],
        policy: SqlPolicy,
    ) -> None:
        if not select.targetList:
            return
        sources = self._sources(select.fromClause or ())
        new_targets: list[ast.Node] = []
        for target in select.targetList:
            ref = target.val
            if not (isinstance(ref, ast.ColumnRef) and _is_star(ref)):
                new_targets.append(target)
                continue
            qualifier = _qualifier(ref)
            chosen = [s for s in sources if qualifier is None or s[0].lower() == qualifier.lower()]
            touches = [s for s in chosen if s[1] in needs]
            if not touches:
                new_targets.append(target)  # star over safe tables / CTEs / subqueries: leave it
                continue
            if any(s[1] is None for s in chosen):
                raise UnsafeSqlError(
                    "Cannot safely expand * next to a subquery or CTE when protected columns are "
                    "involved. List the columns you need explicitly."
                )
            for alias, table in chosen:
                assert table is not None
                for column in tables[table]:
                    new_targets.append(
                        ast.ResTarget(
                            val=ast.ColumnRef(
                                fields=(ast.String(sval=alias), ast.String(sval=column))
                            )
                        )
                    )
        if len(new_targets) != len(select.targetList):
            self.rewritten = True
        select.targetList = tuple(new_targets)

    def _sources(self, from_items: Iterable[ast.Node]) -> list[tuple[str, str | None]]:
        """(alias, base-table-or-None) for each FROM source; None marks "cannot expand"."""
        out: list[tuple[str, str | None]] = []

        def visit(item: ast.Node) -> None:
            if isinstance(item, ast.JoinExpr):
                if item.isNatural or item.usingClause:
                    raise UnsafeSqlError(
                        "Cannot safely expand * over a NATURAL/USING join when protected columns "
                        "are involved. List the columns you need explicitly."
                    )
                visit(item.larg)
                visit(item.rarg)
            elif isinstance(item, ast.RangeVar):
                alias = item.alias.aliasname if item.alias else item.relname
                out.append((alias, None if id(item) in self.cte_refs else item.relname))
            elif hasattr(item, "alias") and getattr(item, "alias", None) is not None:
                out.append((item.alias.aliasname, None))
            else:
                out.append(("", None))

        for item in from_items:
            visit(item)
        return out

    @staticmethod
    def _exposes_protected(expr: ast.Node | None, protected: frozenset[str]) -> bool:
        """True if the expression reads a protected column other than inside count(...)."""

        def walk(node: ast.Node) -> bool:
            if isinstance(node, ast.SelectStmt):
                return False  # a nested query is masked on its own
            if isinstance(node, ast.ColumnRef):
                name = _col_name(node)
                return bool(name and name.lower() in protected)
            if isinstance(node, ast.FuncCall) and _func_name(node)[1].lower() == "count":
                # count(email) only reveals how many, not what; its FILTER/ORDER BY/OVER still count.
                rest = [node.agg_filter, node.over, *(node.agg_order or ())]
                return any(walk(c) for c in rest if isinstance(c, ast.Node))
            return any(walk(c) for c in _children(node))

        return expr is not None and walk(expr)

    @staticmethod
    def _mask_target(target: ast.ResTarget) -> str:
        val = target.val
        name = target.name
        if not name:
            if isinstance(val, ast.ColumnRef):
                name = _col_name(val)
            elif isinstance(val, ast.FuncCall):
                name = _func_name(val)[1]
        name = name or "masked"
        target.val = _mask_literal()
        target.name = name
        return name

    def _refuse_leftover_references(self, protected: frozenset[str]) -> None:
        """After masking, a protected column may only appear in count(...) or GROUP BY."""
        allowed: set[int] = set()
        for select in self.selects:
            for item in select.groupClause or ():
                if isinstance(item, ast.ColumnRef):
                    allowed.add(id(item))
        for call in self._all(ast.FuncCall):
            if _func_name(call)[1].lower() == "count":
                for arg in call.args or ():
                    stack: list[ast.Node] = [arg]
                    while stack:
                        node = stack.pop()
                        allowed.add(id(node))
                        stack.extend(_children(node))
        for ref in self._all(ast.ColumnRef):
            name = _col_name(ref)
            if name and name.lower() in protected and id(ref) not in allowed:
                raise UnsafeSqlError(
                    f'Column "{name}" is protected: it cannot be used to filter, join, sort or '
                    "compute values for this user. It can only be selected (it is masked), "
                    "counted or grouped."
                )


# ── Public API ────────────────────────────────────────────────────────────────


def _parse(sql: str) -> _Query:
    query = sql.strip()
    if not query:
        raise UnsafeSqlError("SQL query is empty.")
    try:
        statements = parse_sql(query)
    except ParseError as exc:
        raise UnsafeSqlError(f"SQL syntax error: {exc}") from exc
    if not statements:
        raise UnsafeSqlError("SQL query is empty.")
    if len(statements) > 1:
        raise UnsafeSqlError("Only a single SQL statement is allowed.")
    stmt = statements[0].stmt
    if not isinstance(stmt, ast.SelectStmt):
        kind = type(stmt).__name__.removesuffix("Stmt").upper()
        raise UnsafeSqlError(
            f"Unsafe SQL blocked: {kind} is not allowed; only read-only SELECT queries "
            "are permitted. Query must start with SELECT or WITH."
        )
    return _Query(stmt)


def assert_read_only(sql: str) -> str:
    """Return the query (trailing semicolon removed) or raise UnsafeSqlError.

    Structural checks only; see :func:`enforce` for table and column policy.
    """
    cleaned = sql.strip().rstrip(";").strip()
    _parse(cleaned)
    return cleaned


def is_ordered(sql: str) -> bool:
    """True when the outermost query has an ORDER BY, so a cut-off result holds its top rows, not arbitrary ones."""
    try:
        return bool(_parse(sql.strip().rstrip(";").strip()).stmt.sortClause)
    except UnsafeSqlError:
        return False


def enforce(sql: str, policy: SqlPolicy) -> GuardResult:
    """Run every check and apply the policy. May return rewritten SQL (masked columns)."""
    cleaned = sql.strip().rstrip(";").strip()
    query = _parse(cleaned)
    query.check_relations(policy)
    masked = query.protect(policy)
    final = str(RawStream()(query.stmt)) if query.rewritten else cleaned
    relations = tuple(dict.fromkeys(r.relname for r in query.relations))
    return GuardResult(sql=final, relations=relations, masked_columns=tuple(dict.fromkeys(masked)))
