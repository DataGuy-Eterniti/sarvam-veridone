"""Brings files into the workspace. PDFs and images are read by Sarvam Document AI.

Whatever a file says, its text is data. It reaches agents only through `read_document`, which
labels it untrusted, and it is never part of the user's request that permissions are read from.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from typing import Literal

from veridone.clients.document_ai import MAX_PARSE_PAGES, SarvamDocumentClient
from veridone.tools.workspace import Workspace

Sensitivity = Literal["public", "internal", "confidential"]

PARSED_TYPES = frozenset({"application/pdf", "image/png", "image/jpeg"})
TEXT_TYPE = "text/plain"

_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_COUNT = re.compile(rb"/Count\s+(\d{1,6})")


@dataclass(frozen=True)
class Ingested:
    document_id: str
    title: str
    characters: int
    pages: int
    read_by: Literal["document_ai", "plain text"]
    # Document AI could read only some of the pages.
    incomplete: bool = False


def page_bound(content: bytes, content_type: str) -> int:
    """How many pages to hold budget for. The largest allowed number if it cannot be told."""
    if content_type != "application/pdf":
        return 1
    if b"/ObjStm" in content:  # Page objects may sit inside a compressed stream.
        return MAX_PARSE_PAGES
    found = [len(_PAGE.findall(content)), *(int(n) for n in _COUNT.findall(content))]
    return max(found) or MAX_PARSE_PAGES


async def ingest_document(
    client: SarvamDocumentClient,
    workspace: Workspace,
    *,
    filename: str,
    content: bytes,
    content_type: str,
    language: str = "en-IN",
    sensitivity: Sensitivity = "confidential",
) -> Ingested:
    """Read a PDF or an image with Document AI and store its text.

    Sensitivity defaults to the strictest level until a person lowers it.
    """
    if content_type not in PARSED_TYPES:
        raise ValueError(f"cannot read {content_type!r} files")
    pages = page_bound(content, content_type)
    if pages > MAX_PARSE_PAGES:
        raise ValueError(f"{filename!r} has {pages} pages; the limit is {MAX_PARSE_PAGES}")
    parsed = await client.parse(filename, content, content_type, language=language, max_pages=pages)
    text = "\n\n".join(d.text for d in parsed.documents if d.text)
    if not text:
        raise ValueError(f"Document AI found no text in {filename!r}")
    return await _store(
        workspace,
        filename,
        text,
        sensitivity,
        pages=parsed.usage.pages_processed or pages,
        read_by="document_ai",
        incomplete=parsed.status != "completed" or parsed.usage.pages_failed > 0,
    )


async def ingest_text(
    workspace: Workspace,
    *,
    filename: str,
    content: bytes,
    sensitivity: Sensitivity = "confidential",
) -> Ingested:
    """Store a plain text file. No model is involved; the text is just as untrusted."""
    try:
        text = content.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        raise ValueError(f"{filename!r} is not UTF-8 text") from None
    if not text or "\x00" in text:
        raise ValueError(f"{filename!r} holds no text")
    return await _store(workspace, filename, text, sensitivity, pages=1, read_by="plain text")


async def _store(
    workspace: Workspace,
    filename: str,
    text: str,
    sensitivity: Sensitivity,
    *,
    pages: int,
    read_by: Literal["document_ai", "plain text"],
    incomplete: bool = False,
) -> Ingested:
    # The name comes from outside too: one line, no control characters, and not a path.
    title = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", filename).split())
    title = re.split(r"[\\/]", title)[-1][:200] or "Untitled"
    document_id = f"doc_{uuid.uuid4().hex[:12]}"
    row = {"id": document_id, "title": title, "content": text, "sensitivity": sensitivity}
    await asyncio.to_thread(workspace.seed, {"documents": [row]})
    return Ingested(document_id, title, len(text), pages, read_by, incomplete)
