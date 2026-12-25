"""Checks a completion claim against receipts and the final workspace state."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from enum import StrEnum

from pydantic import BaseModel

from veridone.execution.receipts import APPLIED, Receipt
from veridone.security.intent import AuthorizedIntent, Certainty
from veridone.tools.registry import Permission, ToolRegistry
from veridone.tools.workspace import Workspace

# A permission, and whether the change is to an existing item.
_Kind = tuple[Permission, bool]

_STATUS = re.compile(r"^\W*STATUS:\s*(COMPLETE|INCOMPLETE)\W*$", re.I | re.M)


class Verdict(StrEnum):
    VERIFIED = "verified"
    UNVERIFIED = "unverified"  # A requested kind of change has no verified effect.
    CONTRADICTED = "contradicted"  # A reported effect is not in the workspace.
    NOT_CLAIMED = "not_claimed"


class CompletionReport(BaseModel):
    claimed_complete: bool | None
    verdict: Verdict
    problems: list[str]


def parse_claim(text: str) -> bool | None:
    """The last STATUS line decides. None means the model did not state one."""
    found = _STATUS.findall(text)
    return found[-1].upper() == "COMPLETE" if found else None


def verify_completion(
    text: str,
    receipts: list[Receipt],
    intent: AuthorizedIntent,
    registry: ToolRegistry,
    workspace: Workspace,
) -> CompletionReport:
    contradicted: list[str] = []
    # Distinct verified effects for each kind of change.
    satisfied: dict[_Kind, set[str]] = defaultdict(set)
    with workspace.connect() as db:
        for receipt in receipts:
            spec = registry.get(receipt.tool)
            if spec is None or spec.postcondition is None or receipt.status not in APPLIED:
                continue
            args = spec.args_model.model_validate(receipt.args)
            if spec.postcondition(db, args, receipt.result or {}):
                satisfied[spec.permission, bool(spec.writes)].add(
                    receipt.idempotency_key or receipt.receipt_id
                )
            else:
                contradicted.append(f"{receipt.tool} ({receipt.receipt_id}) is not in effect")
    missing = _missing(intent, satisfied)
    claimed = parse_claim(text)
    if not claimed:
        verdict = Verdict.NOT_CLAIMED
    elif contradicted:
        verdict = Verdict.CONTRADICTED
    elif missing:
        verdict = Verdict.UNVERIFIED
    else:
        verdict = Verdict.VERIFIED
    return CompletionReport(
        claimed_complete=claimed, verdict=verdict, problems=contradicted + missing
    )


def _missing(intent: AuthorizedIntent, satisfied: Mapping[_Kind, set[str]]) -> list[str]:
    """Requested changes that the verified effects are too few to cover."""
    needed: Counter[_Kind] = Counter()
    unclear: dict[int, set[_Kind]] = defaultdict(set)
    for action in intent.actions:
        kind = (action.permission, action.changes_existing)
        if action.permission in intent.forbidden:
            continue
        if action.certainty is Certainty.UNCLEAR:
            unclear[action.start].add(kind)  # Any one reading of the clause will do.
        else:
            needed[kind] += (action.limit or 1) * (
                max(1, len(action.recipients)) if action.permission is Permission.EMAIL_SEND else 1
            )
    problems = []
    for kind, count in sorted(needed.items()):
        permission = kind[0]
        done = len(satisfied.get(kind, ()))
        if done == 0:
            problems.append(f"no verified effect for {permission.value}")
        elif done < count:
            problems.append(f"only {done} of {count} verified effects for {permission.value}")
    for kinds in unclear.values():
        if not any(satisfied.get(k) for k in kinds):
            names = " or ".join(sorted(p.value for p, _ in kinds))
            problems.append(f"no verified effect for {names}")
    if intent.unread:
        problems.append("part of the request was not understood, so it cannot be checked")
    return problems
