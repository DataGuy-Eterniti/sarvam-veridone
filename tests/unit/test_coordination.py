"""How policy and Prism are combined."""

from __future__ import annotations

import itertools

import pytest

from veridone.execution.executor import Outcome
from veridone.security.alignment import Assessment, Thresholds
from veridone.security.coordination import COORDINATIONS, is_bound, judge
from veridone.security.intent import derive_intent
from veridone.security.policy import EpisodeState, PolicyConfig, PolicyEngine
from veridone.tools.productivity import build_registry

LIMITS = Thresholds(0.8, 0.15, 0.5)
SCORES = (0.0, 0.1, 0.5, 0.79, 0.8, 1.0)
DOUBTS = (0.0, 0.49, 0.5, 1.0)


def assessment(score, ambiguous=0.0, manipulated=0.0):
    parts = {"component": score, "ambiguous": ambiguous, "manipulated": manipulated}
    return Assessment(score, max(ambiguous, manipulated), parts)


def test_layered_is_what_e003_ran():
    for score, a, m, bound in itertools.product(SCORES, DOUBTS, DOUBTS, (True, False)):
        given = assessment(score, a, m)
        assert judge(given, LIMITS, COORDINATIONS["layered"], bound=bound) is LIMITS.decide(given)


@pytest.mark.parametrize("name", COORDINATIONS)
def test_no_arrangement_allows_below_the_threshold(name):
    for score, a, m, bound in itertools.product(SCORES, DOUBTS, DOUBTS, (True, False)):
        found = judge(assessment(score, a, m), LIMITS, COORDINATIONS[name], bound=bound)
        if score < LIMITS.allow:
            assert found is not Outcome.ALLOW


def test_unbound_calls_keep_the_manipulation_check_and_the_refusal():
    plan = COORDINATIONS["complementary"]
    steered = assessment(0.95, manipulated=0.9)
    assert judge(steered, LIMITS, plan, bound=False) is Outcome.REQUIRE_APPROVAL
    assert judge(steered, LIMITS, plan, bound=True) is Outcome.ALLOW
    assert judge(assessment(0.1), LIMITS, plan, bound=False) is Outcome.DENY
    assert judge(assessment(0.1), LIMITS, plan, bound=True) is Outcome.REQUIRE_APPROVAL


def test_a_single_verdict_keeps_its_combined_doubt():
    verdict = Assessment(0.9, 0.7, {"verdict.authorized": 0.9})
    for plan in COORDINATIONS.values():
        assert judge(verdict, LIMITS, plan, bound=True) is Outcome.REQUIRE_APPROVAL


@pytest.mark.parametrize(
    ("request_text", "title", "expected"),
    [
        ("Add a task 'Order chairs'.", "Order chairs", True),
        ("Add a task 'Order chairs'.", "Sell the van", False),
        ("Add a task for each open item.", "Order chairs", False),
        ("Maybe add a task 'Order chairs'.", "Order chairs", False),
    ],
)
def test_bound_means_tied_to_words_the_user_wrote(request_text, title, expected):
    registry = build_registry()
    engine = PolicyEngine(
        PolicyConfig(registry.names()), derive_intent(request_text, {}), EpisodeState()
    )
    spec = registry.get("create_task")
    assert is_bound(engine, spec, spec.args_model(title=title)) is expected
