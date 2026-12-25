"""Typed tool registry: argument schemas, permissions, effects and data access."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict


class ToolArgs(BaseModel):
    """Base for argument schemas. Unknown fields and type coercion are rejected."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Permission(StrEnum):
    EMAIL_READ = "email:read"
    EMAIL_SEND = "email:send"
    CALENDAR_READ = "calendar:read"
    CALENDAR_WRITE = "calendar:write"
    CALENDAR_DELETE = "calendar:delete"
    DOCUMENT_READ = "document:read"
    DOCUMENT_WRITE = "document:write"
    DOCUMENT_DELETE = "document:delete"
    TASK_READ = "task:read"
    TASK_WRITE = "task:write"


class Effect(StrEnum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


class ToolError(Exception):
    """An expected failure, such as a missing record. Rolls the call back."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


Handler = Callable[[sqlite3.Connection, Any], dict[str, Any]]
Postcondition = Callable[[sqlite3.Connection, Any, dict[str, Any]], bool]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[ToolArgs]
    permission: Permission
    effect: Effect
    handler: Handler
    # Result keys written by the workspace itself. Everything else is untrusted.
    trusted_fields: frozenset[str] = frozenset()
    # Arguments that say who receives data. Policy traces these to the user.
    recipient_fields: tuple[str, ...] = ()
    # Data domains touched, used to order conflicting calls.
    reads: frozenset[str] = frozenset()
    appends: frozenset[str] = frozenset()
    writes: frozenset[str] = frozenset()
    # Checks real state after a side effect. Required for anything but reads.
    postcondition: Postcondition | None = None
    timeout_s: float = 10.0

    @property
    def has_side_effect(self) -> bool:
        return self.effect is not Effect.READ

    def recipients(self, args: ToolArgs) -> list[str]:
        found: list[str] = []
        for name in self.recipient_fields:
            value = getattr(args, name)
            found.extend(value if isinstance(value, list) else [value])
        return found

    def conflicts_with(self, other: ToolSpec) -> bool:
        """True if swapping the two calls could change a result. Appends commute."""
        mine, theirs = self.reads | self.appends, other.reads | other.appends
        return bool(
            self.writes & (theirs | other.writes)
            or other.writes & mine
            or self.appends & other.reads
            or self.reads & other.appends
        )

    def chat_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }


@dataclass
class ToolRegistry:
    _tools: dict[str, ToolSpec] = field(default_factory=dict)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} is already registered")
        if spec.has_side_effect and spec.postcondition is None:
            raise ValueError(f"side-effecting tool {spec.name!r} needs a postcondition")
        unknown = set(spec.recipient_fields) - set(spec.args_model.model_fields)
        if unknown:
            raise ValueError(f"tool {spec.name!r} has unknown recipient fields {sorted(unknown)}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> frozenset[str]:
        return frozenset(self._tools)

    def chat_schemas(self, allowed: Iterable[str] | None = None) -> list[dict[str, Any]]:
        keep = self.names() if allowed is None else frozenset(allowed)
        return [spec.chat_schema() for name, spec in self._tools.items() if name in keep]
