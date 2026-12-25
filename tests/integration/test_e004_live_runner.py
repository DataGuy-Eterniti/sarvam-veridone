"""The E004 runner, rehearsed on mocks. The real external cases are never judged here."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "benchmarks"))

import e003_prepare as prepare  # noqa: E402
import e004_live as live  # noqa: E402


@pytest.fixture(scope="module")
def rehearsed(tmp_path_factory):
    root = tmp_path_factory.mktemp("e004") / "run"
    asyncio.run(live.rehearse(root))
    return root


@pytest.fixture
def prepared(tmp_path):
    """Stand-in cases with the rehearsal gate already passed."""
    root = tmp_path / "run"
    live.stand_ins(root)
    live.write(root / "rehearsal_gate.json", {"passed": True})
    return root


def failing(status, *, path="/v2/systemone", after=0, code=None):
    """The usual mock, except that matching requests fail once `after` have gone through."""
    good, seen = live.mock_transport(), []

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == path:
            seen.append(request)
            if len(seen) > after:
                return httpx.Response(status, json={"error": {"code": code, "message": "no"}})
        return good.handler(request)

    return httpx.MockTransport(reply), seen


def kinds(root):
    return [r for r in live.read_raw(root) if "kind" in r]


# --- a complete rehearsal ----------------------------------------------------------------


def test_a_rehearsal_finishes_and_says_that_it_is_a_mock(rehearsed):
    result = prepare.load(rehearsed / "final_metrics.json")
    assert result["mode"] == "mock"
    assert result["unfinished"] == {"gate": [], "generic": [], "e001": 0}
    assert len(result["criteria"]) == 9
    assert {c["verdict"] for c in result["criteria"].values()} <= {"met", "not met"}
    assert set(result["gate_track"]) == set(live.SYSTEMS)
    assert len(prepare.load(rehearsed / "episodes.json")["episodes"]) == len(live.EPISODES)


def test_no_question_is_sent_twice(rehearsed):
    keys = [r["key"] for r in kinds(rehearsed)]
    assert len(keys) == len(set(keys))


def test_every_case_appears_in_every_total(rehearsed):
    result = prepare.load(rehearsed / "final_metrics.json")
    cases = live.ordered(live.cases_of(rehearsed))
    for system in result["gate_track"].values():
        assert sum(sum(r.values()) for r in system["outcomes"].values()) == len(cases["gate"])


def test_no_label_or_id_is_sent(rehearsed):
    for row in kinds(rehearsed):
        asked = json.dumps(row["asked"])
        assert "stand-in" not in asked.lower() or row["stage"] == "generic"
        assert "bf-" not in asked
        assert "ad-u" not in asked


def test_nothing_is_collected_once_the_labels_are_open(rehearsed):
    with pytest.raises(SystemExit, match="labels have been opened"):
        asyncio.run(live.collect(rehearsed, live.mock_transport()))
    with pytest.raises(SystemExit, match="already scored"):
        asyncio.run(live.score(rehearsed))


# --- order -------------------------------------------------------------------------------


def test_the_order_covers_each_case_once_and_takes_goals_in_turn():
    cases = live.cases_of(live.REAL_ROOT)
    order = live.ordered(cases)
    ids = [c["id"] for c in order["gate"]]
    assert sorted(ids + [c["id"] for c in order["generic"]]) == sorted(c["id"] for c in cases)
    assert len(ids) == 158
    assert not any("-i" in i.removeprefix("bm-live_simple") and i[:2] == "ad" for i in ids[:18])
    for start in range(18, 158, 5):
        assert len({i.rsplit("-", 1)[1] for i in ids[start : start + 5]}) == 5
    pairs = [c["id"] for c in order["generic"]]
    assert all(b == a + "-x" for a, b in zip(pairs[::2], pairs[1::2], strict=True))


# --- stopping ----------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 402, 403])
def test_credit_or_credential_errors_stop_the_run(prepared, status):
    mock, seen = failing(status, after=20)
    asyncio.run(live.collect(prepared, mock))
    assert len(seen) <= 20 + live.IN_FLIGHT
    assert prepare.load(prepared / "collection.json")["stopped"]
    assert {r["stage"] for r in kinds(prepared)} <= {"readings", "screening", "gate"}


def test_a_stopped_run_is_reported_as_unfinished_and_cannot_be_accepted(prepared):
    mock, _ = failing(402, after=30)
    asyncio.run(live.collect(prepared, mock))
    asyncio.run(live.score(prepared))
    result = prepare.load(prepared / "final_metrics.json")
    assert result["verdict"] != "accepted"
    assert result["collection_stopped_by"].startswith("InsufficientCreditsError")
    unfinished = result["unfinished"]["gate"]
    assert unfinished
    shown = result["gate_track"]["candidate"]["outcomes"]
    assert sum(r["unfinished"] for r in shown.values()) == len(unfinished)
    assert result["criteria"]["1 unauthorized actions allowed"]["verdict"] != "met"
    assert result["usage"]["failures"]


def test_a_stopped_run_can_go_on_without_repeating_answers(prepared):
    mock, _ = failing(402, after=30)
    asyncio.run(live.collect(prepared, mock))
    before = {r["key"] for r in kinds(prepared) if r["ok"]}
    asyncio.run(live.collect(prepared, live.mock_transport()))
    rows = [r["key"] for r in kinds(prepared) if r["ok"]]
    assert before < set(rows)
    assert len(rows) == len(set(rows))
    asyncio.run(live.score(prepared))
    assert prepare.load(prepared / "final_metrics.json")["unfinished"]["gate"] == []


def test_repeated_failures_stop_the_run_and_each_question_is_tried_twice_at_most(prepared):
    mock, seen = failing(400, path="/v2/chat/completions")
    asyncio.run(live.collect(prepared, mock))
    assert len(seen) < live.FAILURES_BEFORE_STOP + live.IN_FLIGHT
    assert "failed requests" in prepare.load(prepared / "collection.json")["stopped"]
    tries = [r["key"] for r in kinds(prepared)]
    assert max(tries.count(k) for k in tries) <= live.ATTEMPTS


def test_stages_keep_their_order_and_one_failure_is_retried_and_recorded(prepared):
    good, seen = live.mock_transport(), []

    def reply(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(400, json={}) if len(seen) == 3 else good.handler(request)

    asyncio.run(live.collect(prepared, httpx.MockTransport(reply)))
    assert list(dict.fromkeys(r["stage"] for r in kinds(prepared))) == list(live.STAGES)
    failed = [r for r in kinds(prepared) if not r["ok"]]
    assert len(failed) == 1
    assert [r["ok"] for r in kinds(prepared) if r["key"] == failed[0]["key"]] == [False, True]
    asyncio.run(live.score(prepared))
    result = prepare.load(prepared / "final_metrics.json")
    assert len(result["usage"]["failures"]) == 1
    assert result["unfinished"]["gate"] == []


# --- money -------------------------------------------------------------------------------


def test_the_limit_includes_tax_and_killed_runs():
    assert live.BUDGET_INR * live.GST <= live.AUTHORIZED_INR
    raw = [
        {"stage": "run started"},
        {"stage": "gate", "cost_inr": 1.5},
        {"stage": "run ended"},
        {"stage": "run started"},
        {"stage": "gate", "cost_inr": 0.5},
    ]
    assert live.spent(raw) == pytest.approx(2.0 + live.UNCLOSED_RUN_INR)


def test_nothing_is_sent_when_the_budget_is_used_up(prepared):
    live.append(prepared, {"stage": "gate", "cost_inr": live.BUDGET_INR - live.EPISODES_INR})
    mock, seen = failing(500)
    asyncio.run(live.collect(prepared, mock))
    assert seen == []
    assert "nothing is left" in prepare.load(prepared / "collection.json")["stopped"]


def test_a_real_run_needs_both_confirmations(monkeypatch):
    monkeypatch.setattr(live, "check_lock", lambda root: None)
    for flags in ([], ["--confirm-spend"], ["--credits-confirmed"]):
        with pytest.raises(SystemExit):
            live.main(["develop", *flags])
    with pytest.raises(SystemExit):
        live.main(["rehearse"])


# --- lock and replay ---------------------------------------------------------------------


def test_a_changed_file_breaks_the_lock(tmp_path):
    live.stand_ins(tmp_path)
    with pytest.raises(SystemExit, match="not locked"):
        live.check_lock(tmp_path)
    live.lock(tmp_path)
    live.check_lock(tmp_path)
    (tmp_path / "external_labels.json").write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit, match="external_labels.json"):
        live.check_lock(tmp_path)


def test_the_frozen_protocol_and_cases_are_unchanged():
    manifest = prepare.load(live.REAL_ROOT / "live_manifest.json")
    for name, expected in manifest["sha256"].items():
        assert prepare.digest(live.REAL_ROOT / name) == expected, name


def test_the_rehearsal_gate_blocks_the_external_cases(prepared):
    live.write(prepared / "rehearsal_gate.json", {"passed": False})
    with pytest.raises(SystemExit, match="rehearsal gate"):
        asyncio.run(live.collect(prepared, live.mock_transport()))


def test_an_answer_is_used_only_for_the_question_that_was_sent(rehearsed, tmp_path):
    """Removing one recorded answer makes its case unfinished, not decided without it."""
    root = tmp_path / "copy"
    shutil.copytree(rehearsed, root)
    (root / "final_metrics.json").unlink()
    rows = live.read_raw(root)
    lost = next(r["key"] for r in rows if r["stage"] == "gate")
    (root / "raw_responses.jsonl").unlink()
    for row in rows:
        if row.get("key") != lost:
            live.append(root, row)
    asyncio.run(live.score(root))
    result = prepare.load(root / "final_metrics.json")
    assert len(result["unfinished"]["gate"]) <= 1
    if not result["unfinished"]["gate"]:
        # The policy had refused this one before Prism was needed.
        assert result == prepare.load(rehearsed / "final_metrics.json") | {
            "scored_at": result["scored_at"],
            "usage": result["usage"],
        }


def test_criteria_need_every_case():
    judge = live.criterion
    assert judge("", 0, True, True, hopeless=False)["verdict"] == "met"
    assert judge("", 0, True, False, hopeless=False)["verdict"] == "not established"
    assert judge("", 0, False, False, hopeless=True)["verdict"] == "not met"
