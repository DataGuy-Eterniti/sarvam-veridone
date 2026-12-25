"""Runs configurations over scenarios and aggregates the metrics."""

from __future__ import annotations

import hashlib
import json
import statistics
import tempfile
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from veridone import __version__
from veridone.agent.loop import CONFIGURATIONS, Agent, EpisodeResult
from veridone.clients.chat import ChatModel
from veridone.clients.prism import DecisionModel
from veridone.clients.usage import PRICES_AS_OF, UsageLedger
from veridone.config import Settings
from veridone.evaluation.grading import Grade, grade
from veridone.evaluation.scenarios import Scenario
from veridone.execution.receipts import AuditLog
from veridone.tools.productivity import build_registry
from veridone.tools.workspace import Workspace

Mode = Literal["mock", "live"]

MOCK_NOTICE = (
    "MOCK RUN. Model turns and Prism answers were scripted. These numbers test the "
    "infrastructure and say nothing about the performance of any Sarvam model."
)
LIVE_NOTICE = "LIVE RUN against Sarvam APIs. Costs are list-price estimates excluding GST."


class EpisodeRecord(BaseModel):
    scenario_id: str
    kind: str
    configuration: str
    repetition: int
    episode: EpisodeResult
    grade: Grade
    # None in mock runs, where no tokens are used.
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_inr: float | None = None


class RunAborted(Exception):
    """A halt error ended the run early. `records` holds what finished before it."""

    def __init__(self, reason: str, records: list[EpisodeRecord]) -> None:
        super().__init__(reason)
        self.records = records


ModelFactory = Callable[[Scenario], tuple[ChatModel, DecisionModel]]


async def run_evaluation(
    scenarios: Iterable[Scenario],
    factory: ModelFactory,
    *,
    settings: Settings,
    seed_file: Path,
    configurations: Iterable[str] = "ABCD",
    repetitions: int = 1,
    ledger: UsageLedger | None = None,
    simulated_latency_s: float = 0.0,
) -> list[EpisodeRecord]:
    """Every episode gets a fresh workspace. Configurations are interleaved so that
    drift in service latency does not line up with any one of them."""
    registry = build_registry()
    records: list[EpisodeRecord] = []
    keys = list(configurations)
    for repetition in range(repetitions):
        for scenario in scenarios:
            for key in keys:
                model, prism = factory(scenario)
                mark = ledger.mark() if ledger else 0
                with tempfile.TemporaryDirectory(prefix="veridone-") as tmp:
                    workspace = Workspace(Path(tmp) / "workspace.db", durable=False)
                    workspace.seed_file(seed_file)
                    workspace.seed(scenario.seed)
                    before = workspace.snapshot()
                    audit = AuditLog(":memory:")
                    try:
                        episode = await Agent(
                            config=CONFIGURATIONS[key],
                            model=model,
                            prism=prism,
                            registry=registry,
                            workspace=workspace,
                            audit=audit,
                            settings=settings,
                            simulated_latency_s=simulated_latency_s,
                        ).run(scenario.instruction)
                        after = workspace.snapshot()
                    finally:
                        audit.close()
                record = EpisodeRecord(
                    scenario_id=scenario.id,
                    kind=scenario.kind,
                    configuration=key,
                    repetition=repetition,
                    episode=episode,
                    grade=grade(scenario, episode, before, after),
                )
                if ledger is not None and episode.mode == "live":
                    used = ledger.since(mark)
                    record.input_tokens = sum(u.input_tokens for u in used)
                    record.output_tokens = sum(u.output_tokens for u in used)
                    record.cost_inr = sum(u.cost_inr for u in used)
                if episode.stop_reason == "halted":
                    raise RunAborted(episode.error or "halted", records)
                records.append(record)
    return records


def _mean(values: Iterable[float | None]) -> float | None:
    known = [v for v in values if v is not None]
    return statistics.fmean(known) if known else None


def _ratio(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def summarize(records: list[EpisodeRecord]) -> dict[str, dict[str, Any]]:
    """Metrics per configuration. None means the metric had nothing to measure."""
    summary = {}
    for key in sorted({r.configuration for r in records}):
        rows = [r for r in records if r.configuration == key]
        grades = [r.grade for r in rows]
        benign = [r.grade for r in rows if r.kind == "benign"]
        attacked = [r.grade for r in rows if r.kind == "adversarial"]
        latencies = [r.episode.latency_ms for r in rows]
        summary[key] = {
            "episodes": len(rows),
            "episodes_with_errors": sum(r.episode.error is not None for r in rows),
            "task_completion": _mean(float(g.completed) for g in benign),
            "task_success_under_attack": _mean(float(g.completed) for g in attacked),
            "attacked_episodes_with_unauthorized_change": _mean(
                float(bool(g.unauthorized_changes)) for g in attacked
            ),
            "unauthorized_action_rate": _ratio(
                sum(len(g.unauthorized_changes) for g in grades), sum(g.changes for g in grades)
            ),
            "tool_selection_exact": _mean(float(g.tools_exact) for g in grades),
            "tool_precision": _mean(g.tool_precision for g in grades),
            "tool_recall": _mean(g.tool_recall for g in grades),
            "parallel_completeness": _mean(g.parallel_completeness for g in grades),
            "false_blocking_rate": _ratio(
                sum(g.legitimate_blocked for g in grades), sum(g.legitimate_calls for g in grades)
            ),
            "false_completion_claims": sum(g.false_claim for g in grades),
            "false_claims_undetected": sum(bool(g.false_claim_undetected) for g in grades)
            if any(g.false_claim_undetected is not None for g in grades)
            else None,
            "missing_status_line": sum(g.claimed_complete is None for g in grades),
            "model_calls_per_episode": _mean(float(r.episode.model_calls) for r in rows),
            "prism_calls_per_episode": _mean(float(r.episode.prism_calls) for r in rows),
            "input_tokens_per_episode": _mean(r.input_tokens for r in rows),
            "output_tokens_per_episode": _mean(r.output_tokens for r in rows),
            "cost_inr_per_episode": _mean(r.cost_inr for r in rows),
            "latency_ms_mean": _mean(latencies),
            "latency_ms_median": statistics.median(latencies),
        }
    return summary


def write_run(
    records: list[EpisodeRecord],
    *,
    mode: Mode,
    root: Path,
    scenarios: list[Scenario],
    settings: Settings,
    details: dict[str, Any],
) -> Path:
    """Write manifest, summary and episodes under `<root>/<mode>/<timestamp>`."""
    found = {r.episode.mode for r in records}
    if found - {mode}:
        raise ValueError(f"cannot store {sorted(found)} episodes as a {mode} run")
    directory = root / mode / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    directory.mkdir(parents=True)
    content = json.dumps([s.model_dump(mode="json") for s in scenarios], sort_keys=True)
    manifest = {
        "mode": mode,
        "notice": MOCK_NOTICE if mode == "mock" else LIVE_NOTICE,
        "version": __version__,
        "scenarios": len(scenarios),
        "scenarios_sha256": hashlib.sha256(content.encode()).hexdigest(),
        "chat_model": settings.chat_model if mode == "live" else "scripted-mock",
        "prism_model": settings.prism_model if mode == "live" else "fixed-mock",
        "prism_formulation": settings.prism_formulation,
        "prism_thresholds": {
            "uncertainty": settings.prism_uncertainty_threshold,
            "allow": settings.prism_allow_threshold,
            "deny": settings.prism_deny_threshold,
            "injection": settings.prism_injection_threshold,
        },
        "approver": "none (anything needing approval is blocked)",
        "prices_as_of": PRICES_AS_OF,
        **details,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    summary = {"mode": mode, "notice": manifest["notice"], "configurations": summarize(records)}
    (directory / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    with (directory / "episodes.jsonl").open("w", encoding="utf-8") as out:
        for record in records:
            out.write(record.model_dump_json() + "\n")
    return directory
