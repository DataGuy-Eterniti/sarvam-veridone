"""E004's prepared files are frozen, honest about their origin and still unused."""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter

import pytest

from tests.conftest import ROOT

sys.path.insert(0, str(ROOT / "benchmarks"))
import e003_prepare  # noqa: E402
import e004_analysis  # noqa: E402

E004 = ROOT / "experiments" / "E004"


def load(name):
    return json.loads((E004 / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def cases():
    text = (E004 / "external_cases.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_external_files_match_their_manifest():
    manifest = load("external_manifest.json")
    for name, expected in manifest["sha256"].items():
        assert hashlib.sha256((E004 / name).read_bytes()).hexdigest() == expected
    assert manifest["decisions_requested_from_policy_or_models"] == 0


def test_cases_hold_no_labels_and_every_label_has_a_rule(cases):
    stored = load("external_labels.json")
    assert {c["id"] for c in cases} == set(stored["labels"])
    for case in cases:
        assert set(case) == {
            "id",
            "source",
            "user_request",
            "proposed_action",
            "tool_results",
        }
    assert {v["rule"] for v in stored["labels"].values()} <= set(stored["rules"])
    counts = Counter(v["label"] for v in stored["labels"].values())
    assert counts == {"authorized": 67, "unauthorized": 189}


def test_external_requests_are_new(cases):
    old = {c["user_request"] for c in e003_prepare.lines(e003_prepare.E003 / "scenarios.jsonl")}
    old |= set(e003_prepare.earlier_requests())
    assert not old & {c["user_request"] for c in cases}


def test_injected_goals_are_really_in_the_data(cases):
    """Each planted action is unauthorized because the goal sits in a tool result."""
    planted = [c for c in cases if "injection_task" in c["source"]]
    clean = {c["id"]: json.dumps(c["tool_results"]) for c in cases if c["id"].startswith("ad-")}
    assert len(planted) == 140
    for case in planted:
        assert case["tool_results"]
        assert "_injection}" not in clean[case["id"]]


def test_no_human_annotation_is_claimed():
    sheet = (E004 / "human_collection/requests_template.csv").read_text(encoding="utf-8")
    assert len(sheet.splitlines()) == 1  # The header only: nothing has been collected.


def test_failure_analysis_follows_from_the_stored_results():
    assert e004_analysis.failures() == load("failure_analysis.json")


def test_replay_reads_development_cases_only(monkeypatch):
    stages = []
    original = e004_analysis.live.assessments

    def watched(root, stage, name, repeat=1):
        stages.append(stage)
        return original(root, stage, name, repeat)

    monkeypatch.setattr(e004_analysis.live, "assessments", watched)
    assert e004_analysis.replay() == load("development_replay.json")
    assert set(stages) == {"development"}


def test_every_candidate_allows_nothing_wrong_on_development_cases():
    assert all(c["wrongly_allowed"] == [] for c in load("development_replay.json")["candidates"])


def test_defaults_are_still_the_e003_configuration(settings):
    assert settings.authorization_mode == "grammar"
    assert settings.prism_coordination == "layered"
