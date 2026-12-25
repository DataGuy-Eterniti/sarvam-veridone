"""Shared HTTP session: live gate, halt latch, budget, retries and usage records."""

from __future__ import annotations

import asyncio
import json as jsonlib
import random
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from veridone.clients.usage import Mode, UsageLedger
from veridone.config import Settings
from veridone.errors import (
    AuthenticationError,
    BudgetExceededError,
    HaltError,
    InsufficientCreditsError,
    InvalidRequestError,
    LiveAccessDisabledError,
    LiveExecutionHaltedError,
    PermissionDeniedError,
    RateLimitError,
    RequestTimeoutError,
    ResponseFormatError,
    SarvamError,
    ServerError,
    TransportError,
)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503})
_BILLING_CODES = frozenset({"insufficient_quota_error", "seat_budget_exhausted_error"})


# Response headers whose values are safe and useful to keep as evidence.
_TRACED_HEADERS = frozenset({"date", "content-type", "retry-after", "x-request-id"})

TraceSink = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class RawResponse:
    body: dict[str, Any]
    correlation_id: str
    attempts: int
    latency_ms: float


class SarvamSession:
    """One session is shared by every adapter so that a halt stops all of them.

    Passing an `httpx.MockTransport` puts the session in mock mode: nothing leaves
    the process and every record is labelled `mock`. Any other use is live and must
    pass the gate in `Settings.live_blockers`.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        mock_transport: httpx.MockTransport | None = None,
        ledger: UsageLedger | None = None,
        trace: TraceSink | None = None,
    ) -> None:
        if mock_transport is not None and not isinstance(mock_transport, httpx.MockTransport):
            raise TypeError("mock_transport must be an httpx.MockTransport")
        self.settings = settings
        self.mode: Mode = "mock" if mock_transport is not None else "live"
        self.ledger = ledger or UsageLedger()
        self.halted_by: HaltError | None = None
        self._trace_sink = trace
        self._committed_inr = 0.0
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=httpx.Timeout(settings.read_timeout_s, connect=settings.connect_timeout_s),
            transport=mock_transport,
            follow_redirects=False,
        )

    async def __aenter__(self) -> SarvamSession:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def committed_inr(self) -> float:
        """Live spend so far plus reservations for requests in flight."""
        return self._committed_inr

    def reserve(self, worst_case_inr: float) -> float:
        """Hold budget before sending. Returns the amount held (0 in mock mode)."""
        self.check_open()
        if self.mode == "mock":
            return 0.0
        limit = self.settings.live_budget_inr
        if self._committed_inr + worst_case_inr > limit:
            raise self._halt(
                BudgetExceededError(
                    f"request could cost up to INR {worst_case_inr:.4f}; "
                    f"{self._committed_inr:.4f} of {limit:.4f} is already committed"
                )
            )
        self._committed_inr += worst_case_inr
        return worst_case_inr

    def settle(self, reserved: float, actual: float) -> None:
        if self.mode == "live":
            self._committed_inr += actual - reserved

    def check_open(self) -> None:
        if self.halted_by is not None:
            raise LiveExecutionHaltedError(
                f"halted by an earlier error: {self.halted_by.message}",
                status=self.halted_by.status,
                code=self.halted_by.code,
                request_id=self.halted_by.request_id,
            )
        if self.mode == "live" and (blockers := self.settings.live_blockers()):
            raise LiveAccessDisabledError("live API access is disabled: " + "; ".join(blockers))

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        data: Mapping[str, str] | None = None,
        files: Any = None,
        headers: Mapping[str, str] | None = None,
        retry_read_timeout: bool,
        trace: TraceSink | None = None,
    ) -> RawResponse:
        """Send a request with bounded retries.

        `retry_read_timeout` must be False where a timed-out request may already
        have been billed and cannot be de-duplicated by the service.
        """
        correlation_id = uuid.uuid4().hex
        started = time.perf_counter()
        attempt = 0
        while True:
            self.check_open()
            attempt += 1
            retry_after: float | None = None
            error: SarvamError
            sent = time.perf_counter()
            try:
                response = await self._http.request(
                    method,
                    path,
                    json=json,
                    data=data,
                    files=files,
                    headers={**self._auth_headers(), **(headers or {})},
                )
            except httpx.TimeoutException as exc:
                self._trace(trace, correlation_id, attempt, sent, method, path, json, exc)
                error = RequestTimeoutError(
                    f"{type(exc).__name__} on {method} {path}", attempts=attempt
                )
                never_sent = isinstance(exc, httpx.ConnectTimeout | httpx.PoolTimeout)
                retryable = never_sent or retry_read_timeout
            except httpx.TransportError as exc:
                self._trace(trace, correlation_id, attempt, sent, method, path, json, exc)
                error = TransportError(f"{type(exc).__name__} on {method} {path}", attempts=attempt)
                retryable = isinstance(exc, httpx.ConnectError) or retry_read_timeout
            else:
                self._trace(trace, correlation_id, attempt, sent, method, path, json, response)
                if response.is_success:
                    return RawResponse(
                        body=_json_object(response, attempt),
                        correlation_id=correlation_id,
                        attempts=attempt,
                        latency_ms=(time.perf_counter() - started) * 1000,
                    )
                error = error_from_response(response, attempt)
                if isinstance(error, HaltError):
                    raise self._halt(error)
                retryable = response.status_code in RETRYABLE_STATUS
                retry_after = _retry_after(response)

            if not retryable or attempt > self.settings.max_retries:
                raise error
            delay = self._delay(attempt, retry_after)
            if delay is None:
                raise error
            await asyncio.sleep(delay)

    def _trace(
        self,
        extra: TraceSink | None,
        correlation_id: str,
        attempt: int,
        sent: float,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        outcome: httpx.Response | Exception,
    ) -> None:
        """Report one attempt. Request headers are left out, so the key is never included;
        the final replacement covers a service that echoes the key back."""
        sinks = [s for s in (self._trace_sink, extra) if s is not None]
        if not sinks:
            return
        entry: dict[str, Any] = {
            "mode": self.mode,
            "correlation_id": correlation_id,
            "attempt": attempt,
            "method": method,
            "path": path,
            "request": body,
            "elapsed_ms": (time.perf_counter() - sent) * 1000,
        }
        if isinstance(outcome, httpx.Response):
            entry["status"] = outcome.status_code
            entry["response_headers"] = {
                k: v for k, v in outcome.headers.items() if k.lower() in _TRACED_HEADERS
            }
            entry["response_header_names"] = sorted(set(outcome.headers.keys()))
            try:
                entry["response"] = outcome.json()
            except ValueError:
                entry["response_text"] = outcome.text[:2000]
        else:
            entry["status"] = None
            entry["exception"] = type(outcome).__name__
        text = jsonlib.dumps(entry, ensure_ascii=False)
        if key := self.settings.sarvam_api_key.get_secret_value():
            text = text.replace(key, "[REDACTED]")
        for sink in sinks:
            sink(jsonlib.loads(text))

    def _delay(self, attempt: int, retry_after: float | None) -> float | None:
        cap = self.settings.backoff_max_s
        if retry_after is not None:
            # Retrying before the service asked is pointless, so give up instead.
            return retry_after if retry_after <= cap else None
        ceiling = min(self.settings.backoff_base_s * 2 ** (attempt - 1), cap)
        return ceiling * random.uniform(0.5, 1.0)  # noqa: S311 - jitter, not security

    def _halt(self, error: HaltError) -> HaltError:
        if self.halted_by is None:
            self.halted_by = error
        return error

    def _auth_headers(self) -> dict[str, str]:
        key = "mock-key" if self.mode == "mock" else self.settings.sarvam_api_key.get_secret_value()
        return {"api-subscription-key": key}


def error_from_response(response: httpx.Response, attempts: int) -> SarvamError:
    """Map both documented error shapes (model APIs and Document AI) to one hierarchy."""
    try:
        body = response.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    nested = body.get("error")
    source = nested if isinstance(nested, dict) else body
    code = source.get("code") or body.get("code")
    message = source.get("message") or body.get("message") or body.get("detail")
    status = response.status_code

    kind: type[SarvamError]
    if status == 402 or code in _BILLING_CODES:
        kind = InsufficientCreditsError
    elif status == 401 or code == "invalid_api_key_error":
        kind = AuthenticationError
    elif status == 403:
        kind = PermissionDeniedError
    elif status == 429:
        kind = RateLimitError
    elif status >= 500:
        kind = ServerError
    else:
        kind = InvalidRequestError
    return kind(
        str(message or f"HTTP {status}"),
        status=status,
        code=str(code) if code else None,
        request_id=source.get("request_id") or body.get("request_id"),
        attempts=attempts,
    )


def _json_object(response: httpx.Response, attempts: int) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise ResponseFormatError("response body is not JSON", attempts=attempts) from exc
    if not isinstance(body, dict):
        raise ResponseFormatError("response body is not a JSON object", attempts=attempts)
    return body


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(float(response.headers["Retry-After"]), 0.0)
    except (KeyError, ValueError):
        return None
