"""Execution plans: explicit dependencies, result references, inferred conflicts."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from veridone.tools.registry import ToolRegistry

REFERENCE_KEY = "$from"


class PlanError(ValueError):
    pass


class PlanStep(BaseModel):
    """One tool call.

    An argument may be `{"$from": "<step_id>", "path": "a.b.0.c"}` to use an earlier
    result. The reference also makes this step depend on that one.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] = Field(default_factory=list)


class ExecutionPlan:
    """A validated DAG.

    `requires`: prerequisites that must succeed. `after`: ordering only, inferred
    from conflicting data access, with earlier list position running first.
    """

    def __init__(
        self,
        steps: Sequence[PlanStep],
        registry: ToolRegistry,
        *,
        sequential: bool = False,
        allow_references: bool = True,
    ) -> None:
        # Off for model-written calls, whose arguments are plain data.
        self.allow_references = allow_references
        self.steps = {s.id: s for s in steps}
        if len(self.steps) != len(steps):
            raise PlanError("step ids must be unique")
        self.requires: dict[str, set[str]] = {}
        for step in steps:
            needed = set(step.depends_on)
            if allow_references:
                needed |= references(step.args)
            missing = needed - set(self.steps)
            if missing:
                raise PlanError(f"step {step.id!r} depends on unknown steps {sorted(missing)}")
            self.requires[step.id] = needed
        self.after: dict[str, set[str]] = {s.id: set() for s in steps}
        self._reject_cycles()

        ordered = list(steps)
        for i, later in enumerate(ordered):
            for earlier in ordered[:i]:
                if not sequential:
                    a, b = registry.get(earlier.tool), registry.get(later.tool)
                    if a is None or b is None or not a.conflicts_with(b):
                        continue
                # An explicit dependency the other way already orders the pair.
                if later.id not in self._ancestors(earlier.id):
                    self.after[later.id].add(earlier.id)

    def predecessors(self, step_id: str) -> set[str]:
        return self.requires[step_id] | self.after[step_id]

    def _ancestors(self, step_id: str) -> set[str]:
        seen: set[str] = set()
        stack = [step_id]
        while stack:
            for parent in self.predecessors(stack.pop()):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return seen

    def _reject_cycles(self) -> None:
        for step_id in self.steps:
            if step_id in self._ancestors(step_id):
                raise PlanError(f"step {step_id!r} is part of a dependency cycle")


def _is_reference(value: Any) -> bool:
    return isinstance(value, dict) and REFERENCE_KEY in value


def references(value: Any) -> set[str]:
    if _is_reference(value):
        if set(value) != {REFERENCE_KEY, "path"} or not all(
            isinstance(v, str) for v in value.values()
        ):
            raise PlanError(f"a reference needs exactly '{REFERENCE_KEY}' and 'path' strings")
        return {value[REFERENCE_KEY]}
    if isinstance(value, dict):
        return set().union(*(references(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(references(v) for v in value))
    return set()


def resolve(value: Any, results: dict[str, dict[str, Any]]) -> Any:
    """Replace references with values from finished steps."""
    if _is_reference(value):
        current: Any = results[value[REFERENCE_KEY]]
        for part in value["path"].split("."):
            try:
                current = current[int(part)] if isinstance(current, list) else current[part]
            except (KeyError, IndexError, ValueError, TypeError) as exc:
                raise PlanError(
                    f"step {value[REFERENCE_KEY]!r} has no result at {value['path']!r}"
                ) from exc
        return current
    if isinstance(value, dict):
        return {k: resolve(v, results) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, results) for v in value]
    return value
