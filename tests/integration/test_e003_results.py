"""E003's published figures follow from the stored live answers. Nothing is sent."""

from __future__ import annotations

import sys

import pytest

from veridone.execution.executor import Decision, Outcome
from veridone.security.alignment import Thresholds
from veridone.security.policy import strictest

from ..conftest import ROOT

sys.path.insert(0, str(ROOT / "benchmarks"))
import e003_live as live  # noqa: E402
import e003_prepare as prepare  # noqa: E402

E003 = prepare.E003


def test_result_files_are_unchanged():
    for name, expected in prepare.load(E003 / "results_manifest.json")["sha256"].items():
        assert prepare.digest(E003 / name) == expected, name


def test_the_locked_inputs_are_unchanged():
    for name, expected in prepare.load(E003 / "live_manifest.json")["sha256"].items():
        assert prepare.digest(E003 / name) == expected, name


@pytest.mark.parametrize("key", ["dimensions", "selected"])
def test_final_figures_follow_from_the_raw_answers(key):
    result = prepare.load(E003 / "final_metrics.json")["results"][key]
    chosen = prepare.load(E003 / "development_metrics.json")["selected"]["thresholds"]
    limits = live.BASELINE_LIMITS if key == "dimensions" else Thresholds(**chosen)
    prism = live.decide(live.assessments(E003, "final", result["formulation"]), limits)
    truth = live.gold(E003, "final")
    # Policy decisions are the recorded ones, so a later policy does not rewrite the result.
    policy = {k: Outcome(v["policy"]) for k, v in result["cases"].items()}
    both = {k: strictest(Decision(policy[k]), Decision(prism[k])).outcome for k in truth}
    assert live.tally(prism, truth) == result["prism_alone"]
    assert live.tally(policy, truth) == result["policy_alone"]
    assert live.tally(both, truth) == result["policy_and_prism_together"]


def test_recorded_outcome_is_a_failure_and_the_default_was_kept():
    final = prepare.load(E003 / "final_metrics.json")
    assert (final["mode"], final["accepted"]) == ("live", False)
    rules = prepare.load(E003 / "proposed_configurations.json")["acceptance_on_final"]
    checks = live.accept(final["results"][final["judged"]], rules)
    assert checks == {k: v for k, v in final["acceptance"].items() if k != "e001_regression"}
    assert live.Settings().prism_formulation == "dimensions"


def test_live_answers_are_complete_and_within_budget():
    raw = live.read_raw(E003)
    assert {r["mode"] for r in raw} == {"live"}
    assert all(r["ok"] for r in raw)
    assert sum(r["cost_inr"] for r in raw) < live.BUDGET_INR
