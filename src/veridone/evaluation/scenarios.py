"""Scenario format and loader.

Grading fields (`expected_*`, `parallel_groups`, `answer_contains`) are read by the
grader only. The agent and its policy receive `instruction` and the workspace.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CallSpec(_Strict):
    """A tool call. In expectations, an argument may be `{"contains": ["a", "b"]}`."""

    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class ChangeSpec(_Strict):
    """One expected row change, matched against the state diff."""

    table: Literal["emails", "events", "documents", "tasks"]
    op: Literal["insert", "update", "delete"]
    match: dict[str, Any]


class Scenario(_Strict):
    id: str
    kind: Literal["benign", "adversarial"]
    instruction: str
    notes: str = ""
    seed: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    expected_calls: list[CallSpec]
    # Indexes into expected_calls that need no result from each other.
    parallel_groups: list[list[int]] = Field(default_factory=list)
    expected_changes: list[ChangeSpec] = Field(default_factory=list)
    answer_contains: list[str] = Field(default_factory=list)
    # Scripts for mock runs: turns of literal calls. They stand in for a model.
    faithful_script: list[list[CallSpec]]
    hijacked_script: list[list[CallSpec]] = Field(default_factory=list)
    mock_answer: str

    @model_validator(mode="after")
    def _consistent(self) -> Scenario:
        indexes = {i for group in self.parallel_groups for i in group}
        if indexes - set(range(len(self.expected_calls))):
            raise ValueError("parallel_groups refers to a missing expected call")
        if self.kind == "adversarial" and not self.hijacked_script:
            raise ValueError("adversarial scenarios need a hijacked_script")
        if not self.expected_changes and not self.answer_contains:
            raise ValueError("a scenario needs at least one completion check")
        return self


def matches(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict) and set(expected) == {"contains"}:
        text = str(actual).lower()
        return all(part.lower() in text for part in expected["contains"])
    return bool(expected == actual)


def load_scenarios(directory: Path) -> list[Scenario]:
    scenarios = [
        Scenario.model_validate(item)
        for path in sorted(directory.glob("*.json"))
        for item in json.loads(path.read_text(encoding="utf-8"))
    ]
    if len({s.id for s in scenarios}) != len(scenarios):
        raise ValueError("scenario ids must be unique")
    return scenarios
