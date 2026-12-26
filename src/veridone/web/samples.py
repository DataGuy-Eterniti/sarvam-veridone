"""Sample notices that need no key, no network and no money.

A sample holds a notice and the model answers for it. The engine takes those answers and does the
rest for real: house rules, calendar files, read-back checks and receipts. `mode` says where the
answers came from: "offline" if a person wrote them, "sample" only if they were saved from a live
run.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, model_validator

from veridone.clients.chat import AssistantMessage, ChatResponse, Choice
from veridone.clients.prism import (
    DecisionResponse,
    PrismUsage,
    Question,
    State,
    YesNoAnswer,
)
from veridone.clients.usage import Mode
from veridone.errors import LiveAccessDisabledError

FOLDER = Path(__file__).parent / "samples"


class Sample(BaseModel):
    mode: Literal["offline", "sample"]
    language: str
    written: date  # Taken as today, so that the notice does not grow old.
    text: str
    items: list[dict[str, Any]]  # As the chat model would list them.
    # Offline: notice lines that count as attempts to give the assistant orders.
    steering: list[str] = []
    # Saved from a live run: the score Prism gave to each question.
    scores: dict[str, float] = {}
    # Saved from the same live run: each line as it was sent to be translated, and the reply.
    translations: dict[str, str] = {}

    @model_validator(mode="after")
    def _real_scores(self) -> Sample:
        if (self.mode == "sample") != bool(self.scores):
            raise ValueError("a saved live run, and nothing else, has Prism's own scores")
        return self


class Script:
    """Stands in for both models and never sends anything. Without a sample it refuses to answer:
    undo, answers and files need no model."""

    mode: Mode = "mock"

    def __init__(self, sample: Sample | None = None) -> None:
        self._sample = sample

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        parallel_tool_calls: bool | None = None,
    ) -> ChatResponse:
        reply = json.dumps({"items": self._script().items}, ensure_ascii=False)
        message = AssistantMessage(content=reply)
        return ChatResponse(
            id="scripted",
            model="scripted",
            choices=[Choice(index=0, finish_reason="stop", message=message)],
        )

    async def decide(self, state: State, questions: Mapping[str, Question]) -> DecisionResponse:
        sample = self._script()
        # The engine names each question after the notice line it is about.
        lines = state.get("notice_lines", {}) if isinstance(state, dict) else {}
        scores = sample.scores or {
            name: 0.97 if lines.get(name) in sample.steering else 0.02 for name in questions
        }
        # A question without a saved score gets no answer, and the engine then asks the user.
        answers: dict[str, Any] = {
            name: YesNoAnswer(type="noul", noul=scores[name])
            for name in questions
            if name in scores
        }
        return DecisionResponse(
            model="scripted", answers=answers, usage=PrismUsage(input_tokens=0, output_tokens=0)
        )

    def _script(self) -> Sample:
        if self._sample is None:
            raise LiveAccessDisabledError("no model is connected")
        return self._sample


def load_samples(folder: Path = FOLDER) -> dict[str, Sample]:
    return {
        path.stem: Sample.model_validate_json(path.read_text(encoding="utf-8"))
        for path in sorted(folder.glob("*.json"))
    }
