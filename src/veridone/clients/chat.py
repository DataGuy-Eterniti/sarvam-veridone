"""Sarvam 105B adapter: POST /v2/chat/completions.

Contract: https://docs.sarvam.ai/api-reference/chat/chat-completions-v2
"""

from __future__ import annotations

import json
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

from veridone.clients.session import RawResponse, SarvamSession
from veridone.clients.usage import Mode, UsageLedger, UsageRecord, token_cost
from veridone.errors import ResponseFormatError, SarvamError

ReasoningEffort = Literal["none", "low", "medium", "high", "max"]


class FunctionCall(BaseModel):
    name: str
    arguments: str  # A JSON string produced by the model; never trusted as valid.


class ToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: FunctionCall


class AssistantMessage(BaseModel):
    role: str = "assistant"
    content: str | None = None
    reasoning_content: str | None = None
    tool_calls: list[ToolCall] | None = None


class Choice(BaseModel):
    index: int
    finish_reason: str
    message: AssistantMessage


class _CompletionDetails(BaseModel):
    reasoning_tokens: int | None = None


class _PromptDetails(BaseModel):
    cached_tokens: int | None = None


class ChatUsage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    completion_tokens_details: _CompletionDetails | None = None
    prompt_tokens_details: _PromptDetails | None = None


class ChatResponse(BaseModel):
    id: str
    model: str
    choices: list[Choice] = Field(min_length=1)
    usage: ChatUsage | None = None


class ChatModel(Protocol):
    """What the agent loop needs from a model."""

    @property
    def mode(self) -> Mode: ...

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        parallel_tool_calls: bool | None = None,
    ) -> ChatResponse: ...


class SarvamChatClient:
    def __init__(
        self,
        session: SarvamSession,
        *,
        max_tokens: int = 4096,  # The documented cap on the Starter tier.
        temperature: float = 0.0,
        reasoning_effort: ReasoningEffort | None = "low",
        seed: int | None = None,
        response_format: dict[str, Any] | None = None,
        ledger: UsageLedger | None = None,
    ) -> None:
        self._session = session
        self._ledger = ledger or session.ledger
        self.model = session.settings.chat_model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.reasoning_effort = reasoning_effort
        self.seed = seed
        self.response_format = response_format

    @property
    def mode(self) -> Mode:
        return self._session.mode

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        parallel_tool_calls: bool | None = None,
    ) -> ChatResponse:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            # "none" turns thinking off. On 2026-12-25 null did not, although one guide says so.
            "reasoning_effort": self.reasoning_effort,
        }
        if self.seed is not None:
            payload["seed"] = self.seed
        if self.response_format is not None:
            payload["response_format"] = self.response_format
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
            if parallel_tool_calls is not None:
                payload["parallel_tool_calls"] = parallel_tool_calls

        # UTF-8 bytes bound the token count from above for byte-level tokenizers.
        prompt_bound = len(json.dumps(payload, ensure_ascii=False).encode())
        reserved = self._session.reserve(token_cost(self.model, prompt_bound, self.max_tokens))
        try:
            raw = await self._session.request_json(
                "POST", "/v2/chat/completions", json=payload, retry_read_timeout=False
            )
        except SarvamError as exc:
            self._record_failure(exc, reserved)
            raise
        return self._finish(raw, reserved)

    def _finish(self, raw: RawResponse, reserved: float) -> ChatResponse:
        try:
            parsed = ChatResponse.model_validate(raw.body)
        except ValidationError as exc:
            error = ResponseFormatError(
                f"unexpected chat response: {exc.error_count()} schema errors",
                attempts=raw.attempts,
            )
            self._record_failure(error, reserved)
            raise error from exc
        usage = parsed.usage
        cached = reasoning = 0
        cost = reserved
        if usage is not None:
            if usage.prompt_tokens_details:
                cached = usage.prompt_tokens_details.cached_tokens or 0
            if usage.completion_tokens_details:
                reasoning = usage.completion_tokens_details.reasoning_tokens or 0
            if self.mode == "live":
                cost = token_cost(self.model, usage.prompt_tokens, usage.completion_tokens, cached)
        self._session.settle(reserved, cost)
        self._ledger.add(
            UsageRecord(
                product="chat",
                model=self.model,
                mode=self.mode,
                correlation_id=raw.correlation_id,
                request_id=parsed.id,
                latency_ms=raw.latency_ms,
                attempts=raw.attempts,
                ok=True,
                input_tokens=usage.prompt_tokens if usage else 0,
                output_tokens=usage.completion_tokens if usage else 0,
                cached_tokens=cached,
                reasoning_tokens=reasoning,
                cost_inr=cost,
                cost_is_upper_bound=usage is None and self.mode == "live",
            )
        )
        return parsed

    def _record_failure(self, exc: SarvamError, reserved: float) -> None:
        # An error status is not billed; a lost or unreadable response might be.
        cost = 0.0 if exc.status is not None else reserved
        self._session.settle(reserved, cost)
        self._ledger.add(
            UsageRecord(
                product="chat",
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
