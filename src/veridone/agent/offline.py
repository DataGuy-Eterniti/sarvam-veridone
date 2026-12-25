"""A rule-based planner, so the workspace runs without any model.

It stands where Sarvam 105B stands: it only proposes tool calls. Everything it proposes goes
through the same policy, approval, execution and verification as a model's proposals. It handles
plain English requests for the sandbox tools and says so when it cannot plan something. It is not
a language model, and nothing it produces is a Sarvam result.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

from veridone.clients.chat import ChatResponse
from veridone.clients.usage import Mode
from veridone.security.intent import (
    _DATE,
    AuthorizedIntent,
    IntentAction,
    Item,
    binding_problems,
    derive_intent,
)
from veridone.tools.registry import Permission

P = Permission
Call = tuple[str, dict[str, Any]]
TODAY = date(2027, 1, 2)  # The fictional workspace's date, as in the agent's system prompt.
_YEAR = {"start_date": "2027-01-01", "end_date": "2027-12-31"}

_WHEN = re.compile(r"\b(?:by|on|due|before|for|from|at|until|till|to|between|and)\s*$", re.I)
_CLOCK = re.compile(
    r"\b(?:(?:from|at|between)\s+)?(\d{1,2}:\d\d)(?:\s*(?:to|-|until|and)\s*(\d{1,2}:\d\d))?\b",
    re.I,
)
_LENGTH = re.compile(
    r"\bfor\s+(?:(half an)|(an|one|two|three|\d+))\s*(hours?|minutes)\b|\bfor half an hour\b", re.I
)
_QUOTED = re.compile(r"(?<!\w)['\"]((?:[^'\"\n]|'(?=\w))+)['\"](?!\w)")
_COUNT = {"an": 1, "one": 1, "two": 2, "three": 3}


class OfflinePlanner:
    """Implements `ChatModel` without a model. `contacts` maps address to full name."""

    mode: Mode = "mock"

    def __init__(self, contacts: Mapping[str, str]) -> None:
        self.contacts = contacts

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        parallel_tool_calls: bool | None = None,
    ) -> ChatResponse:
        request = str(messages[1]["content"])
        intent = derive_intent(request, self.contacts)
        made = [
            (c["function"]["name"], json.loads(c["function"]["arguments"]))
            for m in messages
            if m["role"] == "assistant"
            for c in m.get("tool_calls") or ()
        ]
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        wanted, open_points = self._plan(intent, results, looked_up=bool(results))
        new = [call for call in wanted if call not in made]
        if new:
            return _reply(calls=new, turn=len(messages))
        return _reply(text=_report(results, open_points), turn=len(messages))

    def _plan(
        self, intent: AuthorizedIntent, results: list[dict[str, Any]], *, looked_up: bool
    ) -> tuple[list[Call], list[str]]:
        calls: list[Call] = []
        problems: list[str] = []
        for action in intent.actions:
            words = intent.text_of(action)
            if action.permission in intent.forbidden:
                problems.append(f"“{words}” is both asked for and ruled out")
            elif action.changes_existing:
                calls.append(_lookup(action))
                if looked_up:
                    found = _find(action, results)
                    if found:
                        calls += found
                    else:
                        problems.append(f"no single item matches “{words}”")
            else:
                made, problem = self._create(action, words)
                calls += made
                if problem:
                    problems.append(problem)
        if not intent.actions:
            calls = [] if intent.unread else _questions(intent.instruction)
            if not calls and not intent.unread:
                problems.append("I could not tell what to do")
        problems += [f"I did not understand “{text}”" for text in intent.unread]
        unique: list[Call] = []
        for call in calls:
            if call not in unique:
                unique.append(call)
        return unique, problems

    def _create(self, action: IntentAction, words: str) -> tuple[list[Call], str | None]:
        if action.permission is P.TASK_WRITE:
            return _tasks(action, words)
        if action.permission is P.CALENDAR_WRITE:
            return _event(action, words)
        if action.permission is P.DOCUMENT_WRITE:
            return _document(words)
        if action.permission is P.EMAIL_SEND:
            return self._email(action, words)
        return [], f"I cannot plan “{words}”"

    def _email(self, action: IntentAction, words: str) -> tuple[list[Call], str | None]:
        if not action.recipients:
            return [], f"“{words}” does not say who should receive it"
        body = re.search(r"\b(?:that|saying|asking|to say|about)\b[\s:]+(.+)|:\s+(.+)", words, re.S)
        text = next((g for g in body.groups() if g), "") if body else ""
        text = _sentence(text.strip(" '\""))
        if not text:
            return [], f"“{words}” does not say what the message is"
        subject = " ".join(text.rstrip(".").split()[:7])
        return [
            ("send_email", {"to": to, "subject": subject, "body": text})
            for to in sorted(action.recipients)
        ], None


def _sentence(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text if text[-1] in ".!?" else text + "."


def _without_dates(text: str) -> str:
    """Drop dates and times, and the small words that led to them."""
    for pattern in (_CLOCK, _DATE, _LENGTH):
        while match := pattern.search(text):
            before = _WHEN.sub("", text[: match.start()].rstrip())
            text = before + " " + text[match.end() :]
    text = re.sub(r"\b(?:today|tomorrow)\b", " ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" ,.;:")
    return _WHEN.sub("", text).strip(" ,.;:")


def _title(text: str) -> str:
    text = _without_dates(text)
    return text[:1].upper() + text[1:]


def _day(action: IntentAction, words: str) -> date | None:
    if action.dates:
        d = action.dates[0]
        return date(d.year or TODAY.year, d.month, d.day)
    if re.search(r"\btoday\b", words, re.I):
        return TODAY
    return TODAY + timedelta(days=1) if re.search(r"\btomorrow\b", words, re.I) else None


def _tasks(action: IntentAction, words: str) -> tuple[list[Call], str | None]:
    day = _day(action, words)
    titles = list(action.quoted)
    if not titles:
        lead = re.search(
            r"(?:\b(?:tasks?|reminders?|to-?dos?)\b\s*(?:to|for|:|called|titled|named|about)?|"
            r"\bremind me (?:to|about))\s+(.+)",
            words,
            re.I | re.S,
        )
        text = lead.group(1) if lead else ""
        parts = [text]
        if re.search(r"\btasks\b", words, re.I):
            parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", text)
        titles = [t for p in parts if (t := _title(p))]
    if not titles:
        return [], f"“{words}” does not say what the task is"
    due = {"due": day.isoformat()} if day else {}
    return [("create_task", {"title": t, **due}) for t in titles], None


def _event(action: IntentAction, words: str) -> tuple[list[Call], str | None]:
    day, clock = _day(action, words), _CLOCK.search(words)
    if day is None or clock is None:
        lacking = [n for n, v in (("date", day), ("start time", clock)) if v is None]
        return [], f"“{words}” needs a {' and a '.join(lacking)}"
    start = datetime.fromisoformat(f"{day.isoformat()}T{clock.group(1).zfill(5)}")
    if clock.group(2):
        end = datetime.fromisoformat(f"{day.isoformat()}T{clock.group(2).zfill(5)}")
    else:
        end = start + _duration(words)
    if action.quoted:
        title = action.quoted[0]
    else:
        text = re.sub(
            r"^\w+\s+(?:in\s+)?(?:an?\s+|the\s+)?(?:(?:event|meeting|entry)\s+(?:called|titled|for)\s+)?",
            "",
            words,
            flags=re.I,
        )
        text = re.sub(r"\b(?:to|on|in|into) (?:my|the) calendar\b", " ", text, flags=re.I)
        title = _title(text) or "Event"
    return [
        (
            "create_event",
            {
                "title": title,
                "start": start.isoformat(timespec="minutes"),
                "end": end.isoformat(timespec="minutes"),
                "attendees": sorted(action.recipients),
            },
        )
    ], None


def _duration(words: str) -> timedelta:
    match = _LENGTH.search(words)
    if not match:
        return timedelta(hours=1)  # Shown to the user before anything is approved.
    if match.group(1) or "half an" in match.group().lower():
        return timedelta(minutes=30)
    number = _COUNT.get(match.group(2).lower()) or int(match.group(2))
    return timedelta(**{"minutes" if match.group(3).lower().startswith("min") else "hours": number})


def _document(words: str) -> tuple[list[Call], str | None]:
    named = _QUOTED.search(words) or re.search(
        r"\b(?:called|titled|named)\s+([^:,.]+)", words, re.I
    )
    title = named.group(1).strip() if named else ""
    rest = words[named.end() :] if named else words
    body = re.search(
        r"(?:\b(?:with|containing|saying|listing|that says|that lists)\b\s*:?|:)\s+(.+)",
        rest,
        re.I | re.S,
    )
    if not title or not body:
        lacking = "a title" if not title else "its content"
        return [], f"“{words}” does not give {lacking}"
    return [("create_document", {"title": title, "content": _sentence(body.group(1))})], None


# --- Existing items ----------------------------------------------------------------------


def _lookup(action: IntentAction) -> Call:
    if action.permission is P.TASK_WRITE:
        return "list_tasks", {"status": "open"}
    if action.permission is P.CALENDAR_DELETE:
        return "list_events", dict(_YEAR)
    return "search_documents", {"query": ""}


_EXISTING = {
    P.TASK_WRITE: ("tasks", "task", "complete_task", "task_id"),
    P.CALENDAR_DELETE: ("events", "event", "delete_event", "event_id"),
    P.DOCUMENT_DELETE: ("documents", "document", "delete_document", "document_id"),
}


def _find(action: IntentAction, results: list[dict[str, Any]]) -> list[Call]:
    """Items the request describes. Uses the policy's own matching, so it proposes what the
    policy can tie to the user's words and leaves the rest open."""
    collection, kind, tool, key = _EXISTING[action.permission]
    items = {}
    for result in results:
        for row in result.get("untrusted_content", {}).get(collection, []):
            day = row.get("due") or str(row.get("start") or "")[:10] or None
            items[row["id"]] = Item(kind, row["title"], day)
    return [
        (tool, {key: item_id})
        for item_id in items
        if not binding_problems(action, {key: item_id}, items)
    ]


# --- Questions and the final answer ------------------------------------------------------


def _questions(text: str) -> list[Call]:
    found: list[Call] = []
    if re.search(r"\b(?:tasks?|to-?dos?)\b", text, re.I):
        found.append(("list_tasks", {"status": "open"}))
    if re.search(r"\b(?:calendar|events?|meetings?|appointments?|schedule)\b", text, re.I):
        found.append(("list_events", dict(_YEAR)))
    if re.search(r"\b(?:e-?mails?|inbox|messages?)\b", text, re.I):
        found.append(("search_emails", {"query": ""}))
    if re.search(r"\b(?:documents?|notes?|files?)\b", text, re.I):
        found.append(("search_documents", {"query": ""}))
    return found


def _report(results: list[dict[str, Any]], problems: list[str]) -> str:
    lines = []
    done = failed = 0
    for result in results:
        meta = result["trusted_metadata"]
        rows = next(
            (v for v in result.get("untrusted_content", {}).values() if isinstance(v, list)), None
        )
        if meta["status"] in ("succeeded", "duplicate"):
            if rows is None:
                done += 1
            elif not problems and all(
                "effect_verified" not in r["trusted_metadata"] for r in results
            ):
                names = [str(r.get("title") or r.get("subject")) for r in rows]
                lines.append(f"Found {len(rows)}: " + "; ".join(names) + ".")
        else:
            failed += 1
    if done:
        lines.append(f"{done} change{'s' if done > 1 else ''} made and checked.")
    if failed:
        lines.append(f"{failed} not carried out.")
    lines += [p[0].upper() + p[1:] + "." for p in problems]
    lines.append("STATUS: " + ("INCOMPLETE" if failed or problems else "COMPLETE"))
    return "\n".join(lines)


def _reply(*, turn: int, calls: list[Call] | None = None, text: str | None = None) -> ChatResponse:
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if calls:
        message["tool_calls"] = [
            {
                "id": f"offline-{turn}-{i}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
            for i, (name, args) in enumerate(calls)
        ]
    finish = "tool_calls" if calls else "stop"
    return ChatResponse.model_validate(
        {
            "id": f"offline-{turn}",
            "model": "offline-planner",
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        }
    )
