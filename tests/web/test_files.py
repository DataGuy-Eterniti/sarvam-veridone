from __future__ import annotations

import zlib
from pathlib import Path

import pytest

from tests.web.conftest import JPEG, PDF, PNG
from veridone.web.errors import WebError
from veridone.web.files import MAX_FILE_BYTES, check_audio, check_document

NOTICES = Path(__file__).parents[2] / "fixtures" / "notices"


def packed(objects: bytes, name: bytes = b"/ObjStm") -> bytes:
    return (
        b"%PDF-1.5\n9 0 obj <</Type " + name + b" /Filter /FlateDecode>> stream\n"
        + zlib.compress(objects) + b"\nendstream endobj\n%%EOF\n"
    )  # fmt: skip


def pages(count: int) -> bytes:
    kids = b"<</Type /Pages /Kids [1 0 R] /Count %d>>" % count
    return kids + b" <</Type /Page /Parent 1 0 R>>" * count


@pytest.mark.parametrize(
    ("content", "kind"),
    [(PDF, "application/pdf"), (PNG, "image/png"), (JPEG, "image/jpeg")],
)
def test_the_type_comes_from_the_content(content, kind):
    assert check_document(content) == (kind, 1)


@pytest.mark.parametrize("path", sorted(NOTICES.glob("*.pdf")), ids=lambda p: p.stem)
def test_the_sample_notices_are_accepted(path):
    assert check_document(path.read_bytes()) == ("application/pdf", 1)


def test_pages_in_compressed_pdfs_are_counted():
    assert check_document(packed(pages(2))) == ("application/pdf", 2)
    bookmarks = b" <</Title (a) /Count 40>>"
    assert check_document(packed(pages(3) + b" " * 900 + bookmarks))[1] == 3


@pytest.mark.parametrize(
    ("content", "says"),
    [
        (b"", "empty"),
        (b"MZ program", "PDF or a photo"),
        (b"<html>%PDF-1.4", "PDF or a photo"),
        (PNG[:20], "damaged"),
        (PNG[:-12], "damaged"),
        (JPEG[:-2], "damaged"),
        (PDF[:-6], "damaged"),
        (packed(pages(4)), "3 pages"),
        (packed(pages(4), b"/Obj#53tm"), "3 pages"),
        (b"%PDF-1.4\n" + pages(4) + b"\n%%EOF", "3 pages"),
        (b"%PDF-1.4\nno pages here\n%%EOF", "3 pages"),
        (b"%PDF-1.4\n/Encrypt 5 0 R " + pages(1) + b"\n%%EOF", "locked"),
        (PDF + b" " * MAX_FILE_BYTES, "5 MB"),
    ],
)
def test_bad_files_are_refused_in_plain_words(content, says):
    with pytest.raises(WebError, match=says) as told:
        check_document(content)
    assert told.value.code == "bad_file"


def test_a_compression_bomb_is_refused():
    with pytest.raises(WebError):
        check_document(packed(b"\0" * 50_000_000))


def test_recordings_are_judged_by_content():
    assert check_audio(b"\x1aE\xdf\xa3...") == "audio/webm"
    with pytest.raises(WebError):
        check_audio(b"%PDF-1.4")
