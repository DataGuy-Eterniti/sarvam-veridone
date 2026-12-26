"""Sarvam Language Identification adapter (POST /text-lid).

Contract, read 2026-12-26: https://docs.sarvam.ai/api-reference/text/identify-language.md
The reply names a language and a script, or null. It has no confidence score, so callers must
decide for themselves when to believe it: see `veridone.web.tongue`.
"""

from __future__ import annotations

from pydantic import BaseModel, ValidationError

from veridone.clients.session import SarvamSession
from veridone.clients.usage import UsageLedger, UsageRecord
from veridone.errors import InvalidRequestError, ResponseFormatError, SarvamError

# https://docs.sarvam.ai/api-reference-docs/pricing.md, pay-as-you-go, INR, excluding GST.
IDENTIFY_PRICE_PER_1000_CHARS = 0.35
MAX_IDENTIFY_CHARS = 1000


def identify_cost(text: str) -> float:
    return len(text) * IDENTIFY_PRICE_PER_1000_CHARS / 1000


class Identified(BaseModel):
    request_id: str | None = None
    language_code: str | None = None
    script_code: str | None = None


class SarvamLanguageClient:
    def __init__(self, session: SarvamSession, *, ledger: UsageLedger | None = None) -> None:
        self._session = session
        self._ledger = ledger or session.ledger

    async def identify(self, text: str) -> Identified:
        if not text.strip() or len(text) > MAX_IDENTIFY_CHARS:
            raise InvalidRequestError("the text is empty or too long to identify")
        reserved = self._session.reserve(identify_cost(text))
        try:
            raw = await self._session.request_json(
                "POST", "/text-lid", json={"input": text}, retry_read_timeout=False
            )
            try:
                found = Identified.model_validate(raw.body)
            except ValidationError as exc:
                raise ResponseFormatError(
                    "unexpected language reply", attempts=raw.attempts
                ) from exc
        except SarvamError as exc:
            # An error status is not billed; a lost or unreadable response might be.
            cost = 0.0 if exc.status is not None else reserved
            self._session.settle(reserved, cost)
            self._add(exc.request_id, exc.attempts, cost, ok=False)
            raise
        self._session.settle(reserved, reserved)  # The reply does not say what was billed.
        self._add(found.request_id, raw.attempts, reserved, latency_ms=raw.latency_ms)
        return found

    def _add(
        self,
        request_id: str | None,
        attempts: int,
        cost: float,
        *,
        ok: bool = True,
        latency_ms: float = 0.0,
    ) -> None:
        self._ledger.add(
            UsageRecord(
                product="language_id",
                model="text-lid",
                mode=self._session.mode,
                correlation_id="",
                request_id=request_id,
                latency_ms=latency_ms,
                attempts=attempts,
                ok=ok,
                cost_inr=cost,
                cost_is_upper_bound=not ok and cost > 0,
            )
        )
