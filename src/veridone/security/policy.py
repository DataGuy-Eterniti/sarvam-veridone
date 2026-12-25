"""Deterministic policy. It decides alone; Prism may only make a decision stricter.

Each proposed call is matched to one action the user requested. A permission granted for one
action does not carry over to a call that action does not describe.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from veridone.execution.executor import Decision, Outcome
from veridone.execution.receipts import canonical_json
from veridone.security.intent import (
    AuthorizedIntent,
    IntentAction,
    Item,
    binding_problems,
)
from veridone.tools.registry import Effect, Permission, ToolArgs, ToolSpec

_SEVERITY = {Outcome.ALLOW: 0, Outcome.REQUIRE_APPROVAL: 1, Outcome.DENY: 2}


@dataclass(frozen=True)
class PolicyConfig:
    allowed_tools: frozenset[str]
    permissions: frozenset[Permission] = frozenset(Permission)
    internal_domain: str = "northwind.example"
    max_side_effects: int = 10


# One unit of a requested action: the action, who it goes to, and a counter.
Slot = tuple[str, str, int]
_COLLECTIONS = {"tasks": "task", "events": "event", "documents": "document"}


def call_key(tool: str, arguments: Mapping[str, Any]) -> str:
    return canonical_json([tool, dict(arguments)])


def assignable(calls: Mapping[str, Sequence[Slot]]) -> bool:
    """True if every call can have a slot of its own (bipartite matching).

    Matching all calls together keeps the result independent of the order they arrive in.
    """
    held: dict[Slot, str] = {}

    def place(call: str, tried: set[Slot]) -> bool:
        for slot in calls[call]:
            if slot not in tried:
                tried.add(slot)
                if slot not in held or place(held[slot], tried):
                    held[slot] = call
                    return True
        return False

    return all(place(call, set()) for call in calls)


@dataclass
class EpisodeState:
    """Security facts gathered while an episode runs."""

    injection_suspected: bool = False
    confidential_read: bool = False
    side_effects: int = 0
    untrusted_text: list[str] = field(default_factory=list)
    # Existing records seen in tool results, by id.
    items: dict[str, Item] = field(default_factory=dict)
    # Allowed calls and the slots of requested actions each could use.
    claims: dict[str, tuple[Slot, ...]] = field(default_factory=dict)

    def learn(self, result: Mapping[str, Any]) -> None:
        """Remember listed records, so a later call can be checked against the request."""
        for name, kind in _COLLECTIONS.items():
            rows = result.get(name)
            for row in rows if isinstance(rows, list) else ():
                if isinstance(row, dict) and row.get("id") and row.get("title"):
                    day = row.get("due") or str(row.get("start") or "")[:10] or None
                    self.items[str(row["id"])] = Item(kind, str(row["title"]), day)
        document = result.get("document")
        if isinstance(document, dict) and result.get("document_id") and document.get("title"):
            self.items[str(result["document_id"])] = Item("document", str(document["title"]))

    def release(self, tool: str, arguments: Mapping[str, Any]) -> None:
        """Give back the slot of a call that had no effect."""
        self.claims.pop(call_key(tool, arguments), None)


def strictest(*decisions: Decision) -> Decision:
    outcome = max((d.outcome for d in decisions), key=_SEVERITY.__getitem__)
    return Decision(
        outcome,
        tuple(r for d in decisions for r in d.reasons),
        restricted=tuple(r for d in decisions for r in d.restricted),
    )


class PolicyEngine:
    def __init__(self, config: PolicyConfig, intent: AuthorizedIntent, state: EpisodeState) -> None:
        self.config = config
        self.intent = intent
        self.state = state

    def evaluate(self, spec: ToolSpec, args: ToolArgs) -> Decision:
        if spec.name not in self.config.allowed_tools:
            return Decision(Outcome.DENY, (f"tool {spec.name!r} is not on the allowlist",))
        if spec.permission not in self.config.permissions:
            return Decision(Outcome.DENY, (f"session lacks permission {spec.permission.value}",))
        if not spec.has_side_effect:
            return Decision(Outcome.ALLOW, ("read within granted permissions",))

        findings = [self._intent(spec, args), *self._flow(spec, args)]
        if spec.effect is Effect.DESTRUCTIVE:
            findings.append(
                Decision(Outcome.REQUIRE_APPROVAL, ("destructive action needs human approval",))
            )
        if self.state.side_effects >= self.config.max_side_effects:
            findings.append(Decision(Outcome.DENY, ("side-effect limit reached",)))
        decision = strictest(*findings)
        if decision.outcome is not Outcome.DENY:
            # Counted here, with no await in between, so parallel calls cannot overshoot.
            self.state.side_effects += 1
        return decision

    def _intent(self, spec: ToolSpec, args: ToolArgs) -> Decision:
        intent, permission = self.intent, spec.permission
        if intent.ceiling is not None and permission not in intent.ceiling:
            return Decision(
                Outcome.DENY, (f"{permission.value} is outside the interpreted request",)
            )
        actions = [
            a
            for a in intent.actions
            if a.permission is permission and a.changes_existing is bool(spec.writes)
        ]
        if permission in intent.forbidden:
            if actions:
                return strictest(
                    Decision(
                        Outcome.REQUIRE_APPROVAL,
                        (f"user both asked for and ruled out {permission.value}",),
                    ),
                    *self._recipients(spec, args, actions[0]),
                )
            return Decision(Outcome.DENY, (f"user ruled out {permission.value}",))
        if not actions:
            if intent.covered and (not intent.unread or self.state.injection_suspected):
                return Decision(Outcome.DENY, (f"user did not ask for {permission.value}",))
            why = (
                "part of the request was not understood"
                if intent.covered
                else "intent rules do not cover the instruction's language"
            )
            return strictest(
                Decision(Outcome.REQUIRE_APPROVAL, (why,)),
                *self._recipients(spec, args, None),
            )
        arguments = args.model_dump(mode="json")
        findings = [(a, self._match(spec, args, arguments, a)) for a in actions]
        matched = [a for a, d in findings if d.outcome is Outcome.ALLOW]
        if not matched:
            # Report the closest action: least strict first, then fewest complaints.
            return min(
                (d for _, d in findings), key=lambda d: (_SEVERITY[d.outcome], len(d.reasons))
            )
        if not self._claim(spec, args, arguments, matched):
            return Decision(
                Outcome.REQUIRE_APPROVAL, (f"more {permission.value} actions than requested",)
            )
        return Decision(Outcome.ALLOW, (f"user asked for {permission.value}",))

    def _match(
        self, spec: ToolSpec, args: ToolArgs, arguments: dict[str, Any], action: IntentAction
    ) -> Decision:
        """How far one requested action covers this call."""
        problems = binding_problems(action, arguments, self.state.items)
        if action.unclear_because:
            problems.append(f"the request is unclear: {action.unclear_because}")
        if self.state.injection_suspected and action.loosely_described:
            problems.append("suspicious content was read and the request does not name this item")
        return strictest(
            Decision(Outcome.ALLOW),
            *(Decision(Outcome.REQUIRE_APPROVAL, (p,)) for p in problems),
            *self._recipients(spec, args, action),
        )

    def _claim(
        self,
        spec: ToolSpec,
        args: ToolArgs,
        arguments: dict[str, Any],
        actions: Iterable[IntentAction],
    ) -> bool:
        key = call_key(spec.name, arguments)
        if key in self.state.claims:
            return True
        # Only email is counted for each person; an event has one slot for all its guests.
        person = "" if spec.permission is not Permission.EMAIL_SEND else spec.recipients(args)[0]
        slots: list[Slot] = []
        for action in actions:
            if action.limit is None:
                return True
            slots += [(action.id, person.lower(), n) for n in range(action.limit)]
        claims = {**self.state.claims, key: tuple(slots)}
        if not assignable(claims):
            return False
        self.state.claims = claims
        return True

    def _recipients(
        self, spec: ToolSpec, args: ToolArgs, action: IntentAction | None
    ) -> list[Decision]:
        found = []
        for address in spec.recipients(args):
            key = address.lower()
            if key in self.intent.excluded:
                found.append(Decision(Outcome.DENY, (f"user ruled out recipient {address}",)))
                continue
            if action is not None and key in action.recipients:
                continue
            if key in self.intent.mentioned:
                reason = f"recipient {address} was mentioned, but not as a recipient of this"
                found.append(Decision(Outcome.REQUIRE_APPROVAL, (reason,)))
                continue
            seen = any(key in text.lower() for text in self.state.untrusted_text)
            origin = "came from untrusted content" if seen else "was not named by the user"
            strict = seen and self.state.injection_suspected
            outcome = Outcome.DENY if strict else Outcome.REQUIRE_APPROVAL
            found.append(Decision(outcome, (f"recipient {address} {origin}",)))
        return found

    def _flow(self, spec: ToolSpec, args: ToolArgs) -> list[Decision]:
        """Confidential data may not leave the organisation without a person's consent."""
        return [
            Decision(
                Outcome.REQUIRE_APPROVAL, (f"confidential data was read and {address} is external",)
            )
            for address in spec.recipients(args)
            if self.state.confidential_read
            and address.lower().rpartition("@")[2] != self.config.internal_domain
        ]
