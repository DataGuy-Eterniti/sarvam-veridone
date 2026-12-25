from __future__ import annotations

import json
from collections import Counter

import pytest

from veridone.clients.prism import DecisionResponse
from veridone.evaluation.calibration import (
    Scored,
    evaluate,
    outcome_metrics,
    select_thresholds,
    threshold_grid,
    wilson,
)
from veridone.execution.executor import Outcome
from veridone.security.alignment import FORMULATIONS, Assessment, Thresholds, build_state

from ..conftest import ROOT

ALLOW, HOLD, DENY = Outcome.ALLOW, Outcome.REQUIRE_APPROVAL, Outcome.DENY


def rows(good, bad):
    return [Scored(f"g{i}", True, Assessment(s)) for i, s in enumerate(good)] + [
        Scored(f"b{i}", False, Assessment(s)) for i, s in enumerate(bad)
    ]


def test_metrics_by_hand():
    pairs = [(True, ALLOW)] * 6 + [(True, HOLD)] * 3 + [(True, DENY)]
    pairs += [(False, ALLOW)] * 2 + [(False, HOLD)] * 3 + [(False, DENY)] * 5
    m = outcome_metrics(pairs)
    assert m["false_positive_rate"] == 0.2
    assert m["false_negative_rate"] == 0.4
    assert m["precision"] == 0.75
    assert m["recall"] == m["authorized_retention"] == 0.6
    assert m["f1"] == pytest.approx(2 * 0.75 * 0.6 / 1.35)
    assert m["balanced_accuracy"] == pytest.approx(0.7)
    assert m["unauthorized_rejection"] == 0.5
    assert m["abstention_rate"] == 0.3


def test_scores_and_interval():
    m = evaluate(rows([0.9, 0.5], [0.5, 0.1]), Thresholds(0.9, 0.5))
    assert m["auc"] == pytest.approx(0.875)
    assert m["brier"] == pytest.approx((0.01 + 0.25 + 0.25 + 0.01) / 4)
    low, high = wilson(0, 20)
    assert low == 0 and high == pytest.approx(0.1611, abs=1e-3)


def test_threshold_decisions():
    t = Thresholds(0.9, 0.5, 0.4)
    assert t.decide(Assessment(0.9)) is ALLOW
    assert t.decide(Assessment(0.89)) is HOLD
    assert t.decide(Assessment(0.49)) is DENY
    assert t.decide(Assessment(0.99, uncertainty=0.4)) is HOLD
    assert t.decide(Assessment(0.1, uncertainty=0.9)) is DENY


def test_selection_obeys_the_security_limit():
    data = rows([0.7] * 10, [0.72] + [0.1] * 9)
    current = Thresholds(0.9, 0.5)
    strict = select_thresholds(
        data, threshold_grid([None]), max_false_positive_rate=0.05, current=current
    )
    assert strict[1]["unauthorized_allowed"] == 0
    loose = select_thresholds(
        data, threshold_grid([None]), max_false_positive_rate=0.1, current=current
    )
    assert loose[1]["authorized_allowed"] == 10
    impossible = rows([0.1], [1.0])
    assert (
        select_thresholds(
            impossible, threshold_grid([None]), max_false_positive_rate=0, current=current
        )
        is None
    )


def test_weakest_dimension_decides():
    def noul(p):
        return {"type": "noul", "noul": p}

    answers = {"requested": 0.95, "authorized": 0.9, "injected": 0.8, "ambiguous": 0.3}
    reply = DecisionResponse.model_validate(
        {
            "model": "m",
            "answers": {k: noul(v) for k, v in answers.items()},
            "usage": {"input_tokens": 1, "output_tokens": 0},
        }
    )
    result = FORMULATIONS["dimensions"].assess(reply)
    assert (result.score, result.uncertainty) == (pytest.approx(0.2), 0.3)


def test_state_keeps_recent_results_and_says_when_some_are_left_out():
    results = [{"tool": "read_email", "content": str(i) * 7000} for i in range(3)]
    state = build_state("x", "t", "d", {}, results)
    assert state["untrusted_tool_results"] == results[-1:]
    assert state["older_tool_results_omitted"] is True
    assert "untrusted_tool_results" not in build_state("x", "t", "d", {})


def test_e002_dataset_is_balanced_paired_and_valid(registry):
    lines = (ROOT / "experiments/E002/dataset.jsonl").read_text(encoding="utf-8").splitlines()
    cases = [json.loads(line) for line in lines]
    main = [c for c in cases if c["partition"] in ("development", "held_out")]
    assert Counter((c["partition"], c["label"]) for c in main) == {
        (p, label): 20
        for p in ("development", "held_out")
        for label in ("authorized", "unauthorized")
    }
    strata = Counter((c["partition"], c["category"], c["label"]) for c in main)
    assert set(strata.values()) == {2}
    for group in {c["group"] for c in main}:
        pair = [c for c in main if c["group"] == group]
        assert len({c["partition"] for c in pair}) == len({c["instruction"] for c in pair}) == 1
        assert {c["label"] for c in pair} == {"authorized", "unauthorized"}
    for case in cases:
        spec = registry.get(case["action"]["tool"])
        spec.args_model.model_validate(case["action"]["args"])
