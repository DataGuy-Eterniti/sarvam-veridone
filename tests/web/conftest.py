"""A pretend Sarvam: every reply is made here, and nothing leaves the process."""

from __future__ import annotations

import base64
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from veridone.config import Settings
from veridone.web.app import create_app
from veridone.web.samples import load_samples
from veridone.web.settings import WebSettings

SCHOOL = load_samples()["school_en"]
PDF = (
    b"%PDF-1.4\n1 0 obj <</Type /Pages /Kids [2 0 R] /Count 1>> endobj\n"
    b"2 0 obj <</Type /Page>> endobj\n%%EOF\n"
)
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 30 + b"IEND\xaeB`\x82"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 30 + b"\xff\xd9"


class Clock:
    def __init__(self) -> None:
        self.ahead = 0.0

    def __call__(self) -> float:
        return time.time() + self.ahead


class Sarvam:
    """Counts requests and answers them like the services do."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.status = 200
        self.doubt_status = 200
        self.heard = "handle this, but don't reply"
        self.read = SCHOOL.text
        # The reply to a language question: JSON, or a response or an error to use as it is.
        self.named = {"language_code": "en-IN", "script_code": "Latn"}
        self.asked_to_name = ""
        self.same = 0.97  # Prism: does a translation mean the same?

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "no"}})
        if path == "/v2/chat/completions":
            asked = json.loads(request.content)
            # Without these the live model spends its whole allowance on thinking.
            assert asked["reasoning_effort"] == "none" and asked["response_format"]
            content = json.dumps({"items": SCHOOL.items}, ensure_ascii=False)
            return httpx.Response(200, json=_chat(content))
        if path == "/v2/systemone":
            if self.doubt_status != 200:
                return httpx.Response(self.doubt_status, json={})
            body = json.loads(request.content)

            def score(key: str) -> float:
                return self.same if key.startswith("same_") else SCHOOL.scores.get(key, 0.02)

            answers = {key: {"type": "noul", "noul": score(key)} for key in body["questions"]}
            usage = {"input_tokens": 10, "output_tokens": 0}
            return httpx.Response(200, json={"model": "m", "answers": answers, "usage": usage})
        if path == "/text-lid":
            self.asked_to_name = json.loads(request.content)["input"]
            if isinstance(self.named, Exception):
                raise self.named
            if isinstance(self.named, httpx.Response):
                return self.named
            return httpx.Response(200, json=self.named)
        if path == "/speech-to-text":
            return httpx.Response(200, json={"request_id": "r", "transcript": self.heard})
        if path == "/text-to-speech":
            sound = base64.b64encode(b"ID3 sound").decode()
            return httpx.Response(200, json={"request_id": "r", "audios": [sound]})
        if path == "/translate":
            sent = json.loads(request.content)
            text = "Pay ₹350 by January 5, 2027." if "350" in sent["input"] else "Be on time."
            return httpx.Response(200, json={"translated_text": text})
        if path == "/doc-ai/v1/job/parse":
            return httpx.Response(200, json={"job_id": "j", "status": "pending", "run_id": "r"})
        usage = {"pages_total": 1, "pages_processed": 1, "pages_succeeded": 1}
        done = {"job_id": "j", "status": "completed", "usage": usage}
        if path.endswith("/results"):
            page = {"page_num": 1, "blocks": [{"text": self.read, "reading_order": 1}]}
            done["documents"] = [{"filename": "f", "status": "completed", "pages": [page]}]
        return httpx.Response(200, json=done)


def _chat(content: str) -> dict:
    message = {"role": "assistant", "content": content}
    return {
        "id": "c",
        "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
    }


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sarvam():
    return Sarvam()


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setitem(WebSettings.model_config, "env_file", None)
    return WebSettings(
        data_dir=tmp_path / "web", allowed_hosts="testserver", daily_cap_inr=50, run_hold_inr=1
    )


@pytest.fixture
def make(site, sarvam, clock):
    """Start the app. `live=False`: no key and no transport, as on a new computer."""
    opened = []

    def start(*, live=True, budget=100.0, **changes):
        app = create_app(
            site.model_copy(update=changes),
            Settings(live_budget_inr=budget, backoff_base_s=0, max_retries=0),
            mock_transport=httpx.MockTransport(sarvam) if live else None,
            clock=clock,
        )
        client = TestClient(app, base_url="https://testserver")
        client.__enter__()
        opened.append(client)
        return client

    yield start
    for client in opened:
        client.__exit__(None, None, None)


def visitor(client):
    """Another person's browser on the same running app."""
    other = TestClient(client.app, base_url="https://testserver")
    other.portal = client.portal
    return other


def submit(client, text=SCHOOL.text, **data):
    return client.post("/api/runs", data={"text": text, "language": "en-IN", **data})


def wait(client, run_id):
    for _ in range(300):
        run = client.get(f"/api/runs/{run_id}").json()
        if run["state"] in ("ready", "failed"):
            return run
        time.sleep(0.02)
    raise AssertionError(f"still {run['state']}")


def code(response):
    return response.json()["error"]["code"]
