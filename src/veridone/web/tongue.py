"""Which language to answer in, when the visitor has not chosen one.

This picks only the wording of the results. The house rules never see it, and it can only name a
language the visitor could have chosen, so a notice gains nothing by looking like another language.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

from veridone.clients.language_id import Identified, SarvamLanguageClient, identify_cost
from veridone.notice.reading import split

EXCERPT = 150  # Characters sent. Enough for a sentence or two, and at most INR 0.06.
MOST_INR = identify_cost("x" * EXCERPT)
_SCRIPTS = {"en-IN": "Latn", "hi-IN": "Deva", "ta-IN": "Taml", "te-IN": "Telu"}
_LETTERS = {
    "Latn": re.compile(r"[a-z]", re.IGNORECASE),
    "Deva": re.compile(r"[\u0900-\u0963\u0970-\u097f]"),
    "Taml": re.compile(r"[\u0b80-\u0be5]"),
    "Telu": re.compile(r"[\u0c00-\u0c65]"),
}


async def identify(client: SarvamLanguageClient, notice: str, offered: Sequence[str]) -> str | None:
    """The notice's language, or None when that is unsure. Raises what the client raises."""
    title, lines = split(notice)
    text = "\n".join(lines) or title or ""  # A Hindi notice often has an English name on top.
    if not text.strip():
        return None
    return believed(await client.identify(text[:EXCERPT]), text, offered)


def believed(found: Identified, text: str, offered: Sequence[str]) -> str | None:
    """The reply has no confidence score. It counts only if the page can work in that language and
    most letters of the whole notice are in the script that language is normally written in.
    Hindi in English letters is left alone: its readers may not read Devanagari."""
    language = found.language_code
    if language is None or language not in offered or found.script_code != _SCRIPTS.get(language):
        return None
    counts = Counter({name: len(letter.findall(text)) for name, letter in _LETTERS.items()})
    script, most = counts.most_common(1)[0]
    if script != found.script_code or most * 3 < counts.total() * 2:
        return None  # A notice in two languages, or a reply that does not fit it.
    return language
