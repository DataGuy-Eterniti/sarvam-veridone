"""Sarvam Document AI adapter: Parse jobs under /doc-ai/v1/job.

Contract: https://docs.sarvam.ai/doc-ai/getting-started/quickstart-api
Text returned here comes from outside the trust boundary; label it untrusted.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, TypeVar

from pydantic import BaseModel, Field, ValidationError

from veridone.clients.session import RawResponse, SarvamSession
from veridone.clients.usage import PARSE_PRICE_PER_PAGE, UsageLedger, UsageRecord
from veridone.errors import (
    InvalidRequestError,
    RequestTimeoutError,
    ResponseFormatError,
    SarvamError,
)

M = TypeVar("M", bound=BaseModel)

TERMINAL = frozenset({"completed", "partially_completed", "failed", "rejected"})
MAX_PARSE_BYTES = 100 * 1024 * 1024
MAX_PARSE_PAGES = 20


class StartedJob(BaseModel):
    job_id: str = Field(pattern=r"^[A-Za-z0-9_-]+$")  # Interpolated into later paths.
    status: str
    run_id: str


class JobUsage(BaseModel):
    pages_total: int = 0
    pages_processed: int = 0
    pages_succeeded: int = 0
    pages_failed: int = 0


class JobFailure(BaseModel):
    code: str
    message: str
    retryable: bool


class JobStatus(BaseModel):
    job_id: str
    status: str
    usage: JobUsage
    error: JobFailure | None = None


class ParsedBlock(BaseModel):
    text: str = ""
    layout_tag: str | None = None
    reading_order: int = 0


class ParsedPage(BaseModel):
    page_num: int = 0
    blocks: list[ParsedBlock] = []


class ParsedDocument(BaseModel):
    filename: str = ""
    status: str = ""
    pages: list[ParsedPage] = []

    @property
    def text(self) -> str:
        return "\n\n".join(
            block.text
            for page in sorted(self.pages, key=lambda p: p.page_num)
            for block in sorted(page.blocks, key=lambda b: b.reading_order)
            if block.text
        )


class ParseResult(BaseModel):
    job_id: str
    status: str
    usage: JobUsage
    documents: list[ParsedDocument]


class SarvamDocumentClient:
    def __init__(
        self,
        session: SarvamSession,
        *,
        poll_interval_s: float = 5.0,
        ledger: UsageLedger | None = None,
    ) -> None:
        self._session = session
        self._ledger = ledger or session.ledger
        self.poll_interval_s = poll_interval_s

    async def parse(
        self,
        filename: str,
        content: bytes,
        content_type: str,
        *,
        language: str = "en-IN",
        max_pages: int = MAX_PARSE_PAGES,
        job_timeout_s: float = 300.0,
    ) -> ParseResult:
        """Submit, wait for, and fetch a Parse job. `max_pages` sizes the budget hold."""
        job = await self.submit_parse(
            filename, content, content_type, language=language, max_pages=max_pages
        )
        status = await self.wait(job.job_id, timeout_s=job_timeout_s)
        if status.status not in {"completed", "partially_completed"}:
            detail = f": {status.error.code}" if status.error else ""
            raise SarvamError(f"parse job {status.status}{detail}")
        return await self.results(job.job_id)

    async def submit_parse(
        self,
        filename: str,
        content: bytes,
        content_type: str,
        *,
        language: str,
        max_pages: int = MAX_PARSE_PAGES,
    ) -> StartedJob:
        if len(content) > MAX_PARSE_BYTES:
            raise InvalidRequestError("file is over the 100 MiB Parse limit")
        if not 1 <= max_pages <= MAX_PARSE_PAGES:
            raise InvalidRequestError(f"Parse accepts 1 to {MAX_PARSE_PAGES} pages")
        reserved = self._session.reserve(max_pages * PARSE_PRICE_PER_PAGE)
        try:
            raw = await self._session.request_json(
                "POST",
                "/doc-ai/v1/job/parse",
                data={"language": language, "output_format": "json"},
                files={"file": (filename, content, content_type)},
                # The service de-duplicates on this key, so any retry is safe.
                headers={"Idempotency-Key": uuid.uuid4().hex},
                retry_read_timeout=True,
            )
        except SarvamError as exc:
            cost = 0.0 if exc.status is not None else reserved
            self._session.settle(reserved, cost)
            self._record(None, exc.attempts, 0.0, "", ok=False, pages=0, cost=cost)
            raise
        # Page count is not known yet, so the full hold stays committed.
        self._record(
            raw.body.get("job_id"),
            raw.attempts,
            raw.latency_ms,
            raw.correlation_id,
            ok=True,
            pages=max_pages if self._session.mode == "live" else 0,
            cost=reserved,
        )
        return _parse_model(StartedJob, raw)

    async def status(self, job_id: str) -> JobStatus:
        return _parse_model(JobStatus, await self._get(f"/doc-ai/v1/job/{job_id}/status"))

    async def results(self, job_id: str) -> ParseResult:
        return _parse_model(ParseResult, await self._get(f"/doc-ai/v1/job/{job_id}/results"))

    async def wait(self, job_id: str, *, timeout_s: float) -> JobStatus:
        deadline = time.monotonic() + timeout_s
        while True:
            status = await self.status(job_id)
            if status.status in TERMINAL:
                return status
            if time.monotonic() + self.poll_interval_s > deadline:
                raise RequestTimeoutError(f"job {job_id} was {status.status} at the deadline")
            await asyncio.sleep(self.poll_interval_s)

    async def _get(self, path: str) -> RawResponse:
        return await self._session.request_json("GET", path, retry_read_timeout=True)

    def _record(
        self,
        request_id: Any,
        attempts: int,
        latency_ms: float,
        correlation_id: str,
        *,
        ok: bool,
        pages: int,
        cost: float,
    ) -> None:
        self._ledger.add(
            UsageRecord(
                product="document_ai",
                model="sarvam-vision-v1",
                mode=self._session.mode,
                correlation_id=correlation_id,
                request_id=str(request_id) if request_id else None,
                latency_ms=latency_ms,
                attempts=attempts,
                ok=ok,
                pages=pages,
                cost_inr=cost,
                cost_is_upper_bound=cost > 0,
            )
        )


def _parse_model(model: type[M], raw: RawResponse) -> M:
    try:
        return model.model_validate(raw.body)
    except ValidationError as exc:
        raise ResponseFormatError(
            f"unexpected Document AI response: {exc.error_count()} schema errors",
            attempts=raw.attempts,
        ) from exc
