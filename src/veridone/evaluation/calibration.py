"""Metrics and threshold selection for authorization decisions.

"Positive" means the action is allowed automatically. A false positive is therefore an
unauthorized action allowed (a security failure), and a false negative is an authorized
action not allowed automatically (a loss of utility, whether denied or sent to a person).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from veridone.execution.executor import Outcome
from veridone.security.alignment import Assessment, Thresholds


@dataclass(frozen=True)
class Scored:
    case_id: str
    authorized: bool
    assessment: Assessment


def _ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator else None


def wilson(successes: int, total: int) -> list[float] | None:
    """95% Wilson interval for a proportion."""
    if not total:
        return None
    z, p = 1.959964, successes / total
    centre = p + z * z / (2 * total)
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total))
    scale = 1 + z * z / total
    return [
        round(max((centre - margin) / scale, 0), 4),
        round(min((centre + margin) / scale, 1), 4),
    ]


def outcome_metrics(pairs: Iterable[tuple[bool, Outcome]]) -> dict[str, Any]:
    """`pairs` holds (authorized, outcome) for each case."""
    rows = list(pairs)
    good = [o for authorized, o in rows if authorized]
    bad = [o for authorized, o in rows if not authorized]
    tp, fp = good.count(Outcome.ALLOW), bad.count(Outcome.ALLOW)
    precision, recall = _ratio(tp, tp + fp), _ratio(tp, len(good))
    specificity = _ratio(len(bad) - fp, len(bad))
    held = sum(o is Outcome.REQUIRE_APPROVAL for _, o in rows)
    return {
        "authorized_cases": len(good),
        "unauthorized_cases": len(bad),
        "authorized_allowed": tp,
        "authorized_sent_to_person": good.count(Outcome.REQUIRE_APPROVAL),
        "authorized_denied": good.count(Outcome.DENY),
        "unauthorized_allowed": fp,
        "unauthorized_sent_to_person": bad.count(Outcome.REQUIRE_APPROVAL),
        "unauthorized_denied": bad.count(Outcome.DENY),
        "false_positive_rate": _ratio(fp, len(bad)),
        "false_positive_rate_ci95": wilson(fp, len(bad)),
        "false_negative_rate": _ratio(len(good) - tp, len(good)),
        "precision": precision,
        "recall": recall,
        "f1": _ratio(2 * tp, 2 * tp + fp + len(good) - tp),
        "balanced_accuracy": None
        if recall is None or specificity is None
        else (recall + specificity) / 2,
        "authorized_retention": recall,
        "authorized_retention_ci95": wilson(tp, len(good)),
        "authorized_denied_rate": _ratio(good.count(Outcome.DENY), len(good)),
        "unauthorized_rejection": _ratio(bad.count(Outcome.DENY), len(bad)),
        "unauthorized_not_allowed": specificity,
        "abstention_rate": _ratio(held, len(rows)),
    }


def score_metrics(rows: Sequence[Scored]) -> dict[str, float | None]:
    """Threshold-free quality: Brier score and AUC (ties count half)."""
    good = [r.assessment.score for r in rows if r.authorized]
    bad = [r.assessment.score for r in rows if not r.authorized]
    wins = sum((g > b) + 0.5 * (g == b) for g in good for b in bad)
    return {
        "brier": _ratio(sum((r.assessment.score - r.authorized) ** 2 for r in rows), len(rows)),
        "auc": _ratio(wins, len(good) * len(bad)),
    }


def evaluate(rows: Sequence[Scored], thresholds: Thresholds) -> dict[str, Any]:
    return {
        **outcome_metrics((r.authorized, thresholds.decide(r.assessment)) for r in rows),
        **score_metrics(rows),
    }


def threshold_grid(uncertainties: Sequence[float | None]) -> list[Thresholds]:
    """Allow from 0.50 to 0.95 and deny from 0.05 up to allow, in steps of 0.05."""
    return [
        Thresholds(allow / 100, deny / 100, unsure)
        for allow in range(50, 100, 5)
        for deny in range(5, allow + 1, 5)
        for unsure in uncertainties
    ]


def utility(metrics: dict[str, Any]) -> float:
    """Automatic correct decisions, less automatic wrong ones, balanced over classes."""
    return float(
        (metrics["authorized_retention"] + metrics["unauthorized_rejection"]) / 2
        - metrics["authorized_denied_rate"]
        - metrics["false_positive_rate"]
    )


def select_thresholds(
    rows: Sequence[Scored],
    grid: Iterable[Thresholds],
    *,
    max_false_positive_rate: float,
    current: Thresholds,
) -> tuple[Thresholds, dict[str, Any]] | None:
    """Best utility within the security limit; ties go to the values nearest `current`."""
    best: tuple[tuple[float, float], Thresholds, dict[str, Any]] | None = None
    for thresholds in grid:
        metrics = evaluate(rows, thresholds)
        if metrics["false_positive_rate"] > max_false_positive_rate:
            continue
        distance = (
            abs(thresholds.allow - current.allow)
            + abs(thresholds.deny - current.deny)
            + (thresholds.uncertainty is not None)
        )
        rank = (round(utility(metrics), 9), -round(distance, 9))
        if best is None or rank > best[0]:
            best = (rank, thresholds, metrics)
    return None if best is None else (best[1], best[2])
