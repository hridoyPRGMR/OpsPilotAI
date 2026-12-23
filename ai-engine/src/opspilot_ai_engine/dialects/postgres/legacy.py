"""One-time import of what an earlier version kept inside your database.

Before the engine had its own state file it stored verified examples and learned definitions in two tables of the
user's database (``verified_examples``, ``learned_glossary``). This copies them across once, by reading only, so
nothing taught earlier is lost. The old tables are left where they are: dropping objects in your database is your
decision, not the engine's. PostgreSQL is the only database that ever held them. Remove this module once no install still has those tables.
"""

import json
import logging

from opspilot_ai_engine.state import StateDb, pack

log = logging.getLogger(__name__)

_MARKER = "legacy_import_done"

# Tables an earlier version created inside the user's database. The engine no longer writes anything there, but old
# installs still have them, so they stay hidden from the schema the model reads.
VECTOR_TABLE = "schema_embeddings"
EXAMPLES_TABLE = "verified_examples"
GLOSSARY_TABLE = "learned_glossary"
ENGINE_TABLES = (VECTOR_TABLE, EXAMPLES_TABLE, GLOSSARY_TABLE)


async def import_legacy(pool, state: StateDb, dimensions: int) -> None:  # noqa: ANN001 (a psycopg pool, read only)
    """Copy the old tables into the state file, once. Best effort: a failure is logged and retried at next start."""
    if state.meta(_MARKER):
        return
    try:
        async with pool.connection() as conn:
            cur = await conn.execute("SELECT to_regclass(%s), to_regclass(%s)", (EXAMPLES_TABLE, GLOSSARY_TABLE))
            examples_table, glossary_table = await cur.fetchone()
            examples: list = []
            terms: list = []
            if examples_table:
                cur = await conn.execute(
                    f"SELECT question, question_key, sql_text, schema_version, embedding::text FROM {EXAMPLES_TABLE}"  # noqa: S608
                )
                examples = await cur.fetchall()
            if glossary_table:
                cur = await conn.execute(f"SELECT term, definition FROM {GLOSSARY_TABLE}")  # noqa: S608
                terms = await cur.fetchall()
    except Exception as exc:
        log.warning("Could not read earlier learning from the database (will retry at next start): %s", exc)
        return

    imported = 0
    for question, key, sql, version, vector_text in examples:
        try:
            vector = [float(v) for v in json.loads(vector_text)]
        except (TypeError, ValueError):
            continue
        state.execute(
            """INSERT OR IGNORE INTO examples (question, question_key, sql_text, schema_version, embedding, dims)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (question, key, sql, version, pack(vector), len(vector)),
        )
        imported += 1
    for term, definition in terms:
        state.execute("INSERT OR IGNORE INTO glossary (term, definition) VALUES (?, ?)", (term, definition))
    state.set_meta(_MARKER, "1")
    if examples or terms:
        log.info(
            "Imported %d verified examples and %d definitions from your database into the engine's own state file "
            "(the old tables are untouched; drop %s and %s yourself when you like).",
            imported, len(terms), EXAMPLES_TABLE, GLOSSARY_TABLE,
        )
