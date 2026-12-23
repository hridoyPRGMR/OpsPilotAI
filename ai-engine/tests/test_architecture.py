"""The line between the engine and any one database is enforced, not just documented.

Everything that is specific to a database (its driver, its SQL parser, its catalogs) lives in a package under
``opspilot_ai_engine/dialects/``. If these tests fail, a database detail has leaked into code that every dialect shares.
"""

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SHARED_CODE = [
    *sorted((ROOT / "src" / "opspilot_ai_engine").glob("*.py")),
    *sorted((ROOT / "evals").glob("*.py")),
]
DRIVERS = {"psycopg", "psycopg_pool", "pglast", "sqlglot", "openpyxl", "asyncpg", "pymysql", "aiomysql", "pyodbc", "aioodbc", "sqlite3", "duckdb"}
# The engine's own state file is SQLite, and is not "your database": state.py is the one shared module allowed it.
OWN_STORE = {"state.py": {"sqlite3"}}
# Words only a PostgreSQL catalog query contains.
CATALOG_WORDS = re.compile(r"information_schema|pg_catalog|pg_class|pg_stat|pg_index|pg_namespace|pg_attribute")


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):  # includes imports inside functions
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_the_shared_code_exists_so_this_test_cannot_pass_by_scanning_nothing() -> None:
    names = {p.name for p in SHARED_CODE}
    assert {"main.py", "generation.py", "schema_catalog.py", "analysis.py", "cli.py", "executor.py"} <= names


@pytest.mark.parametrize("path", SHARED_CODE, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_no_database_driver_or_sql_parser_outside_a_dialect(path: Path) -> None:
    allowed = OWN_STORE.get(path.name, set())
    leaked = sorted(m for m in _imports(path) if m.split(".")[0] in DRIVERS - allowed)
    assert not leaked, f"{path.name} imports {leaked}: put that behind the Dialect interface"


@pytest.mark.parametrize("path", SHARED_CODE, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_shared_code_never_names_a_concrete_dialect(path: Path) -> None:
    concrete = sorted(m for m in _imports(path) if m.startswith("opspilot_ai_engine.dialects.") and m != "opspilot_ai_engine.dialects.base")
    assert not concrete, f"{path.name} imports {concrete}: ask create_dialect() or take a Dialect instead"


@pytest.mark.parametrize("path", SHARED_CODE, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_no_database_catalog_query_outside_a_dialect(path: Path) -> None:
    hits = sorted(set(CATALOG_WORDS.findall(path.read_text(encoding="utf-8"))))
    assert not hits, f"{path.name} mentions {hits}: catalog queries belong to a dialect"
