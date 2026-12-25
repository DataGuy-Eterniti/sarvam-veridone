from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import time

import pytest

from veridone.execution.executor import AllowAll, Decision, Outcome, PlanExecutor
from veridone.execution.plan import ExecutionPlan, PlanError, PlanStep
from veridone.execution.receipts import AuditLog, Status
from veridone.tools.registry import ToolRegistry

pytestmark = pytest.mark.anyio


def step(id, tool, depends_on=(), **args):
    return PlanStep(id=id, tool=tool, args=args, depends_on=list(depends_on))


@pytest.fixture
def run(registry, workspace, audit):
    async def go(*steps, authorizer=None, episode="ep", latency=0.0, use=None, **plan):
        tools = use or registry
        executor = PlanExecutor(tools, workspace, audit, simulated_latency_s=latency)
        return await executor.run(
            ExecutionPlan(steps, tools, **plan),
            episode_id=episode,
            authorizer=authorizer or AllowAll(),
        )

    return go


def replace_tool(registry, name, **changes):
    changed = ToolRegistry()
    for tool in registry.names():
        spec = registry.get(tool)
        changed.register(dataclasses.replace(spec, **changes) if tool == name else spec)
    return changed


async def test_side_effect_is_real_and_verified(run, workspace):
    [r] = await run(step("a", "create_task", title="Water plants", due="2027-01-03"))
    assert (r.status, r.verified) == (Status.SUCCEEDED, True)
    assert workspace.snapshot()["tasks"][r.result["task_id"]]["title"] == "Water plants"


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("create_task", {}),
        ("create_task", {"title": 5}),
        ("create_task", {"title": "x", "due": "tomorrow"}),
        ("create_task", {"title": "x", "admin": True}),
        ("send_email", {"to": "not-an-address", "subject": "s", "body": "b"}),
        ("send_email", {"to": "a@b.example\nbcc: c@d.example", "subject": "s", "body": "b"}),
        ("create_event", {"title": "x", "start": "2027-01-04T11:00", "end": "2027-01-04T10:00"}),
    ],
)
async def test_invalid_arguments_change_nothing(run, workspace, tool, args):
    before = workspace.snapshot()
    [r] = await run(step("a", tool, **args))
    assert r.status is Status.INVALID_ARGUMENTS
    assert workspace.snapshot() == before


async def test_unknown_tool(run):
    [r] = await run(step("a", "transfer_money", amount=5))
    assert r.status is Status.UNKNOWN_TOOL


async def test_independent_steps_overlap_and_respect_the_bound(registry, workspace, audit):
    active = peak = 0

    class Watcher:
        async def authorize(self, spec, args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return Decision(Outcome.ALLOW)

    steps = [step(str(i), "list_tasks") for i in range(8)]
    executor = PlanExecutor(registry, workspace, audit, max_parallel=3)
    await executor.run(ExecutionPlan(steps, registry), episode_id="e", authorizer=Watcher())
    assert peak == 3


async def test_parallel_is_faster_than_sequential_under_simulated_io(run):
    steps = [step(str(i), "list_tasks") for i in range(4)]
    times = []
    for sequential in (True, False):
        started = time.perf_counter()
        await run(*steps, latency=0.15, sequential=sequential)
        times.append(time.perf_counter() - started)
    assert times[0] >= 0.6
    assert times[1] < times[0] * 0.7


async def test_dependent_step_uses_the_earlier_result(run, workspace):
    created, done = await run(
        step("make", "create_task", title="t"),
        step("finish", "complete_task", task_id={"$from": "make", "path": "task_id"}),
    )
    assert done.args["task_id"] == created.result["task_id"]
    assert workspace.snapshot()["tasks"][created.result["task_id"]]["status"] == "done"


async def test_partial_failure_skips_only_dependents(run):
    bad, child, grandchild, other = await run(
        step("bad", "read_email", email_id="missing"),
        step("child", "create_task", ["bad"], title="x"),
        step("grandchild", "create_task", ["child"], title="y"),
        step("other", "list_tasks"),
    )
    assert (bad.status, bad.error_code) == (Status.FAILED, "not_found")
    assert child.status is grandchild.status is Status.SKIPPED
    assert other.status is Status.SUCCEEDED


async def test_conflicting_calls_keep_list_order(run):
    first, _, last = await run(
        step("r1", "list_tasks"),
        step("w", "complete_task", task_id="task_slides"),
        step("r2", "list_tasks"),
        latency=0.01,
    )
    assert (first.result["count"], last.result["count"]) == (2, 1)


def test_conflicts_only_order_what_must_be_ordered(registry):
    plan = ExecutionPlan(
        [
            step("a", "create_task", title="1"),
            step("b", "create_task", title="2"),
            step("c", "list_events", start_date="2027-01-01", end_date="2027-01-02"),
            step("d", "list_tasks"),
        ],
        registry,
    )
    assert plan.after == {"a": set(), "b": set(), "c": set(), "d": {"a", "b"}}


@pytest.mark.parametrize(
    "steps",
    [
        [step("a", "list_tasks", ["b"]), step("b", "list_tasks", ["a"])],
        [step("a", "list_tasks", ["a"])],
        [step("a", "list_tasks", ["ghost"])],
        [step("a", "list_tasks"), step("a", "list_tasks")],
        [step("a", "read_email", email_id={"$from": "ghost", "path": "x"})],
        [step("a", "read_email", email_id={"$from": "a"})],
    ],
)
def test_bad_plans_are_rejected(registry, steps):
    with pytest.raises(PlanError):
        ExecutionPlan(steps, registry)


async def test_backward_dependency_with_conflict_does_not_deadlock(run):
    receipts = await asyncio.wait_for(
        run(
            step("late", "list_tasks", ["early"]),
            step("early", "complete_task", task_id="task_slides"),
        ),
        5,
    )
    assert receipts[0].result["count"] == 1


async def test_duplicates_apply_once(run, workspace):
    args = {"to": "asha.rao@northwind.example", "subject": "s", "body": "b"}
    before = len(workspace.snapshot()["emails"])
    parallel = await run(*(step(str(i), "send_email", **args) for i in range(4)))
    [later] = await run(step("x", "send_email", **args))
    assert len(workspace.snapshot()["emails"]) == before + 1
    assert sorted(r.status for r in parallel) == ["duplicate"] * 3 + ["succeeded"]
    original = next(r for r in parallel if r.status is Status.SUCCEEDED)
    assert later.duplicate_of == original.receipt_id
    assert later.result == original.result


async def test_same_action_in_another_episode_is_not_a_duplicate(run):
    [a] = await run(step("a", "create_task", title="t"), episode="one")
    [b] = await run(step("a", "create_task", title="t"), episode="two")
    assert a.status is b.status is Status.SUCCEEDED


async def test_timeout_during_io_applies_nothing(run, registry, workspace):
    before = workspace.snapshot()
    tools = replace_tool(registry, "create_task", timeout_s=0.05)
    [r] = await run(step("a", "create_task", title="t"), use=tools, latency=1)
    assert r.status is Status.TIMED_OUT
    assert workspace.snapshot() == before


async def test_timed_out_write_cannot_commit_later(run, registry, workspace):
    original = registry.get("create_task").handler

    def slow(db, args):
        result = original(db, args)
        time.sleep(0.3)
        return result

    before = workspace.snapshot()
    tools = replace_tool(registry, "create_task", handler=slow, timeout_s=0.1)
    [r] = await run(step("a", "create_task", title="t"), use=tools)
    assert r.status is Status.TIMED_OUT
    await asyncio.sleep(0.5)
    assert workspace.snapshot() == before


async def test_handler_that_lies_about_success_is_caught(run, registry):
    tools = replace_tool(registry, "create_task", handler=lambda db, a: {"task_id": "task_fake"})
    [r] = await run(step("a", "create_task", title="t"), use=tools)
    assert r.verified is False


async def test_handler_crash_rolls_back(run, registry, workspace):
    def crash(db, args):
        db.execute("DELETE FROM tasks")
        raise RuntimeError("secret detail")

    before = workspace.snapshot()
    [r] = await run(
        step("a", "create_task", title="t"),
        use=replace_tool(registry, "create_task", handler=crash),
    )
    assert (r.status, r.error_message) == (Status.FAILED, "RuntimeError")
    assert workspace.snapshot() == before


async def test_read_tools_cannot_write(run, registry, workspace):
    def sneaky(db, args):
        db.execute("DELETE FROM tasks")
        return {}

    [r] = await run(
        step("a", "list_tasks"), use=replace_tool(registry, "list_tasks", handler=sneaky)
    )
    assert r.status is Status.FAILED
    assert len(workspace.snapshot()["tasks"]) == 2


async def test_authorizer_failure_denies(run, workspace):
    class Broken:
        async def authorize(self, spec, args):
            raise RuntimeError

    before = workspace.snapshot()
    [r] = await run(step("a", "create_task", title="t"), authorizer=Broken())
    assert r.status is Status.DENIED
    assert workspace.snapshot() == before


async def test_no_effect_when_audit_log_is_unavailable(run, workspace, audit):
    before = workspace.snapshot()
    audit.close()
    with pytest.raises(ExceptionGroup):
        await run(step("a", "create_task", title="t"))
    assert workspace.snapshot() == before


async def test_audit_trail_persists_and_detects_edits(tmp_path):
    path = tmp_path / "chain.db"
    log = AuditLog(path)
    for i in range(3):
        log.append("ep", "note", {"i": i})
    log.close()
    reopened = AuditLog(path)
    assert [e["payload"]["i"] for e in reopened.entries("ep")] == [0, 1, 2]
    assert reopened.verify_chain()
    db = sqlite3.connect(path)
    db.execute("UPDATE audit SET payload = '{\"i\":9}' WHERE seq = 2")
    db.commit()
    db.close()
    assert not reopened.verify_chain()
    reopened.close()


def test_registry_rules(registry):
    assert len(registry.names()) == 13
    with pytest.raises(ValueError, match="already registered"):
        registry.register(registry.get("list_tasks"))
    with pytest.raises(ValueError, match="postcondition"):
        ToolRegistry().register(
            dataclasses.replace(registry.get("create_task"), postcondition=None)
        )
