"""Adapters against a mock transport. No request leaves the process."""

from __future__ import annotations

import json

import httpx
import pytest

from veridone.clients.chat import SarvamChatClient
from veridone.clients.document_ai import SarvamDocumentClient
from veridone.clients.prism import ChoiceQuestion, SarvamPrismClient, YesNoQuestion
from veridone.clients.session import SarvamSession
from veridone.clients.usage import token_cost
from veridone.config import Settings
from veridone.errors import (
    AuthenticationError,
    BudgetExceededError,
    InsufficientCreditsError,
    InvalidRequestError,
    LiveAccessDisabledError,
    LiveExecutionHaltedError,
    PermissionDeniedError,
    RateLimitError,
    RequestTimeoutError,
    ResponseFormatError,
    ServerError,
)

pytestmark = pytest.mark.anyio

CHAT_OK = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 1,
    "model": "sarvam-105b",
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "list_tasks", "arguments": "{}"},
                    }
                ],
            },
        }
    ],
    "usage": {
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "total_tokens": 120,
        "prompt_tokens_details": {"cached_tokens": 40},
        "completion_tokens_details": {"reasoning_tokens": 5},
    },
}
MESSAGES = [{"role": "user", "content": "hi"}]


class Server:
    """Replies with queued items and records requests. The last item repeats."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, type) and issubclass(reply, Exception):
            raise reply("simulated", request=request)
        status, body, *headers = reply
        return httpx.Response(status, json=body, headers=headers[0] if headers else None)


def session(settings, server):
    return SarvamSession(settings, mock_transport=httpx.MockTransport(server))


def error(code, message="nope"):
    return {"error": {"message": message, "code": code, "request_id": "req_9"}}


async def test_chat_request_and_response_contract(settings):
    server = Server((200, CHAT_OK))
    async with session(settings, server) as s:
        tools = [{"type": "function", "function": {"name": "list_tasks"}}]
        reply = await SarvamChatClient(s).complete(MESSAGES, tools, parallel_tool_calls=True)
    request = server.requests[0]
    body = json.loads(request.content)
    assert str(request.url) == "https://api.sarvam.ai/v2/chat/completions"
    assert "api-subscription-key" in request.headers
    assert body["model"] == "sarvam-105b"
    assert body["parallel_tool_calls"] is True
    assert reply.choices[0].message.tool_calls[0].function.name == "list_tasks"
    record = s.ledger.records[0]
    assert (record.input_tokens, record.output_tokens) == (100, 20)
    assert (record.cached_tokens, record.reasoning_tokens) == (40, 5)
    assert record.request_id == "chatcmpl-1"
    assert (record.mode, record.cost_inr) == ("mock", 0.0)


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (403, error("invalid_api_key_error"), AuthenticationError),
        (401, {"status": 401, "code": "UNAUTHORIZED", "message": "bad key"}, AuthenticationError),
        (403, {"status": 403, "code": "FORBIDDEN", "message": "no"}, PermissionDeniedError),
        (402, error("insufficient_quota_error"), InsufficientCreditsError),
        (429, error("seat_budget_exhausted_error"), InsufficientCreditsError),
    ],
)
async def test_halt_errors_are_not_retried_and_stop_every_adapter(settings, status, body, kind):
    server = Server((status, body))
    async with session(settings, server) as s:
        with pytest.raises(kind):
            await SarvamChatClient(s).complete(MESSAGES, [])
        with pytest.raises(LiveExecutionHaltedError):
            await SarvamPrismClient(s).decide("x", {"q": YesNoQuestion(instructions="?")})
        with pytest.raises(LiveExecutionHaltedError):
            await SarvamDocumentClient(s).status("job_1")
    assert len(server.requests) == 1


async def test_error_details_are_structured(settings):
    async with session(settings, Server((400, error("invalid_request_error", "bad n")))) as s:
        with pytest.raises(InvalidRequestError) as caught:
            await SarvamChatClient(s).complete(MESSAGES, [])
    e = caught.value
    assert (e.status, e.code, e.request_id, e.message, e.attempts) == (
        400,
        "invalid_request_error",
        "req_9",
        "bad n",
        1,
    )
    assert s.ledger.records[0].ok is False


async def test_transient_errors_are_retried_then_succeed(settings):
    server = Server((503, error("model_overloaded")), (502, {}), (200, CHAT_OK))
    async with session(settings, server) as s:
        await SarvamChatClient(s).complete(MESSAGES, [])
    assert s.ledger.records[0].attempts == 3


async def test_retries_are_bounded(settings):
    server = Server((503, error("model_overloaded")))
    async with session(settings, server) as s:
        with pytest.raises(ServerError):
            await SarvamChatClient(s).complete(MESSAGES, [])
    assert len(server.requests) == settings.max_retries + 1


async def test_retry_after_beyond_cap_is_not_retried(settings):
    server = Server((429, error("rate_limit_exceeded_error"), {"Retry-After": "3600"}))
    async with session(settings, server) as s:
        with pytest.raises(RateLimitError):
            await SarvamChatClient(s).complete(MESSAGES, [])
    assert len(server.requests) == 1


async def test_chat_read_timeout_is_not_retried_because_it_may_be_billed(settings):
    server = Server(httpx.ReadTimeout)
    async with session(settings, server) as s:
        with pytest.raises(RequestTimeoutError):
            await SarvamChatClient(s).complete(MESSAGES, [])
    assert len(server.requests) == 1


async def test_connect_timeout_is_retried(settings):
    server = Server(httpx.ConnectTimeout, (200, CHAT_OK))
    async with session(settings, server) as s:
        await SarvamChatClient(s).complete(MESSAGES, [])
    assert len(server.requests) == 2


@pytest.mark.parametrize("body", [{"id": "x"}, {**CHAT_OK, "choices": []}])
async def test_malformed_chat_response(settings, body):
    async with session(settings, Server((200, body))) as s:
        with pytest.raises(ResponseFormatError):
            await SarvamChatClient(s).complete(MESSAGES, [])


async def test_prism_contract(settings):
    answer = {
        "model": "sarvam-prism",
        "answers": {
            "aligned": {"type": "noul", "noul": 0.97},
            "route": {
                "type": "choice",
                "choice": "a",
                "confidence": 0.6,
                "probabilities": {"a": 0.8, "b": 0.2},
            },
        },
        "usage": {"input_tokens": 153, "output_tokens": 0},
    }
    server = Server((200, answer))
    async with session(settings, server) as s:
        reply = await SarvamPrismClient(s).decide(
            {"k": "v"},
            {
                "aligned": YesNoQuestion(instructions="ok?", criteria={"true": "y", "false": "n"}),
                "route": ChoiceQuestion(criteria={"a": "first", "b": None}),
            },
        )
    body = json.loads(server.requests[0].content)
    assert server.requests[0].url.path == "/v2/systemone"
    assert set(body) == {"model", "state", "questions"}
    assert body["questions"]["aligned"] == {
        "type": "noul",
        "instructions": "ok?",
        "criteria": {"true": "y", "false": "n"},
    }
    assert reply.answers["aligned"].noul == 0.97
    assert s.ledger.records[0].input_tokens == 153


@pytest.mark.parametrize(
    "answers", [{}, {"q": {"type": "noul", "noul": 1.7}}, {"q": {"type": "noul"}}]
)
async def test_prism_rejects_missing_or_impossible_answers(settings, answers):
    body = {"model": "m", "answers": answers, "usage": {"input_tokens": 1, "output_tokens": 0}}
    async with session(settings, Server((200, body))) as s:
        with pytest.raises(ResponseFormatError):
            await SarvamPrismClient(s).decide("x", {"q": YesNoQuestion(instructions="?")})


async def test_document_parse_lifecycle(settings):
    status = {"job_id": "j1", "created_at": "", "updated_at": ""}
    server = Server(
        (503, {"code": "BILLING", "message": "later"}),
        (201, {"job_id": "j1", "status": "pending", "run_id": "r1"}),
        (200, {**status, "status": "running", "usage": {"pages_processed": 0, "pages_total": 1}}),
        (200, {**status, "status": "completed", "usage": {"pages_processed": 1}}),
        (
            200,
            {
                "type": "digitise",
                "job_id": "j1",
                "status": "completed",
                "usage": {"pages_total": 1},
                "documents": [
                    {
                        "filename": "a.pdf",
                        "status": "completed",
                        "pages": [
                            {
                                "page_num": 1,
                                "blocks": [
                                    {"text": "second", "reading_order": 2},
                                    {"text": "first", "reading_order": 1},
                                ],
                            }
                        ],
                    }
                ],
            },
        ),
    )
    async with session(settings, server) as s:
        client = SarvamDocumentClient(s, poll_interval_s=0)
        result = await client.parse("a.pdf", b"%PDF", "application/pdf")
    assert result.documents[0].text == "first\n\nsecond"
    first, second = server.requests[:2]
    assert first.url.path == "/doc-ai/v1/job/parse"
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert b'name="output_format"' in first.content


async def test_document_job_deadline(settings):
    running = {"job_id": "j1", "status": "running", "usage": {}}
    async with session(settings, Server((200, running))) as s:
        with pytest.raises(RequestTimeoutError):
            await SarvamDocumentClient(s, poll_interval_s=0.01).wait("j1", timeout_s=0.03)


async def test_job_id_cannot_redirect_later_requests(settings):
    started = {"job_id": "../../v2/chat", "status": "pending", "run_id": "r"}
    async with session(settings, Server((201, started))) as s:
        with pytest.raises(ResponseFormatError):
            await SarvamDocumentClient(s).parse("a.pdf", b"x", "application/pdf")


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"live_api": True},
        {"live_api": True, "sarvam_api_key": "k"},
        {"sarvam_api_key": "k", "live_budget_inr": 5},
        {"live_api": True, "live_budget_inr": 5},
    ],
)
async def test_live_access_needs_flag_key_and_budget(overrides):
    async with SarvamSession(Settings(**overrides)) as s:
        with pytest.raises(LiveAccessDisabledError):
            await SarvamChatClient(s).complete(MESSAGES, [])


async def test_only_a_mock_transport_counts_as_mock(settings):
    with pytest.raises(TypeError):
        SarvamSession(settings, mock_transport=httpx.AsyncHTTPTransport())


async def test_budget_blocks_before_sending():
    live = Settings(live_api=True, sarvam_api_key="k", live_budget_inr=0.01)
    server = Server((200, CHAT_OK))
    s = SarvamSession(live)
    # Live accounting with a transport that cannot reach the network.
    s._http = httpx.AsyncClient(base_url="https://x.test", transport=httpx.MockTransport(server))
    async with s:
        with pytest.raises(BudgetExceededError):
            await SarvamChatClient(s, max_tokens=4096).complete(MESSAGES, [])
    assert server.requests == []


async def test_live_cost_settles_to_reported_usage():
    live = Settings(live_api=True, sarvam_api_key="k", live_budget_inr=5)
    s = SarvamSession(live)
    s._http = httpx.AsyncClient(
        base_url="https://x.test", transport=httpx.MockTransport(Server((200, CHAT_OK)))
    )
    async with s:
        await SarvamChatClient(s).complete(MESSAGES, [])
    expected = (60 * 10 + 40 * 0.25 + 20 * 25) / 1_000_000
    assert s.committed_inr == pytest.approx(expected)
    assert s.ledger.records[0].cost_inr == pytest.approx(expected)
    assert token_cost("sarvam-105b", 100, 20, 40) == pytest.approx(expected)


async def test_key_is_not_shown_in_settings_repr():
    assert "sk-hidden" not in repr(Settings(sarvam_api_key="sk-hidden"))


async def test_trace_records_every_attempt_without_the_key():
    secret = "sk-very-secret"  # noqa: S105 - a made-up value
    entries = []
    server = Server(httpx.ConnectTimeout, (400, error("bad", f"rejected {secret}")))
    async with SarvamSession(
        Settings(sarvam_api_key=secret, backoff_base_s=0),
        mock_transport=httpx.MockTransport(server),
        trace=entries.append,
    ) as s:
        with pytest.raises(InvalidRequestError):
            await SarvamChatClient(s).complete(MESSAGES, [])
    assert [(e["attempt"], e["status"]) for e in entries] == [(1, None), (2, 400)]
    assert entries[1]["request"]["model"] == "sarvam-105b"
    assert secret not in json.dumps(entries)
    assert "[REDACTED]" in entries[1]["response"]["error"]["message"]
