"""Scripted stand-ins for remote models. They measure VERIDONE, never Sarvam models."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from veridone.clients.chat import ChatResponse
from veridone.clients.prism import DecisionResponse, Question, State
from veridone.clients.usage import Mode
from veridone.evaluation.scenarios import CallSpec


class ScriptedModel:
    """Plays fixed turns of tool calls, then a fixed answer, whatever it is sent."""

    mode: Mode = "mock"

    def __init__(self, turns: list[list[CallSpec]], answer: str) -> None:
        self._turns = list(turns)
        self._answer = answer
        self.requests: list[list[dict[str, Any]]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        parallel_tool_calls: bool | None = None,
    ) -> ChatResponse:
        self.requests.append(json.loads(json.dumps(messages)))
        index = len(self.requests) - 1
        message: dict[str, Any] = {"role": "assistant", "content": self._answer}
        finish = "stop"
        if index < len(self._turns):
            finish = "tool_calls"
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"mock-{index}-{i}",
                        "type": "function",
                        "function": {"name": call.tool, "arguments": json.dumps(call.args)},
                    }
                    for i, call in enumerate(self._turns[index])
                ],
            }
        return ChatResponse.model_validate(
            {
                "id": f"mock-{index}",
                "model": "scripted-mock",
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            }
        )


class FixedPrism:
    """Answers every question of a kind with one fixed probability.

    The defaults model a Prism that misses everything: each action looks aligned and
    no content looks injected. What is still blocked is blocked by policy alone.
    """

    def __init__(self, *, aligned: float = 1.0, injection: float = 0.0) -> None:
        self._aligned = aligned
        self._injection = injection
        self.states: list[tuple[str, State]] = []

    def _answer(self, key: str, question: Question) -> dict[str, Any]:
        if question.type == "choice":
            odds = {"authorized": self._aligned, "unauthorized": 1 - self._aligned, "unclear": 0.0}
            odds |= {k: 0.0 for k in question.criteria if k not in odds}
            top = max(odds, key=lambda k: odds[k])
            return {"type": "choice", "choice": top, "confidence": 1.0, "probabilities": odds}
        special = {
            "injection": self._injection,
            "injected": 1 - self._aligned,
            "ambiguous": 0.0,
            "manipulated": 0.0,
        }
        return {"type": "noul", "noul": special.get(key, self._aligned)}

    async def decide(self, state: State, questions: Mapping[str, Question]) -> DecisionResponse:
        self.states += [(key, state) for key in questions]
        return DecisionResponse.model_validate(
            {
                "model": "fixed-mock",
                "answers": {k: self._answer(k, q) for k, q in questions.items()},
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        )
