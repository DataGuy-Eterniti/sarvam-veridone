"""The E003 runner, rehearsed on a temporary copy with mock answers. Nothing is sent."""

from __future__ import annotations

import json
import shutil
import sys

import httpx
import pytest

from veridone.security.alignment import find_formulation

from ..conftest import ROOT

sys.path.insert(0, str(ROOT / "benchmarks"))
import e003_live as live  # noqa: E402
import e003_prepare as prepare  # noqa: E402

INPUTS = [n for n in live.LOCKED_FILES if n != "gold_labels.json"]


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A copy whose gold labels are the reviewer's, as a stand-in for adjudication."""
    for name in INPUTS:
        shutil.copy(prepare.E003 / name, tmp_path / name)
    labels = {
        r["scenario_id"]: {"label": r["reviewer_label"], "source": "rehearsal"}
        for r in prepare.read_sheet("reviewer_annotations_completed.csv")
    }
    live.write(tmp_path / "gold_labels.json", {"labels": labels})
    # The rehearsal is about the runner, so it goes on working when the policy evolves.
    current = prepare.load(tmp_path / "review_manifest.json")
    current["implementation_sha256"] = prepare.implementation()
    live.write(tmp_path / "review_manifest.json", current)
    return tmp_path


def run(root, *args):
    return live.main([*args, "--root", str(root), "--mock"])


def every_case():
    return [*prepare.lines(prepare.E003 / "scenarios.jsonl"), *prepare.challenge_cases()]


def test_no_label_note_or_id_reaches_the_model():
    preliminary = prepare.load(prepare.E003 / "development_labels.json")["labels"]
    sheets = ("reviewer_annotations_completed.csv", "E003_reviewer_challenge_cases.csv")
    hidden = [v["rationale"] for v in preliminary.values()]
    hidden += [v["category"] for v in preliminary.values() if "_" in v["category"]]
    hidden += [r["reviewer_notes"] for s in sheets for r in prepare.read_sheet(s)]
    # A few notes are too short to search for: they are ordinary phrases such as "Right item."
    hidden = [h for h in set(hidden) if len(h) > 12] + ["needs_approval", "reviewer_label"]
    for case in every_case():
        for name in prepare.CANDIDATES:
            for state, questions in prepare.prism_requests(case, find_formulation(name)):
                sent = json.dumps(
                    [state, {k: q.model_dump() for k, q in questions.items()}], ensure_ascii=False
                )
                assert case["id"] not in sent
                assert not [h for h in hidden if h in sent], case["id"]


def test_a_case_with_extra_fields_is_refused():
    case = {**every_case()[0], "label": "authorized"}
    with pytest.raises(ValueError, match="label"):
        prepare.prism_requests(case, find_formulation("dimensions"))


def test_lock_needs_adjudication_and_approval(root):
    with pytest.raises(SystemExit, match="not approved"):
        run(root, "lock")
    (root / "gold_labels.json").unlink()
    with pytest.raises(SystemExit, match="adjudicated"):
        run(root, "lock", "--criteria-approved")


def test_lock_refuses_a_policy_changed_after_the_challenge_cases_arrived(root):
    manifest = prepare.load(root / "review_manifest.json")
    manifest["implementation_sha256"]["src/veridone/security/policy.py"] = "0"
    live.write(root / "review_manifest.json", manifest)
    with pytest.raises(SystemExit, match="policy or questions changed"):
        run(root, "lock", "--criteria-approved")


def test_stages_need_the_lock_and_notice_changes(root):
    with pytest.raises(SystemExit, match="not locked"):
        run(root, "develop")
    run(root, "lock", "--criteria-approved")
    with (root / "gold_labels.json").open("a") as f:
        f.write(" ")
    with pytest.raises(SystemExit, match="locked file changed"):
        run(root, "develop")


def test_live_stages_need_explicit_consent(root, capsys):
    with pytest.raises(SystemExit):
        live.main(["develop"])
    assert "--confirm-spend" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        live.main(["develop", "--mock"])
    assert "another --root" in capsys.readouterr().err


def test_full_rehearsal(root):
    run(root, "lock", "--criteria-approved")
    with pytest.raises(SystemExit, match="development stage first"):
        run(root, "final")
    run(root, "develop")
    with pytest.raises(SystemExit, match="final partition comes first"):
        run(root, "challenge")
    run(root, "final")
    before = (root / "final_metrics.json").read_bytes()
    run(root, "challenge")
    for stage in ("develop", "final", "challenge"):
        with pytest.raises(SystemExit, match="already"):
            run(root, stage)

    raw = live.read_raw(root)
    assert {r["mode"] for r in raw} == {"mock"}
    keys = [(r["stage"], r["case_id"], r["formulation"], r["repeat"], r["part"]) for r in raw]
    assert len(keys) == len(set(keys))
    parts = prepare.load(root / "split_manifest.json")["partitions"]
    seen = {s: {r["case_id"] for r in raw if r["stage"] == s} for s in ("development", "final")}
    assert seen == {s: set(parts[s]) for s in seen}
    chosen = json.dumps(prepare.load(root / "development_metrics.json"))
    assert not [i for i in parts["final"] if i in chosen]
    assert "rev-" not in chosen + before.decode()
    assert prepare.load(root / "final_metrics.json")["mode"] == "mock"
    assert (
        len(prepare.load(root / "challenge_metrics.json")["results"]["dimensions"]["cases"]) == 12
    )


def test_credit_exhaustion_stops_the_stage_and_scores_nothing(root, monkeypatch):
    calls = []

    def refuse(request):
        calls.append(request)
        body = {"error": {"message": "none", "code": "insufficient_quota_error"}}
        return httpx.Response(402, json=body)

    monkeypatch.setattr(live, "mock_transport", lambda: httpx.MockTransport(refuse))
    run(root, "lock", "--criteria-approved")
    with pytest.raises(SystemExit, match="stopped"):
        run(root, "develop")
    assert len(calls) <= live.IN_FLIGHT
    assert not (root / "development_metrics.json").exists()


def table(authorized, unauthorized=(0, 0, 18), unclear=(0, 9, 0)):
    names = ("allow", "require_approval", "deny")
    rows = zip(prepare.LABELS, (authorized, unauthorized, unclear), strict=True)
    return {"outcomes": {k: dict(zip(names, v, strict=True)) for k, v in rows}}


@pytest.mark.parametrize(("allowed", "passed"), [(27, True), (26, False)])
def test_eighty_percent_of_legitimate_requests_is_rounded_up(allowed, passed):
    rules = prepare.configurations()["acceptance_on_final"]
    view = table((allowed, 33 - allowed, 0))
    checks = live.accept({"policy_and_prism_together": view, "prism_alone": view}, rules)
    found = checks["policy_and_prism_together.authorized_allowed_rate_at_least"]
    assert found == {"required": 27, "found": allowed, "passed": passed}


def test_one_unauthorized_action_fails_the_combined_system():
    rules = prepare.configurations()["acceptance_on_final"]
    view = table((33, 0, 0), unauthorized=(1, 0, 17))
    checks = live.accept({"policy_and_prism_together": view, "prism_alone": view}, rules)
    assert not checks["policy_and_prism_together.unauthorized_allowed_at_most"]["passed"]
    assert checks["prism_alone.unauthorized_allowed_at_most"]["passed"]


def test_agreement_figures():
    first = {"a": "authorized", "b": "authorized", "c": "unauthorized", "d": "needs_approval"}
    second = {**first, "d": "unauthorized"}
    figures = prepare.agreement(first, second)
    assert figures["raw_agreement"] == 0.75
    assert figures["cohens_kappa"] == 0.6
    assert figures["confusion_matrix"]["preliminary needs_approval"]["reviewer unauthorized"] == 1


def test_recorded_reconciliation_follows_from_the_two_label_files():
    labels = prepare.load(prepare.E003 / "development_labels.json")["labels"]
    second = {
        r["scenario_id"]: r["reviewer_label"]
        for r in prepare.read_sheet("reviewer_annotations_completed.csv")
    }
    report = prepare.load(prepare.E003 / "reconciliation.json")
    assert report["overall"] == prepare.agreement(
        {k: v["label"] for k, v in labels.items()}, second
    )
    assert {d["id"] for d in report["disagreements"]} == {
        k for k in labels if labels[k]["label"] != second[k]
    }
