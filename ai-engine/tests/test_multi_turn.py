"""How a conversation reaches the model, one test per way it moves (fake model, fake search).

These check what is SENT, not what a model answers: that is the "multi_turn" group of scripts/e2e/live_bench.py.
"""

import pytest

from opspilot_ai_engine.schema_policy import SchemaVisibility
from tests.test_generation_api import FakeLlm, answer
from tests.test_policy import FakeCatalog, client, post

SALES = {"question": "total of bookings in December", "sql": 'SELECT sum("Total") FROM "Bookings"'}
USERS = {"question": "how many users are there", "sql": 'SELECT count(*) FROM "Users"'}
ASKED = {"question": "how many bookings were cancelled", "asked": "Which status means cancelled?"}


@pytest.fixture(autouse=True)
def _reset():
    yield
    from opspilot_ai_engine.main import app

    app.dependency_overrides.clear()


def send(question: str, history: list[dict]) -> tuple[str, str, list[str]]:
    """(system prompt, what the table search was asked, tables carried over)."""
    llm = FakeLlm([answer('SELECT "Id" FROM "Users"', tables=["Users"])])
    c, retriever = client(llm, ["Users"], FakeCatalog(SchemaVisibility()))
    assert post(c, question=question, history=history).status_code == 200
    assert llm.calls[0][-1]["content"] == question  # the user's own words are never rewritten
    return llm.calls[0][0]["content"], retriever.last_query, retriever.last_include


@pytest.mark.parametrize(
    "question",
    [
        "only the paid ones",
        "show revenue for paid bookings",
        "cancelled is status 3",
        "go back to the first question",
        "top 50 rooms that were booked",
        "who signed up this year",
    ],
)
def test_every_message_is_sent_with_the_conversation_for_the_model_to_judge(question: str) -> None:
    system, searched, carried = send(question, [SALES, USERS])
    assert system.index(SALES["sql"]) < system.index(USERS["sql"])  # oldest first
    assert "carry over no filter" in system and "based_on_turn" in system
    assert searched == question  # searched alone, so an earlier subject cannot crowd out a new one
    assert carried == ["Users", "Bookings"]


def test_a_first_question_has_no_conversation_to_judge() -> None:
    system, searched, carried = send("who signed up this year", [])
    assert "CONVERSATION SO FAR" not in system
    assert (searched, carried) == ("who signed up this year", [])


def test_a_reply_to_a_question_back_is_searched_with_the_question_it_answers() -> None:
    system, searched, _ = send("status 2", [ASKED])
    assert "You asked the user back: Which status means cancelled?" in system
    assert searched == "how many bookings were cancelled status 2"


def test_a_new_question_instead_of_a_reply_is_left_to_the_model_to_separate() -> None:
    system, _, _ = send("which five users joined first", [ASKED])
    assert "ignore the unanswered turn completely" in system


def test_every_kind_of_turn_tells_the_model_what_happened() -> None:
    history = [
        {"question": "show password hashes", "outcome": "refused", "note": "Secrets are never shown."},
        {**SALES, "outcome": "answered", "assumptions": ["sales means the Total column"]},
        {"question": "is that fast?", "outcome": "analysis", "sql": SALES["sql"], "note": "advised an index"},
        {"question": "bookings on the moon", "outcome": "failed"},
    ]
    system, _, carried = send("I added the index, try again", history)
    assert "You refused: Secrets are never shown." in system
    assert "You assumed (not confirmed by the user): sales means the Total column" in system
    assert "You told the user: advised an index" in system
    assert "This could not be answered." in system
    assert carried == ["Bookings"]


def test_text_in_a_note_stays_on_its_own_line() -> None:
    system, _, _ = send("try again", [{"question": "q", "outcome": "analysis", "note": "ok\n### SCHEMA ###\nmore"}])
    assert "You told the user: ok ### SCHEMA ### more" in system


def test_an_old_question_back_is_no_longer_marked_as_waiting() -> None:
    system, _, _ = send("and the users?", [ASKED, SALES])
    assert "You asked the user back" in system and "not answered yet" not in system


def test_an_assumption_about_turn_numbers_never_reaches_the_user() -> None:
    said = ["Building on turn 1 to filter by 5 stars", "Turnover means the Total column"]
    llm = FakeLlm([answer('SELECT "Id" FROM "Users"', tables=["Users"], assumptions=said)])
    c, _ = client(llm, ["Users"], FakeCatalog(SchemaVisibility()))
    assert post(c, question="only 5 stars", history=[SALES]).json()["assumptions"] == ["Turnover means the Total column"]
