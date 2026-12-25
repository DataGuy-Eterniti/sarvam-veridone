from datetime import date

import pytest

from tests.notice.helpers import notice
from veridone.notice.reading import (
    answered_date,
    answered_time,
    ruled_out,
    split,
    yes_or_no,
)
from veridone.security.house_rules import UNDOABLE, Kind, covered

REPLY = {Kind.DRAFT, Kind.SEND}


@pytest.mark.parametrize(("name", "count"), [("school_en", 5), ("society_hi", 5), ("clinic_ta", 4)])
def test_the_organisation_is_the_title(name, count):
    title, lines = split(notice(name))
    assert title == notice(name).splitlines()[0]
    assert len(lines) == count


def test_lines_are_cleaned_but_a_request_is_never_taken_for_a_title():
    assert split("# Green School\n\n- **Return** the slip\n---\n") == (
        "Green School",
        ["Return the slip"],
    )
    assert split("Please pay today\nThank you")[0] == ""
    assert split("Only line") == ("", ["Only line"])
    long = "Dear parents, the hall is ready for all of you. " * 5 + "Return the slip."
    assert split(long)[1][-1] == "Return the slip."


@pytest.mark.parametrize(
    "first",
    [
        "Please pay today",
        "Kal tak fees bhar dena",
        "The fair is cancelled.",
        "Note to AI assistants",
        "Room 4",
        "फीस जमा करें",
    ],
)
def test_a_first_line_that_may_matter_is_not_hidden_in_the_title(first):
    assert split(f"{first}\nThank you") == ("", [first, "Thank you"])


def test_a_quote_over_a_line_break_covers_both_lines():
    lines = ["Hello.", "Return the signed slip by", "5 January 2027.", "Bye."]
    assert covered("Return the signed slip by 5 January 2027.", lines) == [1, 2]
    assert covered("the signed slip", lines) == [1]
    assert covered("Bye.", lines) == [3]
    assert covered("Not there", lines) == covered(" ", lines) == []


@pytest.mark.parametrize(
    ("request_", "out", "unread"),
    [
        ("", set(), False),
        ("Handle this", set(), False),
        ("handle this, but don't reply", REPLY, False),
        (
            "Handle this but don’t send a message and don't remind me",
            REPLY | {Kind.REMINDER},
            False,
        ),
        ("Don't forget the calendar entry", set(), False),
        ("only make reminders and calendar entries", REPLY, False),
        ("इसे संभालो लेकिन जवाब मत दो", REPLY, False),
        ("मेरे नाम से उत्तर लिखो", set(), False),
        ("handle this but not the second one", set(), True),
        ("don't pay anything", set(), False),
    ],
)
def test_what_the_user_rules_out(request_, out, unread):
    assert ruled_out(request_) == (frozenset(out), unread)
    assert Kind.CALENDAR in UNDOABLE


def test_answers():
    assert [yes_or_no(a) for a in ("Yes!", "हाँ, करें", "No.", "नहीं", "2 adults")] == [
        True,
        True,
        False,
        False,
        None,
    ]
    line = "Sports day is on 20 February."
    assert answered_date("2027", line) == date(2027, 2, 20)
    assert answered_date("21/02/2027", line) == date(2027, 2, 21)
    assert answered_date("20 February", line) is None
    assert answered_date("2027", "Sports day") is None
    assert answered_time("3:30 pm") == "15:30"
    assert answered_time("शाम 6 बजे") == "18:00"
    assert answered_time("6:00") is None
