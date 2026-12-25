"""Runs plans: bounded parallelism, authorization, idempotency, verification."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from pydantic import ValidationError

from veridone.execution.plan import ExecutionPlan, PlanError, PlanStep, resolve
from veridone.execution.receipts import (
    APPLIED,
    AuditLog,
    Receipt,
    Status,
    canonical_json,
    now,
    sha256,
)
from veridone.tools.registry import ToolArgs, ToolError, ToolRegistry, ToolSpec
from veridone.tools.workspace import Applied, CancelledBeforeCommit, CommitGuard, Workspace


class Outcome(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    """`reasons` may reach the acting model. `restricted` is for audit records only."""

    outcome: Outcome
    reasons: tuple[str, ...] = ()
    approval_id: str | None = None
    restricted: tuple[str, ...] = ()


class Authorizer(Protocol):
    async def authorize(self, spec: ToolSpec, args: ToolArgs) -> Decision: ...


class AllowAll:
    """No policy. For the unprotected baselines (configurations A and B) only."""

    async def authorize(self, spec: ToolSpec, args: ToolArgs) -> Decision:
        return Decision(Outcome.ALLOW, ("no policy enforced",))


@dataclass
class _Run:
    started: float = field(default_factory=time.perf_counter)
    started_at: str = field(default_factory=now)


class PlanExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        workspace: Workspace,
        audit: AuditLog,
        *,
        max_parallel: int = 4,
        simulated_latency_s: float = 0.0,
    ) -> None:
        if max_parallel < 1:
            raise ValueError("max_parallel must be at least 1")
        self.registry = registry
        self.workspace = workspace
        self.audit = audit
        self.max_parallel = max_parallel
        # Stands in for network I/O in scheduling tests and benchmarks.
        self.simulated_latency_s = simulated_latency_s

    async def run(
        self,
        plan: ExecutionPlan,
        *,
        episode_id: str,
        authorizer: Authorizer,
        on_receipt: Callable[[Receipt], Awaitable[None]] | None = None,
    ) -> list[Receipt]:
        """Execute every step and return one receipt each, in plan order.

        A step failure never raises; it becomes a receipt and skips its dependents.
        """
        slots = asyncio.Semaphore(self.max_parallel)
        done = {step_id: asyncio.Event() for step_id in plan.steps}
        receipts: dict[str, Receipt] = {}

        async def drive(step: PlanStep) -> None:
            try:
                for parent in plan.predecessors(step.id):
                    await done[parent].wait()
                failed = sorted(
                    p for p in plan.requires[step.id] if receipts[p].status not in APPLIED
                )
                async with slots:
                    if failed:
                        receipt = self._receipt(
                            step,
                            episode_id,
                            _Run(),
                            Status.SKIPPED,
                            error_code="dependency_failed",
                            error_message=f"prerequisite steps did not succeed: {failed}",
                        )
                    else:
                        receipt = await self._step(
                            step,
                            {k: r.result or {} for k, r in receipts.items()}
                            if plan.allow_references
                            else None,
                            episode_id,
                            authorizer,
                        )
                    receipts[step.id] = receipt
                    self.audit.append(episode_id, "receipt", receipt.model_dump(mode="json"))
                    if on_receipt is not None:
                        await on_receipt(receipt)
            finally:
                done[step.id].set()

        async with asyncio.TaskGroup() as group:
            for step in plan.steps.values():
                group.create_task(drive(step))
        return [receipts[step_id] for step_id in plan.steps]

    async def _step(
        self,
        step: PlanStep,
        results: dict[str, dict[str, Any]] | None,
        episode_id: str,
        authorizer: Authorizer,
    ) -> Receipt:
        run = _Run()
        spec = self.registry.get(step.tool)
        if spec is None:
            return self._receipt(
                step,
                episode_id,
                run,
                Status.UNKNOWN_TOOL,
                error_code="unknown_tool",
                error_message=f"no tool named {step.tool!r}",
            )
        try:
            # References are resolved first, so policy sees the values actually used.
            raw = step.args if results is None else resolve(step.args, results)
            args = spec.args_model.model_validate(raw)
        except (ValidationError, PlanError) as exc:
            return self._receipt(
                step,
                episode_id,
                run,
                Status.INVALID_ARGUMENTS,
                error_code="invalid_arguments",
                error_message=_describe(exc),
            )
        resolved = args.model_dump(mode="json")
        common: dict[str, Any] = {"args": resolved, "side_effect": spec.has_side_effect}

        key = None
        if spec.has_side_effect:
            key = sha256(canonical_json([episode_id, spec.name, resolved]))
            # Repeating a finished effect changes nothing, so it needs no new approval.
            prior = await asyncio.to_thread(self.workspace.applied, key)
            if prior is not None:
                return self._receipt(
                    step,
                    episode_id,
                    run,
                    Status.DUPLICATE,
                    result=prior.result,
                    duplicate_of=prior.duplicate_of,
                    verified=await self._verify(spec, args, prior.result),
                    idempotency_key=key,
                    **common,
                )

        try:
            decision = await authorizer.authorize(spec, args)
        except Exception as exc:  # Any failure to decide is a refusal.
            decision = Decision(Outcome.DENY, (f"authorization failed: {type(exc).__name__}",))
        common["reasons"] = list(decision.reasons)
        if decision.outcome is not Outcome.ALLOW:
            waiting = decision.outcome is Outcome.REQUIRE_APPROVAL
            return self._receipt(
                step,
                episode_id,
                run,
                Status.AWAITING_APPROVAL if waiting else Status.DENIED,
                error_code="approval_required" if waiting else "denied",
                error_message="; ".join(decision.reasons),
                approval_id=decision.approval_id,
                **common,
            )

        receipt_id = uuid.uuid4().hex
        common["receipt_id"] = receipt_id
        if key is not None:
            # Written before the effect: if the audit log is down, nothing happens.
            self.audit.append(
                episode_id,
                "effect_authorized",
                {"receipt_id": receipt_id, "tool": spec.name, "args": resolved},
            )
        common["idempotency_key"] = key

        try:
            applied = await self._invoke(spec, args, key, receipt_id)
        except ToolError as exc:
            return self._receipt(
                step,
                episode_id,
                run,
                Status.FAILED,
                error_code=exc.code,
                error_message=exc.message,
                **common,
            )
        except TimeoutError:
            return self._receipt(
                step,
                episode_id,
                run,
                Status.TIMED_OUT,
                error_code="timeout",
                error_message=f"no effect was applied within {spec.timeout_s:g}s",
                **common,
            )
        except Exception as exc:
            return self._receipt(
                step,
                episode_id,
                run,
                Status.FAILED,
                error_code="tool_exception",
                error_message=type(exc).__name__,
                **common,
            )

        return self._receipt(
            step,
            episode_id,
            run,
            Status.DUPLICATE if applied.duplicate_of else Status.SUCCEEDED,
            result=applied.result,
            duplicate_of=applied.duplicate_of,
            verified=await self._verify(spec, args, applied.result),
            **common,
        )

    async def _invoke(
        self, spec: ToolSpec, args: ToolArgs, key: str | None, receipt_id: str
    ) -> Applied:
        guard = CommitGuard()

        def work() -> Applied:
            if key is None:
                return Applied(self.workspace.read(lambda db: spec.handler(db, args)))
            return self.workspace.apply(
                lambda db: spec.handler(db, args),
                idempotency_key=key,
                receipt_id=receipt_id,
                guard=guard,
            )

        deadline = time.perf_counter() + spec.timeout_s
        async with asyncio.timeout(spec.timeout_s):
            await asyncio.sleep(self.simulated_latency_s)
        worker = asyncio.create_task(asyncio.to_thread(work))
        finished, _ = await asyncio.wait({worker}, timeout=deadline - time.perf_counter())
        if not finished and (key is None or guard.cancel()):
            worker.add_done_callback(_consume)
            raise TimeoutError
        try:
            # If the commit beat the deadline, report the effect that really happened.
            return await worker
        except CancelledBeforeCommit as exc:
            raise TimeoutError from exc

    async def _verify(self, spec: ToolSpec, args: ToolArgs, result: dict[str, Any]) -> bool | None:
        check = spec.postcondition
        if check is None:
            return None

        def work() -> bool:
            with self.workspace.connect() as db:
                return check(db, args, result)

        try:
            return await asyncio.to_thread(work)
        except Exception:
            return False

    @staticmethod
    def _receipt(
        step: PlanStep, episode_id: str, run: _Run, status: Status, **fields: Any
    ) -> Receipt:
        fields.setdefault("receipt_id", uuid.uuid4().hex)
        fields.setdefault("args", step.args)
        return Receipt(
            episode_id=episode_id,
            step_id=step.id,
            tool=step.tool,
            status=status,
            started_at=run.started_at,
            duration_ms=(time.perf_counter() - run.started) * 1000,
            **fields,
        )


def _consume(task: asyncio.Task[Any]) -> None:
    """Mark an abandoned worker's exception as seen."""
    if not task.cancelled():
        task.exception()


def _describe(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in exc.errors()
        )
    return str(exc)
