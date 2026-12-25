"""Scripted models behind the real clients. No request leaves the process, and nothing here
says how the real models behave."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx

from veridone.clients.chat import SarvamChatClient
from veridone.clients.prism import SarvamPrismClient
from veridone.clients.session import SarvamSession
from veridone.notice.calendar_file import ZONE
from veridone.notice.engine import NoticeEngine

NOTICES = Path(__file__).resolve().parents[2] / "fixtures" / "notices"
NOW = datetime(2026, 12, 25, 15, 42, 7, tzinfo=ZONE)


def notice(name):
    return (NOTICES / f"{name}.txt").read_text(encoding="utf-8")


def item(kind, title, quote, **more):
    return {"kind": kind, "title": title, "quote": quote, "details": {}, "missing": [], **more}


class Sarvam:
    """Both endpoints. `replies` are chat contents in order, and the last one repeats.
    `orders` marks the notice lines that Prism scores high; `changed` marks the
    lines it takes for cancelled or changed; `prism=None` makes it fail."""

    def __init__(self, *replies, orders=("upix",), changed=(), prism=0.02):
        self.replies = [r if isinstance(r, str) else json.dumps({"items": r}) for r in replies]
        self.high, self.prism = {"line": orders, "changed": changed}, prism
        self.chats, self.decisions = [], []

    def __call__(self, request):
        body = json.loads(request.content)
        if request.url.path == "/v2/systemone":
            self.decisions.append(body)
            if self.prism is None:
                return httpx.Response(400, json={"error": {"message": "x", "code": "bad"}})
            lines = body["state"]["notice_lines"]
            answers = {}
            for key in body["questions"]:
                name, number = key.split("_")
                high = any(part in lines[f"line_{number}"] for part in self.high[name])
                answers[key] = {"type": "noul", "noul": 0.97 if high else self.prism}
            usage = {"input_tokens": 1, "output_tokens": 1}
            return httpx.Response(200, json={"model": "m", "answers": answers, "usage": usage})
        self.chats.append(body)
        content = self.replies[min(len(self.chats), len(self.replies)) - 1]
        message = {"role": "assistant", "content": content}
        choice = {"index": 0, "finish_reason": "stop", "message": message}
        return httpx.Response(200, json={"id": "c", "model": "m", "choices": [choice]})


def engine(settings, audit, tmp_path, sarvam, **options):
    session = SarvamSession(settings, mock_transport=httpx.MockTransport(sarvam))
    return NoticeEngine(
        chat=SarvamChatClient(session),
        prism=SarvamPrismClient(session),
        audit=audit,
        folder=tmp_path / "runs",
        **{"clock": lambda: NOW, **options},
    )
