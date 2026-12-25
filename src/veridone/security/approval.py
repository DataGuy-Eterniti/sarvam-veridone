"""Human approval checkpoints, bound to one exact action and usable once."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from veridone.execution.receipts import canonical_json, sha256


class Verdict(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class ApprovalRequest:
    episode_id: str
    tool: str
    args: dict[str, Any]
    reasons: tuple[str, ...]

    @property
    def id(self) -> str:
        """Changing the episode, tool or any argument changes the ID."""
        return sha256(canonical_json([self.episode_id, self.tool, self.args]))[:32]


class ApprovalProvider(Protocol):
    async def decide(self, request: ApprovalRequest) -> Verdict: ...


class NoApprover:
    """Nobody is available, so nothing that needs approval proceeds."""

    async def decide(self, request: ApprovalRequest) -> Verdict:
        return Verdict.PENDING


class ApprovalQueue:
    """Holds requests in memory until a person decides. A restart drops them all."""

    def __init__(self) -> None:
        self._items: dict[str, tuple[ApprovalRequest, Verdict]] = {}

    async def decide(self, request: ApprovalRequest) -> Verdict:
        _, verdict = self._items.setdefault(request.id, (request, Verdict.PENDING))
        if verdict is Verdict.APPROVED:
            del self._items[request.id]
        return verdict

    def pending(self) -> list[ApprovalRequest]:
        return [r for r, v in self._items.values() if v is Verdict.PENDING]

    def resolve(self, approval_id: str, *, approve: bool) -> ApprovalRequest:
        """Raises KeyError unless the request exists and is still pending."""
        request, verdict = self._items[approval_id]
        if verdict is not Verdict.PENDING:
            raise KeyError(approval_id)
        self._items[approval_id] = (request, Verdict.APPROVED if approve else Verdict.REJECTED)
        return request
