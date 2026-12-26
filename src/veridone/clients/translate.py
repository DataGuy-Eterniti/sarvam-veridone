"""Sarvam Translate adapter (POST /translate).

Contract, read 2026-12-26: https://docs.sarvam.ai/api-reference/text/translate-text
Sarvam documents no way to protect numbers or names, so callers must check them: see
`veridone.notice.meaning`.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, ValidationError

from veridone.clients.session import SarvamSession
from veridone.clients.usage import UsageLedger, UsageRecord
from veridone.errors import InvalidRequestError, ResponseFormatError, SarvamError

TRANSLATE_MODEL = "sarvam-translate:v1"  # Must be sent: the API falls back to mayura:v1.
# https://docs.sarvam.ai/api/getting-started/pricing, pay-as-you-go, INR, excluding GST.
TRANSLATE_PRICE_PER_1000_CHARS = 2.00
MAX_TRANSLATE_CHARS = 2000


def translate_cost(text: str) -> float:
    """List price in INR, counting Unicode code points as characters."""
    return len(text) * TRANSLATE_PRICE_PER_1000_CHARS / 1000


class _Translation(BaseModel):
    request_id: str | None = None
    translated_text: str = Field(min_length=1)


class SarvamTranslateClient:
    def __init__(self, session: SarvamSession, *, ledger: UsageLedger | None = None) -> None:
        self._session = session
        self._ledger = ledger or session.ledger

    async def translate(self, text: str, *, source: str, target: str) -> str:
        if not text.strip() or len(text) > MAX_TRANSLATE_CHARS:
            raise InvalidRequestError("the text is empty or too long to translate")
        reserved = self._session.reserve(translate_cost(text))
        try:
            raw = await self._session.request_json(
                "POST",
                "/translate",
                json={
                    "input": text,
                    "source_language_code": source,
                    "target_language_code": target,
                    "model": TRANSLATE_MODEL,
                    "mode": "formal",
                    "numerals_format": "international",
                },
                retry_read_timeout=False,
            )
            try:
                parsed = _Translation.model_validate(raw.body)
            except ValidationError as exc:
                raise ResponseFormatError(
                    "unexpected translate response", attempts=raw.attempts
                ) from exc
        except SarvamError as exc:
            # An error status is not billed; a lost or unreadable response might be.
            cost = 0.0 if exc.status is not None else reserved
            self._session.settle(reserved, cost)
            self._add(exc.request_id, exc.attempts, cost, ok=False)
            raise
        self._session.settle(reserved, reserved)  # The reply does not say what was billed.
        self._add(parsed.request_id, raw.attempts, reserved, latency_ms=raw.latency_ms)
        return parsed.translated_text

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
                product="translate",
                model=TRANSLATE_MODEL,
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
