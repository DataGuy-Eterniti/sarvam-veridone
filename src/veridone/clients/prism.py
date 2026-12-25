"""Sarvam Prism adapter: POST /v2/systemone (the Decisions API).

Contract: https://docs.sarvam.ai/api/token-factory/models/sarvam-prism
Prism returns probabilities for typed questions and generates no text.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from veridone.clients.session import SarvamSession
from veridone.clients.usage import Mode, UsageLedger, UsageRecord, token_cost
from veridone.errors import ResponseFormatError, SarvamError

State = str | dict[str, Any] | list[Any]


class _Question(BaseModel):
    model_config = ConfigDict(extra="forbid")


class YesNoQuestion(_Question):
    type: Literal["noul"] = "noul"
    instructions: str
    # Documented keys are exactly "true" and "false".
    criteria: dict[Literal["true", "false"], str] | None = None


class ChoiceQuestion(_Question):
    type: Literal["choice"] = "choice"
    instructions: str | None = None
    criteria: dict[str, str | None] = Field(min_length=2, max_length=255)


class ScoreQuestion(_Question):
    type: Literal["score"] = "score"
    instructions: str | None = None
    criteria: list[str] = Field(min_length=2, max_length=10)


Question = YesNoQuestion | ChoiceQuestion | ScoreQuestion
Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class YesNoAnswer(BaseModel):
    type: Literal["noul"]
    noul: Probability


class ChoiceAnswer(BaseModel):
    type: Literal["choice"]
    choice: str
    confidence: Probability
    probabilities: dict[str, Probability]


class ScoreAnswer(BaseModel):
    type: Literal["score"]
    score: float
    confidence: Probability
    legend: dict[str, str]
    probabilities: dict[str, Probability]


Answer = Annotated[YesNoAnswer | ChoiceAnswer | ScoreAnswer, Field(discriminator="type")]


class PrismUsage(BaseModel):
    input_tokens: int
    output_tokens: int


class DecisionResponse(BaseModel):
    model: str
    answers: dict[str, Answer]
    usage: PrismUsage


class DecisionModel(Protocol):
    """What the security gate needs from a decision model."""

    async def decide(self, state: State, questions: Mapping[str, Question]) -> DecisionResponse: ...


class SarvamPrismClient:
    def __init__(self, session: SarvamSession, *, ledger: UsageLedger | None = None) -> None:
        self._session = session
        self._ledger = ledger or session.ledger
        self.model = session.settings.prism_model

    @property
    def mode(self) -> Mode:
        return self._session.mode

    async def decide(self, state: State, questions: Mapping[str, Question]) -> DecisionResponse:
        if not questions:
            raise ValueError("at least one question is required")
        payload = {
            "model": self.model,
            "state": state,
            "questions": {k: q.model_dump(exclude_none=True) for k, q in questions.items()},
        }
        bound = len(json.dumps(payload, ensure_ascii=False).encode())
        # The state is rendered once per question internally; bound for that case.
        reserved = self._session.reserve(token_cost(self.model, bound * len(questions), 0))
        try:
            raw = await self._session.request_json(
                "POST", "/v2/systemone", json=payload, retry_read_timeout=True
            )
            try:
                parsed = DecisionResponse.model_validate(raw.body)
            except ValidationError as exc:
                raise ResponseFormatError(
                    f"unexpected Prism response: {exc.error_count()} schema errors",
                    attempts=raw.attempts,
                ) from exc
            for key, question in questions.items():
                if key not in parsed.answers or parsed.answers[key].type != question.type:
                    raise ResponseFormatError(f"Prism did not answer question {key!r}")
        except SarvamError as exc:
            cost = 0.0 if exc.status is not None else reserved
            self._session.settle(reserved, cost)
            self._ledger.add(
                UsageRecord(
                    product="prism",
                    model=self.model,
                    mode=self.mode,
                    correlation_id="",
                    request_id=exc.request_id,
                    latency_ms=0.0,
                    attempts=exc.attempts,
                    ok=False,
                    cost_inr=cost,
                    cost_is_upper_bound=cost > 0,
                )
            )
            raise
        cost = 0.0
        if self.mode == "live":
            cost = token_cost(self.model, parsed.usage.input_tokens, parsed.usage.output_tokens)
        self._session.settle(reserved, cost)
        self._ledger.add(
            UsageRecord(
                product="prism",
                model=self.model,
                mode=self.mode,
                correlation_id=raw.correlation_id,
                request_id=None,  # Successful Prism responses carry no documented ID.
                latency_ms=raw.latency_ms,
                attempts=raw.attempts,
                ok=True,
                input_tokens=parsed.usage.input_tokens,
                output_tokens=parsed.usage.output_tokens,
                cost_inr=cost,
            )
        )
        return parsed
