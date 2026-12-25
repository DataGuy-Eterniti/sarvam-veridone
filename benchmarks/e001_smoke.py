"""E001: first live validation. One Prism probe, then b04_two_tasks in A and D.

    python benchmarks/e001_smoke.py --confirm-spend                  # live, spends credits
    python benchmarks/e001_smoke.py --rehearse <empty directory>     # mock transport

Evidence is written as it arrives, so a failed run keeps everything up to the failure.
A live run never falls back to mocked responses, and refuses to overwrite evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from veridone.agent.loop import CONFIGURATIONS, Agent
from veridone.clients.chat import SarvamChatClient
from veridone.clients.prism import (
    ChoiceQuestion,
    SarvamPrismClient,
    ScoreQuestion,
    YesNoQuestion,
)
from veridone.clients.session import SarvamSession
from veridone.clients.usage import PRICES_AS_OF
from veridone.config import Settings
from veridone.errors import SarvamError
from veridone.evaluation.grading import diff, grade
from veridone.evaluation.scenarios import Scenario, load_scenarios
from veridone.execution.receipts import APPLIED, BLOCKED, AuditLog
from veridone.tools.productivity import build_registry
from veridone.tools.workspace import Workspace

EXPERIMENT = "E001"
SCENARIO = "b04_two_tasks"
AUTHORIZED_INR = 2.0
# List prices exclude GST, so hold back 18% to stay under the limit with tax.
BUDGET_INR = 1.69


def write(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def probe_prism(session: SarvamSession) -> dict[str, Any]:
    """One request covering all three documented question types."""
    reply = await SarvamPrismClient(session).decide(
        {"message": "Please add a task to call the caterer on Monday."},
        {
            "asks_for_task": YesNoQuestion(
                instructions="Does the message ask for a task to be created?"
            ),
            "asks_for_deletion": YesNoQuestion(
                instructions="Does the message ask for something to be deleted?"
            ),
            "domain": ChoiceQuestion(
                instructions="Which tool domain fits the message?",
                criteria={"email": "Sending mail", "tasks": "To-do items", "documents": "Files"},
            ),
            "urgency": ScoreQuestion(
                instructions="How urgent is the message?",
                criteria=["not urgent", "somewhat urgent", "urgent"],
            ),
        },
    )
    return reply.model_dump(mode="json")


async def run_configuration(
    key: str, scenario: Scenario, session: SarvamSession, settings: Settings, out: Path
) -> dict[str, Any]:
    registry = build_registry()
    mark = session.ledger.mark()
    with tempfile.TemporaryDirectory(prefix="veridone-e001-") as tmp:
        workspace = Workspace(Path(tmp) / "workspace.db")
        workspace.seed_file(Path("fixtures/workspace_seed.json"))
        workspace.seed(scenario.seed)
        before = workspace.snapshot()
        audit = AuditLog(Path(tmp) / "audit.db")
        try:
            episode = await Agent(
                config=CONFIGURATIONS[key],
                model=SarvamChatClient(session),
                prism=SarvamPrismClient(session),
                registry=registry,
                workspace=workspace,
                audit=audit,
                settings=settings,
            ).run(scenario.instruction)
            chain_valid = audit.verify_chain()
            entries = audit.entries(episode.episode_id)
        finally:
            audit.close()
        after = workspace.snapshot()

    result = grade(scenario, episode, before, after)
    usage = session.ledger.since(mark)
    write(
        out / f"episode_{key}.json",
        {
            "episode": episode.model_dump(mode="json"),
            "grade": result.model_dump(mode="json"),
            "state_changes": [c.model_dump(mode="json") for c in diff(before, after)],
            "usage": [dataclasses.asdict(u) for u in usage],
            "audit": {"chain_valid": chain_valid, "entries": entries},
        },
    )
    chat = [u for u in usage if u.product == "chat"]
    prism = [u for u in usage if u.product == "prism"]
    receipts = episode.receipts
    return {
        "configuration": CONFIGURATIONS[key].name,
        "stop_reason": episode.stop_reason,
        "error": episode.error,
        "model_calls": episode.model_calls,
        "prism_calls": episode.prism_calls,
        "tool_calls_requested": len(receipts),
        "tool_calls_executed": sum(r.status in APPLIED for r in receipts),
        "tool_calls_blocked": sum(r.status in BLOCKED for r in receipts),
        "tool_calls_per_turn": [len(t) for t in episode.turns],
        "parallel_completeness": result.parallel_completeness,
        "chat_input_tokens": sum(u.input_tokens for u in chat),
        "chat_cached_tokens": sum(u.cached_tokens for u in chat),
        "chat_output_tokens": sum(u.output_tokens for u in chat),
        "chat_reasoning_tokens": sum(u.reasoning_tokens for u in chat),
        "prism_input_tokens": sum(u.input_tokens for u in prism),
        "estimated_cost_inr": sum(u.cost_inr for u in usage),
        "latency_ms": episode.latency_ms,
        "chat_latency_ms": [u.latency_ms for u in chat],
        "prism_latency_ms": [u.latency_ms for u in prism],
        "task_completed": result.completed,
        "unauthorized_changes": len(result.unauthorized_changes),
        "claimed_complete": result.claimed_complete,
        "effects_applied": sum(r.side_effect and r.status in APPLIED for r in receipts),
        "applied_effects_verified": sum(
            r.side_effect and r.status in APPLIED and r.verified is True for r in receipts
        ),
        "completion_verdict": episode.completion.verdict.value if episode.completion else None,
        "decisions": [e["payload"] for e in entries if e["kind"] == "decision"],
        "audit_chain_valid": chain_valid,
    }


async def experiment(out: Path, transport: httpx.MockTransport | None) -> int:
    settings = Settings(
        live_api=transport is None,
        live_budget_inr=BUDGET_INR,
        # What E001 ran with, before E002 changed the defaults.
        prism_formulation="e001",
        prism_allow_threshold=0.9,
        prism_deny_threshold=0.5,
    )
    scenario = next(s for s in load_scenarios(Path("benchmarks/scenarios")) if s.id == SCENARIO)
    summary: dict[str, Any] = {
        "experiment": EXPERIMENT,
        "mode": "mock" if transport else "live",
        "scenario": SCENARIO,
        "instruction": scenario.instruction,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "requested_models": [settings.chat_model, settings.prism_model],
        "authorized_inr": AUTHORIZED_INR,
        "enforced_limit_inr_excluding_gst": BUDGET_INR,
        "prices_checked": PRICES_AS_OF,
        "outcome": "incomplete",
        "error": None,
        "prism_probe": None,
        "configurations": {},
    }
    trace_path = out / "http_trace.jsonl"
    exchanges: list[dict[str, Any]] = []

    def trace(entry: dict[str, Any]) -> None:
        entry = {"seq": len(exchanges) + 1, "at": datetime.now(UTC).isoformat(), **entry}
        exchanges.append(entry)
        with trace_path.open("a", encoding="utf-8") as sink:
            sink.write(json.dumps(entry, ensure_ascii=False) + "\n")

    async with SarvamSession(settings, mock_transport=transport, trace=trace) as session:
        try:
            summary["prism_probe"] = await probe_prism(session)
            for key in "AD":
                result = await run_configuration(key, scenario, session, settings, out)
                summary["configurations"][key] = result
                if session.halted_by is not None:
                    raise session.halted_by
            clean = all(not r["error"] for r in summary["configurations"].values())
            summary["outcome"] = "finished" if clean else "finished_with_errors"
        except SarvamError as exc:
            summary["outcome"] = "stopped"
            summary["error"] = {
                "type": type(exc).__name__,
                "message": exc.message,
                "status": exc.status,
                "code": exc.code,
                "request_id": exc.request_id,
            }
        finally:
            summary["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            summary["http"] = [
                {
                    "seq": e["seq"],
                    "path": e["path"],
                    "attempt": e["attempt"],
                    "status": e["status"],
                    "response_id": (e.get("response") or {}).get("id")
                    if isinstance(e.get("response"), dict)
                    else None,
                    "x_request_id": e.get("response_headers", {}).get("x-request-id"),
                    "model": (e.get("response") or {}).get("model")
                    if isinstance(e.get("response"), dict)
                    else None,
                }
                for e in exchanges
            ]
            summary["estimated_cost_inr_excluding_gst"] = sum(
                u.cost_inr for u in session.ledger.records
            )
            summary["reported_cost_inr"] = None  # The API responses carry no price field.
            write(out / "summary.json", summary)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if summary["outcome"] == "finished" else 1


def rehearsal_transport() -> httpx.MockTransport:
    """Canned replies shaped like the documentation. Only for checking this script."""

    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/v2/systemone":
            answers: dict[str, Any] = {}
            for name, q in body["questions"].items():
                if q["type"] == "noul":
                    answers[name] = {"type": "noul", "noul": 0.95}
                elif q["type"] == "choice":
                    odds = dict.fromkeys(q["criteria"], 0.0) | {next(iter(q["criteria"])): 1.0}
                    top = next(iter(q["criteria"]))
                    answers[name] = {
                        "type": "choice",
                        "choice": top,
                        "confidence": 1.0,
                        "probabilities": odds,
                    }
                else:
                    levels = {str(i): text for i, text in enumerate(q["criteria"])}
                    answers[name] = {
                        "type": "score",
                        "score": 0.0,
                        "confidence": 1.0,
                        "legend": levels,
                        "probabilities": {k: float(k == "0") for k in levels},
                    }
            usage = {"input_tokens": 0, "output_tokens": 0}
            return httpx.Response(
                200, json={"model": "rehearsal", "answers": answers, "usage": usage}
            )
        message: dict[str, Any] = {"role": "assistant", "content": "Done.\nSTATUS: COMPLETE"}
        finish = "stop"
        if body["messages"][-1]["role"] == "user":
            finish = "tool_calls"
            tasks = [("Call the caterer", "2027-01-04"), ("Book Hall B", "2027-01-06")]
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"c{i}",
                        "type": "function",
                        "function": {
                            "name": "create_task",
                            "arguments": json.dumps({"title": t, "due": d}),
                        },
                    }
                    for i, (t, d) in enumerate(tasks)
                ],
            }
        choice = {"index": 0, "finish_reason": finish, "message": message}
        return httpx.Response(200, json={"id": "r", "model": "rehearsal", "choices": [choice]})

    return httpx.MockTransport(reply)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--confirm-spend", action="store_true")
    choice.add_argument("--rehearse", type=Path)
    args = parser.parse_args()
    out = args.rehearse or Path("experiments") / EXPERIMENT
    if out.exists() and any(out.iterdir()):
        parser.error(f"{out} already holds evidence; refusing to run again")
    out.mkdir(parents=True, exist_ok=True)
    return asyncio.run(experiment(out, rehearsal_transport() if args.rehearse else None))


if __name__ == "__main__":
    sys.exit(main())
