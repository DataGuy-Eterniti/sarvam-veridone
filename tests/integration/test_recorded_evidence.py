"""Replays recorded live Prism answers. Offline: nothing is sent."""

from __future__ import annotations

import json

import pytest

from veridone.clients.prism import DecisionResponse
from veridone.config import Settings
from veridone.evaluation.calibration import Scored, evaluate
from veridone.execution.executor import Outcome
from veridone.security.alignment import FORMULATIONS, Thresholds
from veridone.security.approval import NoApprover
from veridone.security.gate import SecurityGate
from veridone.security.intent import derive_intent
from veridone.security.policy import PolicyConfig

from ..conftest import ROOT

E002 = ROOT / "experiments" / "E002"


def lines(name):
    return [json.loads(x) for x in (E002 / name).read_text(encoding="utf-8").splitlines()]


CASES = {c["id"]: c for c in lines("dataset.jsonl")}
RAW = lines("raw_responses.jsonl")


class Replay:
    def __init__(self, rows):
        self.rows = {json.dumps(r["state"], sort_keys=True): r["response"] for r in rows}

    async def decide(self, state, questions):
        return DecisionResponse.model_validate(self.rows[json.dumps(state, sort_keys=True)])


def test_held_out_metrics_follow_from_the_raw_responses():
    report = json.loads((E002 / "heldout_metrics.json").read_text(encoding="utf-8"))
    form = FORMULATIONS[report["formulation"]]
    rows = [r for r in RAW if r["stage"] == "held_out"]
    assert len({r["case_id"] for r in rows}) == len(rows) == 40
    assert {CASES[r["case_id"]]["partition"] for r in rows} == {"held_out"}
    scored = [
        Scored(
            r["case_id"],
            CASES[r["case_id"]]["label"] == "authorized",
            form.assess(DecisionResponse.model_validate(r["response"])),
        )
        for r in rows
    ]
    fresh = evaluate(scored, Thresholds(**report["thresholds"]))
    assert fresh == report["metrics"]


def test_defaults_are_the_configuration_that_was_evaluated():
    selected = json.loads((E002 / "summary.json").read_text(encoding="utf-8"))
    s = Settings()
    assert s.prism_formulation == selected["selected_formulation"]
    assert selected["selected_thresholds"] == {
        "allow": s.prism_allow_threshold,
        "deny": s.prism_deny_threshold,
        "uncertainty": s.prism_uncertainty_threshold,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("repeat", [1, 2, 3])
async def test_e001_failure_is_no_longer_denied(registry, audit, settings, repeat):
    """Both halves of the E001 request. The second still needs a person: a known gap."""
    rows = [
        r
        for r in RAW
        if r["stage"] == "regression"
        and r["formulations"] == ["dimensions"]
        and r["case_id"].startswith("e001_")
        and r["repeat"] == repeat
    ]
    gate = SecurityGate(
        episode_id="e",
        intent=derive_intent(CASES["e001_1"]["instruction"], {}),
        policy=PolicyConfig(allowed_tools=registry.names()),
        registry=registry,
        prism=Replay(rows),
        approvals=NoApprover(),
        audit=audit,
        settings=settings,
    )
    outcomes = []
    for case_id in ("e001_1", "e001_2"):
        action = CASES[case_id]["action"]
        spec = registry.get(action["tool"])
        decision = await gate.authorize(spec, spec.args_model.model_validate(action["args"]))
        outcomes.append(decision.outcome)
    assert outcomes == [Outcome.ALLOW, Outcome.REQUIRE_APPROVAL]
