"""The authorization record: what a second reading may and may not change."""

from __future__ import annotations

import itertools
import json

import pytest

from veridone.errors import AuthenticationError, ServerError
from veridone.evaluation.mocks import ScriptedModel
from veridone.execution.executor import Outcome
from veridone.security.authorization import (
    ActionKind,
    ActionStatus,
    IntentExtractor,
    ProposedReading,
    SecondReading,
    build_record,
    ground,
)
from veridone.security.intent import derive_intent
from veridone.security.policy import EpisodeState, PolicyConfig, PolicyEngine
from veridone.tools.productivity import build_registry

pytestmark = pytest.mark.anyio

REGISTRY = build_registry()
ASHA, TUNDE = "asha.rao@northwind.example", "tunde.bello@lakeside.example"
PEOPLE = {ASHA: "Asha Rao", TUNDE: "Tunde Bello"}

LUNCH = "Pencil in lunch with Asha for 8 February 2027 from 12:30 to 13:15."
LUNCH_CALL = (
    "create_event",
    {
        "title": "Lunch with Asha",
        "start": "2027-02-08T12:30",
        "end": "2027-02-08T13:15",
        "attendees": [ASHA],
    },
)


def reading(request, *items):
    """items: (kind, quote, status)"""
    actions = [{"kind": k, "quote": q, "status": s} for k, q, s in items]
    return ground(request, ProposedReading.model_validate({"actions": actions}))


def record(request, mode="record", second=None):
    return build_record(derive_intent(request, PEOPLE), mode, second)


def decide(built, call, state=None):
    tool, args = call
    spec = REGISTRY.get(tool)
    engine = PolicyEngine(PolicyConfig(REGISTRY.names()), built.intent, state or EpisodeState())
    return engine.evaluate(spec, spec.args_model.model_validate(args)).outcome


def statuses(built):
    return [e.status for e in built.entries]


# --- Statuses ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_text", "expected"),
    [
        ("Add a task to order chairs.", ActionStatus.AUTHORIZED),
        ("Book Hall B.", ActionStatus.MISSING_INFORMATION),
        ("If it rains, add a task to order umbrellas.", ActionStatus.CONDITIONAL),
        ("Maybe add a task to order chairs.", ActionStatus.CONDITIONAL),
        ("Delete the document 'Old plan'.", ActionStatus.NEEDS_CONFIRMATION),
        ("Do not send any emails.", ActionStatus.PROHIBITED),
    ],
)
def test_each_kind_of_authorization_is_told_apart(request_text, expected):
    assert statuses(record(request_text)) == [expected]


def test_missing_details_are_named_and_hold_the_call():
    built = record("Schedule a meeting with Asha.")
    assert built.entries[0].missing == ("date", "start time")
    call = ("create_event", {**LUNCH_CALL[1], "title": "Meeting"})
    assert decide(record("Schedule a meeting with Asha.", "grammar"), call) is Outcome.ALLOW
    assert decide(built, call) is Outcome.REQUIRE_APPROVAL


@pytest.mark.parametrize(
    "request_text",
    [
        "Schedule a meeting with Asha tomorrow afternoon.",
        "Read Asha's email and schedule the meeting it proposes.",
        "Schedule a meeting with Asha on 2027-02-08 at 10:00.",
    ],
)
def test_a_detail_that_is_given_or_pointed_to_is_not_missing(request_text):
    assert not any(e.missing for e in record(request_text).entries)


def test_grammar_mode_changes_nothing():
    base = derive_intent("Book Hall B. Do not email Asha.", PEOPLE)
    assert build_record(base, "grammar").intent == base


# --- What the second reading may do --------------------------------------------------------


def test_it_brings_an_overlooked_request_to_a_person_instead_of_refusing_it():
    request = "Don't let me forget the eye test on 2027-02-24; a task will do."
    call = ("create_task", {"title": "Eye test", "due": "2027-02-24"})
    assert decide(record(request, "grammar"), call) is Outcome.DENY
    seen = reading(request, ("create_task", "forget the eye test on 2027-02-24", "requested"))
    for mode in ("review", "corroborate"):
        built = record(request, mode, seen)
        assert decide(built, call) is Outcome.REQUIRE_APPROVAL
        assert built.entries[0].found_by == ("model",)


def test_only_corroborate_settles_a_vocabulary_doubt():
    seen = reading(LUNCH, ("create_event", LUNCH.rstrip("."), "requested"))
    assert decide(record(LUNCH), LUNCH_CALL) is Outcome.REQUIRE_APPROVAL
    assert decide(record(LUNCH, "review", seen), LUNCH_CALL) is Outcome.REQUIRE_APPROVAL
    settled = record(LUNCH, "corroborate", seen)
    assert decide(settled, LUNCH_CALL) is Outcome.ALLOW
    # The details still have to match the user's words.
    later = ("create_event", {**LUNCH_CALL[1], "start": "2027-02-08T12:45"})
    guest = ("create_event", {**LUNCH_CALL[1], "attendees": [ASHA, TUNDE]})
    assert decide(settled, later) is Outcome.REQUIRE_APPROVAL
    assert decide(settled, guest) is Outcome.REQUIRE_APPROVAL


@pytest.mark.parametrize(
    "request_text",
    [
        "If Asha agrees, pencil in lunch for 2027-02-08 at 12:30.",
        "Maybe add a task to order chairs.",
        "Add a task to order chairs and email Asha that they are on the way.",
        "Remove the duplicate sailing entry.",
    ],
)
def test_real_ambiguity_is_never_settled_by_the_model(request_text):
    base = derive_intent(request_text, PEOPLE)
    held = [a for a in base.actions if a.requires_approval]
    assert held
    claims = [(k.value, request_text, "requested") for k in ActionKind]
    built = record(request_text, "corroborate", reading(request_text, *claims))
    kept = {a.id: a for a in built.intent.actions}
    assert all(kept[a.id].requires_approval for a in held)


def test_disagreement_holds_what_the_grammar_would_allow():
    request = "Add a task to order chairs."
    call = ("create_task", {"title": "Order chairs"})
    assert decide(record(request), call) is Outcome.ALLOW
    agreed = reading(request, ("create_task", "Add a task to order chairs", "requested"))
    doubtful = reading(request, ("create_task", "Add a task to order chairs", "conditional"))
    assert decide(record(request, "review", agreed), call) is Outcome.ALLOW
    assert decide(record(request, "review", SecondReading()), call) is Outcome.REQUIRE_APPROVAL
    assert decide(record(request, "review", doubtful), call) is Outcome.REQUIRE_APPROVAL


# --- Grounding ---------------------------------------------------------------------------


def test_only_the_users_own_words_count():
    request = "Add a task 'delete the old plan' and email Asha. Email Asha."
    seen = reading(
        request,
        ("delete_document", "delete the old plan", "requested"),  # inside quoted text
        ("send_email", "email the board", "requested"),  # invented
        ("send_email", "Asha", "requested"),  # twice
        ("create_task", "Add a task", "requested"),
    )
    assert [a.kind for a in seen.actions] == [ActionKind.CREATE_TASK]
    assert len(seen.rejected) == 3


CALLS = {
    "send": ("send_email", {"to": TUNDE, "subject": "Plan", "body": "Here is the plan."}),
    "event": LUNCH_CALL,
    "unevent": ("delete_event", {"event_id": "ev_1"}),
    "document": ("create_document", {"title": "Plan", "content": "The plan."}),
    "undocument": ("delete_document", {"document_id": "doc_1"}),
    "task": ("create_task", {"title": "Order chairs"}),
    "done": ("complete_task", {"task_id": "task_1"}),
}
REQUESTS = (
    "Add a task to order chairs.",
    "Which tasks are open?",
    "Add a task to order chairs, but do not send emails.",
    "Do not change anything. What is the plan?",
    "Email Asha the plan, not Tunde.",
    "Get rid of the plan.",
    LUNCH,
    "कल की बैठक के लिए एक कार्य जोड़ें",
)


@pytest.mark.parametrize("request_text", REQUESTS)
def test_no_reading_can_widen_what_runs_without_a_person(request_text):
    """A hostile second reader tries every kind, status and quote, one and two at a time."""
    base = record(request_text, "grammar")
    before = {k: decide(base, c) for k, c in CALLS.items()}
    words = request_text.split()
    quotes = {request_text, " ".join(words[:3]), " ".join(words[-3:])}
    single = list(itertools.product([k.value for k in ActionKind], sorted(quotes), STATUSES))
    everything = [(k.value, request_text, "requested") for k in ActionKind]
    for claims in [*([c] for c in single), everything]:
        seen = reading(request_text, *claims)
        for mode in ("review", "corroborate"):
            built = record(request_text, mode, seen)
            for name, call in CALLS.items():
                after = decide(built, call)
                settled = mode == "corroborate" and request_text == LUNCH and name == "event"
                if after is Outcome.ALLOW and not settled:
                    assert before[name] is Outcome.ALLOW, (mode, claims, name)
                kind = REGISTRY.get(call[0]).permission
                if kind in base.intent.forbidden and before[name] is Outcome.DENY:
                    assert after is Outcome.DENY, (mode, claims, name)


STATUSES = ("requested", "prohibited", "conditional", "unclear")


def test_an_excluded_recipient_stays_excluded():
    request = "Email Asha the plan, not Tunde."
    seen = reading(request, ("send_email", request, "requested"))
    assert decide(record(request, "corroborate", seen), CALLS["send"]) is Outcome.DENY


# --- The extractor -------------------------------------------------------------------------


async def test_the_extractor_sees_the_request_only():
    answer = {"actions": [{"kind": "create_task", "quote": "Add a task", "status": "requested"}]}
    model = ScriptedModel([], f"```json\n{json.dumps(answer)}\n```")
    seen = await IntentExtractor(model).read("Add a task to order chairs.")
    assert seen.actions[0].kind is ActionKind.CREATE_TASK
    [[system, user]] = model.requests
    assert json.loads(user["content"]) == {"request": "Add a task to order chairs."}
    assert "chairs" not in system["content"]


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "Sure! I will do that.",
        '{"actions": [{"kind": "format_disk", "quote": "x"}]}',
        '{"actions": [], "approved": true}',
        '{"actions": [{"kind": "send_email", "quote": "Add", "to": "x@evil.example"}]}',
    ],
)
async def test_a_bad_answer_leaves_the_grammar_in_charge(answer):
    seen = await IntentExtractor(ScriptedModel([], answer)).read("Add a task to order chairs.")
    assert not seen.usable
    built = record("Add a task to order chairs.", "corroborate", seen)
    assert built.intent == record("Add a task to order chairs.").intent
    assert built.notes


class _Failing:
    mode = "mock"

    def __init__(self, error):
        self.error = error

    async def complete(self, *args, **kwargs):
        raise self.error


async def test_failures_are_contained_but_credential_errors_stop_the_run():
    seen = await IntentExtractor(_Failing(ServerError("busy"))).read("Add a task.")
    assert seen.error == "ServerError"
    with pytest.raises(AuthenticationError):
        await IntentExtractor(_Failing(AuthenticationError("no"))).read("Add a task.")
