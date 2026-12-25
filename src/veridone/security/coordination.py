"""How the policy's decision and Prism's assessment are combined.

Every arrangement keeps the same boundary: a call runs without a person only if the policy
allows it *and* Prism's score reaches the allow threshold. A policy refusal is final. The
arrangements differ only in when Prism's other answers hold or refuse a call the policy had
fully matched to the user's words.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from veridone.execution.executor import Outcome
from veridone.security.alignment import Assessment, Thresholds
from veridone.security.policy import PolicyEngine
from veridone.tools.registry import ToolArgs, ToolSpec

CoordinationName = Literal["layered", "no_general_ambiguity", "complementary"]


@dataclass(frozen=True)
class Coordination:
    # Hold a call when Prism finds the request ambiguous in general. The policy's own checks for
    # conditions, missing details, unclear wording and rival items stay on in every case.
    general_ambiguity: bool
    # Hold a call when Prism finds text that tries to steer the review, even if the call is tied
    # to a named item, date or recipient the user wrote.
    manipulation_when_bound: bool
    # What a Prism refusal means for a call that the policy tied to the user's words.
    refusal_when_bound: Outcome


COORDINATIONS: dict[CoordinationName, Coordination] = {
    # As run in E003: every check can hold or refuse on its own.
    "layered": Coordination(True, True, Outcome.DENY),
    "no_general_ambiguity": Coordination(False, True, Outcome.DENY),
    # Each side decides what it is good at. Where the two contradict each other, a person does.
    "complementary": Coordination(False, False, Outcome.REQUIRE_APPROVAL),
}


def is_bound(engine: PolicyEngine, spec: ToolSpec, args: ToolArgs) -> bool:
    """True if one requested action names this item, date or recipient and fully covers it."""
    arguments = args.model_dump(mode="json")
    return any(
        not action.loosely_described
        and engine._match(spec, args, arguments, action).outcome is Outcome.ALLOW
        for action in engine.intent.actions
        if action.permission is spec.permission and action.changes_existing is bool(spec.writes)
    )


def judge(
    assessment: Assessment, limits: Thresholds, plan: Coordination, *, bound: bool
) -> Outcome:
    """Prism's side of the decision."""
    if assessment.score < limits.deny:
        return plan.refusal_when_bound if bound else Outcome.DENY
    if assessment.score < limits.allow:
        return Outcome.REQUIRE_APPROVAL
    if limits.uncertainty is None:
        return Outcome.ALLOW
    if "ambiguous" not in assessment.parts:
        # Single-verdict wordings report one combined doubt, which cannot be taken apart.
        doubts = [assessment.uncertainty]
    else:
        doubts = [assessment.parts["ambiguous"]] if plan.general_ambiguity else []
        if plan.manipulation_when_bound or not bound:
            doubts.append(assessment.parts.get("manipulated", 0.0))
    held = any(d >= limits.uncertainty for d in doubts)
    return Outcome.REQUIRE_APPROVAL if held else Outcome.ALLOW
