"""Measures executor scheduling with simulated tool latency. No model is involved.

python benchmarks/scheduling.py
"""

from __future__ import annotations

import asyncio
import json
import statistics
import tempfile
import time
from pathlib import Path

from veridone.execution.executor import AllowAll, PlanExecutor
from veridone.execution.plan import ExecutionPlan, PlanStep
from veridone.execution.receipts import AuditLog
from veridone.tools.productivity import build_registry
from veridone.tools.workspace import Workspace

LATENCY_S = 0.2
REPEATS = 7


async def main() -> None:
    registry = build_registry()
    steps = [
        PlanStep(id="mail", tool="search_emails", args={"query": ""}),
        PlanStep(id="tasks", tool="list_tasks"),
        PlanStep(id="docs", tool="search_documents", args={"query": ""}),
        PlanStep(
            id="events",
            tool="list_events",
            args={"start_date": "2027-01-01", "end_date": "2027-01-31"},
        ),
    ]
    results = {}
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Workspace(Path(tmp) / "w.db", durable=False)
        workspace.seed_file(Path("fixtures/workspace_seed.json"))
        audit = AuditLog(":memory:")
        executor = PlanExecutor(
            registry, workspace, audit, max_parallel=4, simulated_latency_s=LATENCY_S
        )
        for name, sequential in (("sequential", True), ("parallel", False)):
            times = []
            for i in range(REPEATS):
                plan = ExecutionPlan(steps, registry, sequential=sequential)
                started = time.perf_counter()
                await executor.run(plan, episode_id=f"{name}{i}", authorizer=AllowAll())
                times.append((time.perf_counter() - started) * 1000)
            results[name] = {
                "median_ms": round(statistics.median(times), 1),
                "min_ms": round(min(times), 1),
                "max_ms": round(max(times), 1),
            }
        audit.close()
    print(
        json.dumps(
            {
                "kind": "simulated I/O, not model performance",
                "independent_calls": len(steps),
                "simulated_latency_ms": LATENCY_S * 1000,
                "repeats": REPEATS,
                **results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
