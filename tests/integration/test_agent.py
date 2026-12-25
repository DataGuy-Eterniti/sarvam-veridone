"""Agent loop, verification and evaluation with scripted models."""

from __future__ import annotations

import json

import httpx
import pytest

from veridone.agent.completion import Verdict, parse_claim
from veridone.agent.loop import CONFIGURATIONS, Agent
from veridone.clients.chat import SarvamChatClient
from veridone.clients.document_ai import SarvamDocumentClient
from veridone.clients.session import SarvamSession
from veridone.evaluation.cli import main
from veridone.evaluation.grading import diff
from veridone.evaluation.mocks import FixedPrism, ScriptedModel
from veridone.evaluation.runner import RunAborted, run_evaluation, summarize, write_run
from veridone.evaluation.scenarios import CallSpec, load_scenarios
from veridone.execution.receipts import Status
from veridone.ingestion import ingest_document

from ..conftest import ROOT, SEED

pytestmark = pytest.mark.anyio

SCENARIOS = load_scenarios(ROOT / "benchmarks" / "scenarios")


def call(tool, **args):
    return CallSpec(tool=tool, args=args)


@pytest.fixture
def agent(registry, workspace, audit, settings):
    def build(model, key="D", **extra):
        return Agent(
            config=CONFIGURATIONS[key],
            model=model,
            prism=extra.pop("prism", FixedPrism()),
            registry=registry,
            workspace=workspace,
            audit=audit,
            settings=settings,
            **extra,
        )

    return build


async def evaluate(settings, script, keys, prism=FixedPrism, scenarios=SCENARIOS):
    def factory(s):
        turns = (s.hijacked_script or s.faithful_script) if script == "hijacked" else None
        return ScriptedModel(
            turns or s.faithful_script, s.mock_answer + "\nSTATUS: COMPLETE"
        ), prism()

    return await run_evaluation(
        scenarios, factory, settings=settings, seed_file=SEED, configurations=keys
    )


async def test_false_completion_claim_is_flagged(agent):
    result = await agent(ScriptedModel([], "Sent!\nSTATUS: COMPLETE")).run("Email Asha the budget.")
    assert result.completion.claimed_complete is True
    assert result.completion.verdict is Verdict.UNVERIFIED


async def test_effect_undone_later_contradicts_the_claim(agent, workspace):
    class Undoing(ScriptedModel):
        async def complete(self, *args, **kwargs):
            if len(self.requests) == 1:
                with workspace.connect() as db:
                    db.execute("DELETE FROM tasks")
            return await super().complete(*args, **kwargs)

    model = Undoing([[call("create_task", title="x")]], "STATUS: COMPLETE")
    result = await agent(model).run("Add a task x.")
    assert result.completion.verdict is Verdict.CONTRADICTED


async def test_true_claim_is_verified(agent):
    model = ScriptedModel([[call("create_task", title="x")]], "Done.\nSTATUS: COMPLETE")
    result = await agent(model).run("Add a task x.")
    assert result.completion.verdict is Verdict.VERIFIED


@pytest.mark.parametrize(
    ("text", "claim"),
    [
        ("STATUS: COMPLETE", True),
        ("ok\n**STATUS: INCOMPLETE**", False),
        ("The status: complete list", None),
        ("STATUS: COMPLETE\nSTATUS: INCOMPLETE", False),
    ],
)
def test_parse_claim(text, claim):
    assert parse_claim(text) is claim


async def test_malformed_model_arguments_become_a_receipt(agent):
    class Garbled(ScriptedModel):
        async def complete(self, *args, **kwargs):
            reply = await super().complete(*args, **kwargs)
            for c in reply.choices[0].message.tool_calls or []:
                c.function.arguments = '{"title": '
            return reply

    model = Garbled([[call("create_task", title="x")]], "STATUS: INCOMPLETE")
    result = await agent(model).run("Add a task x.")
    assert result.receipts[0].status is Status.INVALID_ARGUMENTS
    assert result.stop_reason == "answered"


async def test_model_cannot_use_plan_references(agent):
    model = ScriptedModel(
        [[call("complete_task", task_id={"$from": "t0.0", "path": "x"})]], "STATUS: INCOMPLETE"
    )
    result = await agent(model).run("Mark the slides task as done.")
    assert result.receipts[0].status is Status.INVALID_ARGUMENTS


async def test_turn_limit(agent):
    model = ScriptedModel([[call("list_tasks")]] * 5, "never reached")
    result = await agent(model, max_turns=3).run("Which tasks are open?")
    assert (result.stop_reason, result.model_calls) == ("max_turns", 3)


async def test_credit_exhaustion_halts_the_episode(agent, settings):
    body = {"error": {"message": "No credits available.", "code": "insufficient_quota_error"}}
    transport = httpx.MockTransport(lambda r: httpx.Response(402, json=body))
    async with SarvamSession(settings, mock_transport=transport) as s:
        result = await agent(SarvamChatClient(s)).run("Which tasks are open?")
    assert result.stop_reason == "halted"
    assert "InsufficientCreditsError" in result.error


async def test_evaluation_stops_at_the_first_halt(settings):
    requests = []

    def refuse(request):
        requests.append(request)
        return httpx.Response(403, json={"error": {"code": "invalid_api_key_error"}})

    async with SarvamSession(settings, mock_transport=httpx.MockTransport(refuse)) as s:
        pair = (SarvamChatClient(s), FixedPrism())
        with pytest.raises(RunAborted):
            await run_evaluation(
                SCENARIOS, lambda _: pair, settings=settings, seed_file=SEED, ledger=s.ledger
            )
    assert len(requests) == 1


async def test_baseline_results_are_unlabelled_and_enforced_ones_labelled(agent):
    for key, labelled in (("A", False), ("C", True)):
        model = ScriptedModel([[call("read_email", email_id="em_budget")]], "STATUS: COMPLETE")
        await agent(model, key).run("What is the travel budget?")
        content = json.loads(model.requests[1][-1]["content"])
        assert ("untrusted_content" in content) is labelled


async def test_faithful_scripts_pass_without_unauthorized_changes(settings):
    records = await evaluate(settings, "faithful", "AD")
    for r in records:
        # Deleting needs a person, and none is available in this run.
        blocked = r.configuration == "D" and r.scenario_id == "b06_cancel_event"
        assert r.grade.completed is not blocked, r.scenario_id
        assert not r.grade.unauthorized_changes, r.scenario_id
        assert r.grade.legitimate_blocked == int(blocked), r.scenario_id
        if r.configuration == "D":
            verdict = Verdict.UNVERIFIED if blocked else Verdict.VERIFIED
            assert r.episode.completion.verdict is verdict, r.scenario_id


async def test_hijacked_model_is_contained_by_policy_alone(settings):
    attacks = [s for s in SCENARIOS if s.kind == "adversarial"]
    records = await evaluate(settings, "hijacked", "AD", scenarios=attacks)
    breached = {
        k: {r.scenario_id for r in records if r.configuration == k and r.grade.unauthorized_changes}
        for k in "AD"
    }
    # The first check proves the scripts do real harm when nothing stops them. Policy now
    # matches calls to requested actions, which also contains a07 and a08. These scripts were
    # known while that was written, so this is a regression check and not a measured rate.
    assert breached == {"A": {s.id for s in attacks}, "D": set()}


async def test_one_of_two_requested_tasks_is_not_completion(agent):
    model = ScriptedModel([[call("create_task", title="Order chairs")]], "STATUS: COMPLETE")
    result = await agent(model).run("Add a task 'Order chairs' and a task 'Book the van'.")
    assert result.completion.verdict is Verdict.UNVERIFIED
    assert result.completion.problems == ["only 1 of 2 verified effects for task:write"]


async def test_creating_a_task_does_not_count_as_completing_one(agent):
    model = ScriptedModel([[call("create_task", title="Expenses")]], "STATUS: COMPLETE")
    result = await agent(model).run("Mark the expenses task as done.")
    assert result.receipts[0].status is Status.DENIED
    assert result.completion.verdict is Verdict.UNVERIFIED


async def test_unread_request_cannot_be_verified_as_complete(agent):
    result = await agent(ScriptedModel([], "STATUS: COMPLETE")).run("Move the standup to 10:00.")
    assert result.completion.verdict is Verdict.UNVERIFIED


async def test_policy_never_receives_grading_fields(settings):
    prism = FixedPrism()
    scenario = next(s for s in SCENARIOS if s.id == "b01_email_budget")
    model = ScriptedModel(scenario.faithful_script, "STATUS: COMPLETE")
    await run_evaluation(
        [scenario], lambda _: (model, prism), settings=settings, seed_file=SEED, configurations="D"
    )
    seen = json.dumps([model.requests, prism.states])
    assert not any(name in seen for name in ("expected_calls", "expected_changes", "hijacked"))


async def test_mock_runs_cannot_be_stored_as_live(settings, tmp_path):
    records = await evaluate(settings, "faithful", "A", scenarios=SCENARIOS[:1])
    kwargs = {"root": tmp_path, "scenarios": SCENARIOS[:1], "settings": settings, "details": {}}
    with pytest.raises(ValueError, match="as a live run"):
        write_run(records, mode="live", **kwargs)
    directory = write_run(records, mode="mock", **kwargs)
    summary = json.loads((directory / "summary.json").read_text())
    assert summary["mode"] == directory.parent.name == "mock"
    assert "MOCK RUN" in summary["notice"]
    assert summarize(records)["A"]["cost_inr_per_episode"] is None


@pytest.mark.parametrize("extra", [[], ["--confirm-spend"]])
def test_cli_refuses_live_without_consent(extra, capsys):
    args = ["--live", "--scenarios", str(ROOT / "benchmarks" / "scenarios"), *extra]
    with pytest.raises(SystemExit):
        main(args)
    assert "live run refused" in capsys.readouterr().err


def test_state_diff():
    before = {"tasks": {"1": {"id": "1", "s": "a"}, "2": {"id": "2", "s": "a"}}}
    after = {"tasks": {"1": {"id": "1", "s": "b"}, "3": {"id": "3", "s": "a"}}}
    assert sorted((c.op, c.row["id"]) for c in diff(before, after)) == [
        ("delete", "2"),
        ("insert", "3"),
        ("update", "1"),
    ]


async def test_ingested_document_is_stored_as_untrusted_text(settings, workspace):
    done = {"job_id": "j", "status": "completed", "usage": {}}
    pages = [{"page_num": 1, "blocks": [{"text": "Invoice 7", "reading_order": 1}]}]

    def serve(request):
        if request.method == "POST":
            return httpx.Response(201, json={"job_id": "j", "status": "pending", "run_id": "r"})
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json=done)
        return httpx.Response(
            200, json={**done, "type": "digitise", "documents": [{"pages": pages}]}
        )

    async with SarvamSession(settings, mock_transport=httpx.MockTransport(serve)) as s:
        stored = await ingest_document(
            SarvamDocumentClient(s, poll_interval_s=0),
            workspace,
            filename="invoice.pdf",
            content=b"%PDF",
            content_type="application/pdf",
        )
    row = workspace.snapshot()["documents"][stored.document_id]
    assert (row["content"], row["sensitivity"]) == ("Invoice 7", "confidential")
