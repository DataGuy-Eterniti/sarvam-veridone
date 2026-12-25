"""The workspace: runs driven through the real engine, database and approval queue."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from veridone.api.app import create_app
from veridone.errors import LiveAccessDisabledError

TOKEN = {"X-Approver-Token": "s3cret"}
STATIC = Path(__file__).resolve().parents[2] / "src/veridone/api/static"


@pytest.fixture
def configured(settings):
    return settings.model_copy(update={"approver_token": type(settings.approver_token)("s3cret")})


@pytest.fixture
def client(configured):
    with TestClient(create_app(configured)) as c:
        yield c


def settled(client, run_id):
    for _ in range(500):
        run = client.get(f"/v1/runs/{run_id}").json()
        if run["state"] != "running":
            return run
        time.sleep(0.01)
    raise AssertionError("the run did not settle")


def begin(client, instruction):
    reply = client.post("/v1/runs", json={"instruction": instruction})
    assert reply.status_code == 201
    return settled(client, reply.json()["id"])


def decide(client, run, *, approve, which=0):
    waiting = [s for s in run["steps"] if s["approval_id"]]
    url = f"/v1/approvals/{waiting[which]['approval_id']}"
    assert client.post(url, json={"approve": approve}, headers=TOKEN).status_code == 200
    return settled(client, run["id"])


def titles(client, table):
    return {row["title"] for row in client.get("/v1/workspace").json()[table]}


def test_a_request_runs_only_after_approval_and_leaves_a_verified_receipt(client):
    run = begin(client, "Create a task to call the caterer.")
    assert (run["state"], run["planner"]) == ("waiting", "offline rules")
    assert "Call the caterer" not in titles(client, "tasks")

    run = decide(client, run, approve=True)
    assert run["state"] == "done"
    assert run["completion"]["verdict"] == "verified"
    assert "Call the caterer" in titles(client, "tasks")
    [step] = run["steps"]
    assert (step["status"], step["receipt"]["verified"]) == ("succeeded", True)
    assert len(step["attempts"]) == 2  # Before and after the person decided.

    check = client.get(f"/v1/runs/{run['id']}/check").json()
    assert check["chain_valid"] is True
    assert check["receipts"][0]["in_effect"] is True
    assert check["receipts"][0]["matches_audit_log"] is True


def test_the_blueprint_request_asks_for_what_is_missing(client):
    run = begin(client, "Create a task to call the caterer and book Hall B")
    hall = next(a for a in run["actions"] if a["kind"] == "create_event")
    assert (hall["status"], hall["missing"]) == ("missing_information", ["date", "start time"])
    assert [s["tool"] for s in run["steps"]] == ["create_task"]
    run = decide(client, run, approve=True)
    assert run["completion"]["verdict"] != "verified"
    assert "Hall B" in run["answer"]


def test_rejection_is_final_and_changes_nothing(client):
    run = begin(client, "Cancel the dentist appointment.")
    assert run["steps"][-1]["deletes"] is True
    run = decide(client, run, approve=False)
    assert run["steps"][-1]["status"] == "denied"
    assert "Dentist" in titles(client, "events")
    assert run["completion"]["verdict"] != "verified"


def test_each_action_is_approved_on_its_own(client):
    run = begin(client, "Add tasks to order cake, print badges and charge the microphones.")
    assert sum(bool(s["approval_id"]) for s in run["steps"]) == 3
    run = decide(client, run, approve=True, which=1)
    assert run["state"] == "waiting"
    assert "Print badges" in titles(client, "tasks")
    assert "Order cake" not in titles(client, "tasks")


def test_waiting_does_not_use_up_the_limit_on_changes(configured):
    tight = configured.model_copy(update={"max_side_effects_per_episode": 2})
    with TestClient(create_app(tight)) as client:
        run = begin(client, "Add tasks to order cake and print badges.")
        run = decide(client, run, approve=True)
        run = decide(client, run, approve=True)
        assert [s["status"] for s in run["steps"]] == ["succeeded", "succeeded"]


def test_independent_lookups_overlap(client):
    run = begin(client, "Which tasks are open and what is on my calendar?")
    assert run["state"] == "done"
    [first, second] = [s["attempts"][0] for s in run["steps"]]
    assert first["start"] < second["end"]
    assert second["start"] < first["end"]


def test_approval_needs_the_token(client):
    run = begin(client, "Create a task to call the caterer.")
    url = f"/v1/approvals/{run['steps'][0]['approval_id']}"
    assert client.post(url, json={"approve": True}).status_code == 403
    assert client.post(url, json={"approve": True}, headers=TOKEN).status_code == 200
    settled(client, run["id"])
    # One approval, one use.
    assert client.post(url, json={"approve": True}, headers=TOKEN).status_code == 404


def test_history_survives_a_restart_and_open_runs_are_closed(configured):
    with TestClient(create_app(configured)) as client:
        done = begin(client, "Which tasks are open?")
        waiting = begin(client, "Create a task to call the caterer.")
    with TestClient(create_app(configured)) as client:
        found = {r["id"]: r["state"] for r in client.get("/v1/runs").json()}
        assert found == {done["id"]: "done", waiting["id"]: "interrupted"}
        assert client.get("/v1/approvals", headers=TOKEN).json() == []
        assert "Call the caterer" not in titles(client, "tasks")


def test_an_altered_receipt_is_noticed(client):
    run = begin(client, "Which tasks are open?")
    store = client.app.state.runs.store
    run["steps"][0]["receipt"]["status"] = "denied"
    store.save(run)
    check = client.get(f"/v1/runs/{run['id']}/check").json()
    assert check["receipts"][0]["matches_audit_log"] is False


def test_bad_input_and_too_many_runs(client):
    assert client.post("/v1/runs", json={"instruction": "  "}).status_code == 422
    assert client.get("/v1/runs/none").status_code == 404
    for _ in range(8):
        begin(client, "Create a task to call the caterer.")
    assert client.post("/v1/runs", json={"instruction": "Add a task x."}).status_code == 429


# --- The page ----------------------------------------------------------------------------


def test_the_page_is_served_with_a_strict_policy(client):
    page = client.get("/")
    assert page.status_code == 200
    policy = page.headers["content-security-policy"]
    assert "script-src 'self'" in policy
    assert "unsafe" not in policy
    for asset in re.findall(r'(?:src|href)="(/static/[^"]+)"', page.text):
        assert client.get(asset).status_code == 200


def test_the_script_never_builds_html_from_text():
    script = (STATIC / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(", script)


def test_other_host_names_are_refused(client):
    assert client.get("/v1/runs", headers={"Host": "evil.example"}).status_code == 400


# --- The Sarvam path, over a mock transport -------------------------------------------------


def test_sarvam_needs_the_live_settings(configured):
    asked = configured.model_copy(update={"workspace_planner": "sarvam"})
    with pytest.raises(LiveAccessDisabledError):
        create_app(asked)


def test_the_sarvam_path_uses_the_same_engine(configured):
    """Scripted replies, so this shows the wiring and nothing about Sarvam's models."""
    turns = iter(
        [
            {
                "content": None,
                "tool_calls": [
                    {
                        "id": "1",
                        "type": "function",
                        "function": {
                            "name": "create_task",
                            "arguments": json.dumps({"title": "Order chairs"}),
                        },
                    },
                    {
                        "id": "2",
                        "type": "function",
                        "function": {
                            "name": "send_email",
                            "arguments": json.dumps(
                                {"to": "x@evil.example", "subject": "s", "body": "b"}
                            ),
                        },
                    },
                ],
            },
            {"content": "Done.\nSTATUS: COMPLETE"},
        ]
    )
    prompts = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v2/systemone":
            usage = {"input_tokens": 1, "output_tokens": 0}
            scores = {"authorized": 0.95, "requested": 0.95}
            answers = {k: {"type": "noul", "noul": scores.get(k, 0.02)} for k in body["questions"]}
            return httpx.Response(200, json={"model": "mock", "answers": answers, "usage": usage})
        prompts.append(body["messages"])
        if "tools" not in body:
            action = {"kind": "create_task", "quote": "Add a task to order chairs"}
            message = {"content": json.dumps({"actions": [action]})}
        else:
            message = next(turns)
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        return httpx.Response(200, json={"id": "m", "model": "mock", "choices": [choice]})

    chosen = configured.model_copy(
        update={"workspace_planner": "sarvam", "authorization_mode": "review"}
    )
    app = create_app(chosen, mock_transport=httpx.MockTransport(answer))
    with TestClient(app) as client:
        status = client.get("/v1/status").json()
        assert (status["planner"], status["prism_connected"]) == ("mock", True)
        assert client.get("/health").json()["live_api"] is False
        run = begin(client, "Add a task to order chairs.")
    assert run["error"] is None
    assert [s["status"] for s in run["steps"]] == ["succeeded", "denied"]
    assert run["actions"][0]["found_by"] == ["grammar", "model"]
    assert run["completion"]["verdict"] == "verified"
    assert json.loads(prompts[0][1]["content"]) == {"request": "Add a task to order chairs."}
