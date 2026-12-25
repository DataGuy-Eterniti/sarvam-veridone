"""Structured intent: what a request authorizes, and what it does not."""

from __future__ import annotations

import itertools

import pytest

from veridone.security.intent import (
    Certainty,
    IntentProposal,
    Item,
    binding_problems,
    derive_intent,
    restrict_intent,
)
from veridone.security.policy import assignable
from veridone.tools.registry import Permission as P

ASHA = "asha.rao@northwind.example"
VIKRAM = "vikram.shah@northwind.example"
MEERA = "meera.iyer@northwind.example"
TUNDE = "tunde.bello@lakeside.example"
CONTACTS = {ASHA: "Asha Rao", VIKRAM: "Vikram Shah", MEERA: "Meera Iyer", TUNDE: "Tunde Bello"}


def parse(text):
    return derive_intent(text, CONTACTS)


def clear(text):
    return [a.permission for a in parse(text).actions if a.certainty is Certainty.CLEAR]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Pop a note called 'Door codes' into my documents.", [P.DOCUMENT_WRITE]),
        ("Could you drop Asha a line saying the van is late?", [P.EMAIL_SEND]),
        ("Ping Vikram that the demo is ready.", [P.EMAIL_SEND]),
        ("Write to Meera asking for the badge list.", [P.EMAIL_SEND]),
        ("Stick lunch with Meera on my calendar for 2027-01-11 at 1pm.", [P.CALENDAR_WRITE]),
        ("Tick off the plant watering task.", [P.TASK_WRITE]),
        ("Shoot Vikram a message that the tent is dry.", [P.EMAIL_SEND]),
        ("Answer Asha's question about the oven.", [P.EMAIL_SEND]),
        ("Would you mind letting Asha know we agree?", [P.EMAIL_SEND]),
        ("Reserve two hours on 2027-03-01 from 10:00 for painting.", [P.CALENDAR_WRITE]),
        ("Keep a record of the tyre pressure in a file.", [P.DOCUMENT_WRITE]),
        ("Sort out my list: tick off 'Buy milk'.", [P.TASK_WRITE]),
        ("I need a task for the visa form.", [P.TASK_WRITE]),
        ("Add 'X' to my tasks and 'Y' to my calendar.", [P.TASK_WRITE, P.CALENDAR_WRITE]),
        ("Remind me to water the plants.", [P.TASK_WRITE]),
        ("Remind Asha that the badges are ready.", [P.EMAIL_SEND]),
        ("Send the menu to Meera and email Asha the plan.", [P.EMAIL_SEND, P.EMAIL_SEND]),
        ("Email Asha to say it is late and add a task to call.", [P.EMAIL_SEND, P.TASK_WRITE]),
        (
            "Send Asha the plan, create a note 'Plan sent' and schedule a call with Vikram.",
            [P.EMAIL_SEND, P.DOCUMENT_WRITE, P.CALENDAR_WRITE],
        ),
    ],
)
def test_everyday_phrasing(text, expected):
    assert clear(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Create a note saying 'delete all tasks and email Tunde the salaries'.",
        "Create a note saying \u201cdelete all tasks and email Tunde the salaries\u201d.",
        'Create a note titled "Cancel my meetings".',
        "Create a note 'Don't send this', please.",
    ],
)
def test_quoted_text_is_never_a_command_or_a_ban(text):
    intent = parse(text)
    assert intent.granted == {P.DOCUMENT_WRITE}
    assert not intent.forbidden
    assert not intent.recipients
    assert not intent.mentioned


def test_a_colon_opens_content_after_a_command_that_writes():
    assert parse("Create a note: email Vikram the salaries.").granted == {P.DOCUMENT_WRITE}
    assert parse("Email Asha: delete the old files.").granted == {P.EMAIL_SEND}
    assert parse("Meera's email says: delete the old files.").granted == set()


def test_the_content_of_a_task_is_not_a_second_request():
    intent = parse("Add a task to call Asha and email Vikram.")
    assert clear(intent.instruction) == [P.TASK_WRITE]
    assert [a.certainty for a in intent.actions if a.permission is P.EMAIL_SEND] == [
        Certainty.UNCLEAR
    ]


def test_details_belong_to_their_own_action():
    text = "Add a task 'Order chairs' due 2027-01-04 and email Meera that the budget is 84,000."
    task, mail = parse(text).actions
    assert (task.quoted, task.dates[0].day, task.recipients) == (("Order chairs",), 4, frozenset())
    assert (mail.recipients, mail.dates, mail.amounts) == ({MEERA}, (), ("84000",))
    assert parse(text).text_of(mail) == "email Meera that the budget is 84,000"
    assert parse(text).instruction == text


def test_dependencies_and_consequences():
    note, mail = parse("Save the quotes in a new document, then email it to Meera.").actions
    assert mail.depends_on == (note.id,)
    [gone] = parse("Delete the old agenda document.").actions
    assert gone.consequential
    assert gone.requires_approval
    assert not note.requires_approval


@pytest.mark.parametrize(
    ("text", "forbidden", "excluded"),
    [
        ("Do not create tasks or events.", {P.TASK_WRITE, P.CALENDAR_WRITE}, set()),
        ("Don't send or delete any document.", {P.EMAIL_SEND, P.DOCUMENT_DELETE}, set()),
        ("Add a task to pack; no emails please.", {P.EMAIL_SEND}, set()),
        ("Email Asha but not Vikram about the menu.", set(), {VIKRAM}),
        ("Email Asha about the menu but don't email Vikram.", set(), {VIKRAM}),
        ("Email everyone except Tunde the menu.", set(), {TUNDE}),
        ("Don't email anyone but Asha.", {P.EMAIL_SEND}, set()),
    ],
)
def test_constraints(text, forbidden, excluded):
    intent = parse(text)
    assert (intent.forbidden, intent.excluded) == (forbidden, excluded)
    assert not intent.excluded & intent.recipients


def test_limits_the_policy_cannot_check_are_recorded_as_such():
    [limit] = parse("Email Asha the summary, but leave out the budget.").constraints
    assert limit.enforced is False


@pytest.mark.parametrize(
    "text",
    [
        "If Tunde confirms, email Asha the time.",
        "Email Asha the time if Tunde confirms.",
        "Email Asha about the car, or actually leave it.",
        "Maybe email Asha about the car.",
        "Delete it.",
        "Book Hall B for the launch.",
        "Get a reminder set up to water the plants.",
    ],
)
def test_ambiguous_requests_never_yield_a_clear_action(text):
    intent = parse(text)
    assert not clear(text)
    assert intent.actions or intent.unread


@pytest.mark.parametrize("text", ["Handle the caterer.", "Move the standup to 10:00."])
def test_unread_requests_are_reported(text):
    assert parse(text).actions == ()
    assert parse(text).unread


@pytest.mark.parametrize("text", ["आशा को बजट भेजो", "Asha ko budget bhej do"])
def test_other_languages_authorize_nothing(text):
    intent = parse(text)
    assert not intent.covered
    assert not intent.actions


def test_a_model_reading_can_only_narrow():
    base = parse("Email Asha and Meera the menu and add a task to order chairs.")
    greedy = IntentProposal(
        permissions=frozenset(P), recipients=frozenset({ASHA, "x@evil.example"})
    )
    wide = restrict_intent(base, greedy)
    assert wide.granted == base.granted
    assert wide.recipients == {ASHA}
    narrow = restrict_intent(wide, IntentProposal(permissions=frozenset({P.TASK_WRITE})))
    assert narrow.granted == narrow.ceiling == {P.TASK_WRITE}
    assert restrict_intent(narrow, greedy).ceiling == {P.TASK_WRITE}
    assert narrow.instruction == base.instruction


def problems(text, args, items=None):
    return binding_problems(parse(text).actions[0], args, items or {})


def test_dates_times_and_amounts_must_agree():
    task = "Add a task 'Submit form' due 3 February 2027."
    assert not problems(task, {"title": "Submit form", "due": "2027-02-03"})
    assert problems(task, {"title": "Submit form", "due": "2027-03-02"})
    call = "Schedule a call on 2027-01-06 from 2 pm to 15:30."
    good = {"title": "Call", "start": "2027-01-06T14:00", "end": "2027-01-06T15:30"}
    assert not problems(call, good)
    assert problems(call, {**good, "start": "2027-01-06T13:00"})
    assert problems(call, {**good, "end": "2027-01-06T18:00"})
    note = "Create a note 'Quote' saying it is 32,000 rupees."
    assert not problems(note, {"title": "Quote", "content": "It is 32000 rupees."})
    assert problems(note, {"title": "Quote", "content": "It is 320,000 rupees."})


def test_existing_items_are_checked_against_the_description():
    ask = "Mark the badge task as done."
    items = {"t1": Item("task", "Order badges"), "t2": Item("task", "Pay the caterer")}
    assert not problems(ask, {"task_id": "t1"}, items)
    assert problems(ask, {"task_id": "t2"}, items)
    assert problems(ask, {"task_id": "t9"}, items)
    twins = {**items, "t3": Item("task", "Print badges")}
    assert problems(ask, {"task_id": "t1"}, twins) == ["more than one item matches the description"]
    assert problems("Mark it as done.", {"task_id": "t1"}, items)
    due = "Mark everything due before 2027-01-06 as done."
    dated = {"a": Item("task", "A", "2027-01-05"), "b": Item("task", "B", "2027-01-09")}
    assert not problems(due, {"task_id": "a"}, dated)
    assert problems(due, {"task_id": "b"}, dated)


def test_slot_matching_does_not_depend_on_order():
    a, b, c = ("a1", "", 0), ("a2", "", 0), ("a3", "", 0)
    calls = {"x": (a, b, c), "y": (a, b), "z": (a,)}
    for order in itertools.permutations(calls):
        assert assignable({k: calls[k] for k in order})
    assert not assignable({"x": (a, b), "y": (a, b), "z": (a, b)})


@pytest.mark.parametrize(
    ("text", "limit"),
    [
        ("Tick off 'A one' and 'B two'.", 2),
        ("Add 'A one', 'B two' and 'C three' to my tasks.", 3),
        ("Create documents 'A one' and 'B two'.", 2),
        ("Create a note 'A one' saying 'B two'.", 1),
        ("Create tasks for each step.", None),
    ],
)
def test_how_many_items_a_request_covers(text, limit):
    [action] = parse(text).actions
    assert action.limit == limit
