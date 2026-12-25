"""Reads what visitors send, within fixed sizes, and tells who sent it."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

from fastapi import Request
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.types import Message

from veridone.security.house_rules import UNDOABLE, Kind
from veridone.web.errors import WebError
from veridone.web.files import MAX_FILE_BYTES, too_big

MAX_ANSWER = 200


@asynccontextmanager
async def form(
    request: Request, *, too_large: Callable[[], WebError] = too_big
) -> AsyncIterator[FormData]:
    """Read a form without ever taking in more than one allowed file and a little text.

    `too_large` says what was too large, because a photo and a recording need other words.
    """
    limit = MAX_FILE_BYTES + 128 * 1024
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise too_large()
    taken = 0

    async def receive() -> Message:
        nonlocal taken
        message = await request.receive()
        taken += len(message.get("body", b""))
        if taken > limit:
            raise too_large()
        return message

    try:
        found = await Request(request.scope, receive).form(
            max_files=1, max_fields=8, max_part_size=64 * 1024
        )
    except (HTTPException, UnicodeError):
        raise WebError("bad_request", "That could not be read. Please try again.", 400) from None
    try:
        yield found
    finally:
        await found.close()  # Deletes the temporary copy of the upload.


async def upload(form: FormData, name: str) -> bytes | None:
    value = form.get(name)
    if not isinstance(value, UploadFile):
        return None
    content = await value.read()
    # Browsers send an empty file without a name when none was chosen.
    return content if content or value.filename else None


def text(form: FormData, name: str) -> str:
    value = form.get(name)
    return clean(value) if isinstance(value, str) else ""


def clean(sent: str) -> str:
    """Drop control characters and halves of characters, which cannot be saved as text."""
    whole = sent.encode("utf-8", "ignore").decode()
    return "".join(c for c in whole.replace("\r\n", "\n") if c >= " " or c in "\n\t")


def language(form: FormData, offered: list[str]) -> str:
    wanted = text(form, "language") or offered[0]
    if wanted not in offered:
        raise WebError("bad_request", "I cannot work in that language yet.")
    return wanted


def rules(form: FormData) -> frozenset[Kind]:
    """The kinds the visitor allows ahead. Left out: everything that can be undone."""
    sent = text(form, "rules")
    if not sent:
        return UNDOABLE
    try:
        found = json.loads(sent)
        kinds = frozenset(Kind(kind) for kind in found)
        if not isinstance(found, list):
            raise TypeError
    except (ValueError, TypeError, RecursionError):
        raise WebError("bad_request", "Those house rules could not be read.") from None
    if kinds - UNDOABLE:
        raise WebError("bad_request", "Only things that can be undone may be allowed ahead.")
    return kinds


async def answer(request: Request) -> str:
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > 4096:
            raise WebError("too_long", "Please give a shorter answer.", 413)
    try:
        said = json.loads(body)["answer"]
        if not isinstance(said, str) or not (said := clean(said).strip()):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise WebError("bad_request", "Please choose or write an answer.") from None
    if len(said) > MAX_ANSWER:
        raise WebError("too_long", "Please give a shorter answer.")
    return " ".join(said.split())


def host(request: Request) -> str:
    sent = request.headers.get("host", "").lower()
    name, _, port = sent.rpartition(":")
    return name if name and port.isdigit() else sent


def cross_site(request: Request) -> bool:
    """Did another website cause this request? Browsers say so in headers a page cannot forge.

    A request with neither header does not come from a current browser, so it carries nobody's
    cookie.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return True
    origin = request.headers.get("origin")
    if origin is None:
        return False
    try:
        return urlsplit(origin).netloc.lower() != request.headers.get("host", "").lower()
    except ValueError:
        return True


def address(request: Request, header: str) -> str:
    """The visitor's address. A header counts only if the settings name it."""
    found = request.client.host if request.client else ""
    if header:
        # A proxy adds to the end of a list, so only the last entry is its own word.
        found = request.headers.get(header, found).rpartition(",")[2].strip()
    with suppress(ValueError):
        known = ipaddress.ip_address(found)
        if known.version == 6:  # One home has a whole /64.
            return str(ipaddress.ip_network((known, 64), strict=False))
    return found
