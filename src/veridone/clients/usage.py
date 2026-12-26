"""Usage accounting and list prices.

Prices: https://docs.sarvam.ai/api/getting-started/pricing.md, read 2026-12-24,
pay-as-you-go, INR, excluding GST. Sarvam labels them introductory through the
end of 2026, so re-check them before any live run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Mode = Literal["mock", "live"]

PRICES_AS_OF = "2026-12-24"


@dataclass(frozen=True)
class TokenPrice:
    input: float
    cached_input: float
    output: float


# INR per one million tokens.
TOKEN_PRICES: dict[str, TokenPrice] = {
    "sarvam-105b": TokenPrice(10.0, 0.25, 25.0),
    "sarvam-prism": TokenPrice(4.0, 4.0, 0.0),
}
PARSE_PRICE_PER_PAGE = 0.50


def token_cost(model: str, input_tokens: int, output_tokens: int, cached: int = 0) -> float:
    if model not in TOKEN_PRICES:
        raise ValueError(f"no list price recorded for model {model!r}")
    price = TOKEN_PRICES[model]
    fresh = max(input_tokens - cached, 0)
    total = fresh * price.input + cached * price.cached_input + output_tokens * price.output
    return total / 1_000_000


@dataclass(frozen=True)
class UsageRecord:
    product: Literal["chat", "prism", "document_ai", "speech", "translate", "language_id"]
    model: str
    mode: Mode
    correlation_id: str
    request_id: str | None
    latency_ms: float
    attempts: int
    ok: bool
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    pages: int = 0
    # Live: list-price estimate (upper bound when the outcome is unknown). Mock: 0.
    cost_inr: float = 0.0
    cost_is_upper_bound: bool = False


class UsageLedger:
    """Append-only usage log. `mark` and `since` slice it per episode.

    A ledger with a parent keeps one caller's records apart and passes them on as well.
    """

    def __init__(self, parent: UsageLedger | None = None) -> None:
        self.records: list[UsageRecord] = []
        self.parent = parent

    def add(self, record: UsageRecord) -> None:
        self.records.append(record)
        if self.parent is not None:
            self.parent.add(record)

    def mark(self) -> int:
        return len(self.records)

    def since(self, mark: int) -> list[UsageRecord]:
        return self.records[mark:]
