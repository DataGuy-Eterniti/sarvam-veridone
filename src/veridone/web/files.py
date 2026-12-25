"""Decides what an upload is from its bytes. Names and declared types are never used."""

from __future__ import annotations

import re
import zlib

from veridone.ingestion import page_bound
from veridone.web.errors import WebError

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_PAGES = 3

_ESCAPED = re.compile(rb"#([0-9a-fA-F]{2})")
_STREAM = re.compile(rb"stream\r?\n")
_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_COUNT = re.compile(rb"/Count\s+\d{1,6}")
_MAX_INFLATED = 8 * 1024 * 1024


def check_document(content: bytes) -> tuple[str, int]:
    """The content type and the number of pages. Raises WebError with words for a visitor."""
    if not content:
        raise WebError("bad_file", "This file is empty. Please choose another one.")
    if len(content) > MAX_FILE_BYTES:
        raise too_big()
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        if content[12:16] != b"IHDR" or b"IEND" not in content[-64:]:
            raise _damaged("picture")
        return "image/png", 1
    if content.startswith(b"\xff\xd8\xff"):
        if b"\xff\xd9" not in content:
            raise _damaged("picture")
        return "image/jpeg", 1
    if content.startswith(b"%PDF-"):
        if b"%%EOF" not in content[-2048:]:
            raise _damaged("PDF")
        return "application/pdf", _pdf_pages(content)
    raise WebError(
        "bad_file",
        "I can read a PDF or a photo (JPG or PNG). This file is something else, whatever its "
        "name says. You can also paste the text.",
        415,
    )


def too_big() -> WebError:
    return WebError(
        "bad_file", "This file is over 5 MB. Try a smaller photo, or paste the text.", 413
    )


def recording_too_big() -> WebError:
    return WebError("too_long", "Please keep the recording under 25 seconds.", 413)


def _damaged(what: str) -> WebError:
    return WebError(
        "bad_file", f"This {what} looks damaged or incomplete. Please save or take it again."
    )


def _pdf_pages(content: bytes) -> int:
    """Newer PDFs keep their page list compressed, so that part is unpacked first."""
    plain, room = [_names(content)], _MAX_INFLATED
    if b"/Encrypt" in plain[0]:
        raise WebError(
            "bad_file", "This PDF is locked. Please send a photo of it, or paste the text."
        )
    for match in _STREAM.finditer(content):
        header = _names(content[max(0, match.start() - 1000) : match.start()])
        if b"/ObjStm" not in header.rpartition(b"obj")[2]:
            continue
        unpacker = zlib.decompressobj()
        try:
            end = content.find(b"endstream", match.end())
            part = unpacker.decompress(content[match.end() : end], room)
        except zlib.error:
            raise _damaged("PDF") from None
        room -= len(part)
        if room <= 0:
            raise _damaged("PDF")
        plain.append(_names(part))
    # The marker is dropped because its contents are now in view.
    text = b"\n".join(plain).replace(b"/ObjStm", b"")
    # Bookmarks have a /Count as well, so only page lists (with /Kids) are looked at.
    marks = _PAGE.findall(text)
    for kids in re.finditer(rb"/Kids", text):
        marks += _COUNT.findall(text[max(0, kids.start() - 200) : kids.end() + 400])
    pages = page_bound(b"\n".join(marks), "application/pdf")
    if pages > MAX_PAGES:
        raise WebError(
            "bad_file",
            f"I can read up to {MAX_PAGES} pages, and this PDF seems to have more. "
            "Please send only the pages that matter.",
        )
    return pages


def _names(content: bytes) -> bytes:
    """PDF names may hide letters as #xx. Write them out."""
    return _ESCAPED.sub(lambda m: bytes([int(m[1], 16)]), content)


def check_audio(content: bytes) -> str:
    if len(content) > MAX_FILE_BYTES:
        raise recording_too_big()
    if content[:4] == b"RIFF" and content[8:12] == b"WAVE":
        return "audio/wav"
    if content.startswith(b"\x1aE\xdf\xa3"):
        return "audio/webm"
    if content.startswith(b"OggS"):
        return "audio/ogg"
    if content[4:8] == b"ftyp":
        return "audio/mp4"
    raise WebError("bad_file", "I could not hear anything in that recording. Please try again.")
