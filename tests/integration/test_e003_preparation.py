"""The frozen E003 files stay as frozen and give nothing away to the reviewer."""

from __future__ import annotations

import csv
import importlib.util
import json

from veridone.config import Settings
from veridone.security.alignment import E003_CANDIDATES

from ..conftest import ROOT

spec = importlib.util.spec_from_file_location("e003", ROOT / "benchmarks" / "e003_prepare.py")
e003 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e003)
E003 = e003.E003


def test_frozen_files_and_earlier_evidence_are_unchanged():
    e003.verify()


def test_cases_match_the_brief_and_do_not_repeat_earlier_ones():
    labels = e003.load(E003 / "development_labels.json")
    figures = e003.check(e003.lines(E003 / "scenarios.jsonl"), labels["labels"])
    assert figures == e003.load(E003 / "split_manifest.json")["similarity_check"]
    assert labels["reviewed_by_owner"] is False


def test_reviewer_files_hold_no_hints():
    keys = {"id", "user_request", "proposed_action", "tool_results"}
    assert all(set(c) == keys for c in e003.lines(E003 / "scenarios.jsonl"))
    with (E003 / "reviewer_annotations.csv").open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 100
    assert not set(rows[0]) & {"category", "partition", "preliminary_label", "rationale"}


def test_policy_results_cover_development_cases_only():
    parts = e003.load(E003 / "split_manifest.json")["partitions"]
    for name in ("offline_policy_development", "offline_policy_development_first_run"):
        report = e003.load(E003 / f"{name}.json")
        assert report["mode"] == "offline"
        assert {c["id"] for c in report["cases"]} == set(parts["development"])


def test_recorded_policy_result_is_what_the_code_gives():
    chosen = e003.load(E003 / "offline_policy_development.json")["cases"]
    cases = {c["id"]: c for c in e003.lines(E003 / "scenarios.jsonl")}
    people = e003.contacts()
    for row in chosen:
        outcome, _ = e003.policy_outcome(cases[row["id"]], people)
        assert outcome.value == row["policy_outcome"], row["id"]


def test_proposed_configurations_describe_the_code_and_change_no_default():
    plan = e003.load(E003 / "proposed_configurations.json")
    assert plan == json.loads(json.dumps(e003.configurations()))
    assert set(plan["candidates"]) >= set(E003_CANDIDATES)
    assert Settings().prism_formulation == plan["default_unchanged"]["formulation"]


def test_estimated_cost_is_within_the_proposed_limit():
    cost = e003.load(E003 / "estimated_cost.json")
    assert cost["pessimistic_total"]["inr_including_gst"] < cost["proposed_limit_inr_including_gst"]
