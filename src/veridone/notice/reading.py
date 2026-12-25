"""Plain-code reading of the notice, the user's request and the user's answers. No model."""

from __future__ import annotations

import re
from datetime import date

from veridone.notice.calendar_file import one_line
from veridone.security.house_rules import UNDOABLE, Kind, addressed, dates, plain, times, weekdays

_LONG_LINE = 240
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])|(?<=[।॥])\s*")

# --- The notice ----------------------------------------------------------------------------

_ASKS = re.compile(
    r"\b(?:please|kindly|must|should|need(?:s|ed)?|requir\w+|request\w*|submit|return|pay|payable"
    r"|reply|send|share|bring|carry|wear|fill|sign|confirm|inform|attend|contact|collect|register"
    r"|visit|click|scan|install|download|call|rsvp|deadline|last date|ensure|deposit|transfer"
    r"|jama|bhar(?:na|ke|kar)?|dena|dein|karo|karna|karein|bhej(?:na|o|ein)?|lana)\b"
    r"|कृपया|करें|करे\b|कीजिए|करना|दें|दीजिए|भेज|लाएँ|लाएं|लाना|जमा|बताएँ|बताएं|लौटा|भरें|भरकर"
    r"|आएँ|आएं|अनिवार्य|ज़रूरी|जरूरी|अंतिम तिथि",
    re.IGNORECASE,
)

_MATTERS = re.compile(
    r"\bdue\b|\blast (?:date|day)\b|\b(?:today|tomorrow|closed|cancel|postpone)|अंतिम|आखिरी",
    re.IGNORECASE,
)


def split(text: str) -> tuple[str, list[str]]:
    """The title, if the notice opens with one, and its lines."""
    lines: list[str] = []
    for raw in text.splitlines():
        # Document AI returns Markdown; its marks are not the notice's words.
        line = one_line(re.sub(r"^\s*(?:[#>*•-]+\s+)+", "", raw).replace("**", ""))
        if not re.search(r"\w", line):
            continue
        parts = _SENTENCE.split(line) if len(line) > _LONG_LINE else [line]
        lines += [p.strip() for p in parts if p.strip()]
    if len(lines) > 1 and _is_name(lines[0]):
        return lines[0], lines[1:]
    return "", lines


def _is_name(line: str) -> bool:
    """A short first line that asks for nothing. When unsure it stays with the lines, because
    the title is never handled and never reported as not handled."""
    if len(line) > 80 or len(line.split()) > 8 or re.search(r"\d|[.!?।:,;]$", line):
        return False
    if _ASKS.search(line) or _MATTERS.search(line) or weekdays(line) or dates(line):
        return False
    return not addressed(line, line)


def handled(touched: list[int], lines: list[str]) -> list[int]:
    """The lines an item answers for: its own, and what a line break cut off the same sentence.

    An item that quotes several lines must not hide the others from the list of unhandled ones.
    """
    kept = touched[:1]
    for n in touched[1:]:
        before, line = lines[n - 1], lines[n]
        if re.search(r"[.!?।:;]$", before) or re.match(r"\d+[.)]\s", line):
            break
        # A cased script shows a new sentence by its capital; elsewhere only a long line wraps.
        if line[0].isupper() or not (line[0].islower() or line[0].isdigit() or len(before) >= 30):
            break
        kept.append(n)
    return kept


# --- The user's request --------------------------------------------------------------------

_NOT = re.compile(
    r"\b(?:don'?t|do not|dont|never|no|not|without|except|skip|leave out|mat|nahi|nahin)\b"
    r"|मत|नहीं|(?<!\S)न(?!\S)|बिना|सिवाय|छोड़",
    re.IGNORECASE,
)
_HARMLESS = re.compile(
    r"\b(?:don'?t|do not|dont|never)\s+(?:forget|miss|worry)\b|\bno (?:problem|rush|hurry)\b",
    re.IGNORECASE,
)
_ONLY = re.compile(r"\b(?:only|sirf)\b|सिर्फ|सिर्फ़|केवल", re.IGNORECASE)
_KINDS = {
    Kind.DRAFT: re.compile(
        r"repl(?:y|ies)|respon|answer|draft|write|message|जवाब|उत्तर|jawab", re.IGNORECASE
    ),
    Kind.SEND: re.compile(r"send|repl(?:y|ies)|respon|message|भेज|जवाब|उत्तर|jawab", re.IGNORECASE),
    Kind.REMINDER: re.compile(r"remind|रिमाइंडर|याद", re.IGNORECASE),
    Kind.CALENDAR: re.compile(r"calend[ae]r|event|appointment|कैलेंडर", re.IGNORECASE),
}


def ruled_out(request: str) -> tuple[frozenset[Kind], bool]:
    """What the user ruled out, and whether a "not" was left unread (then ask about everything).

    This can only narrow what may be done.
    """
    text = _HARMLESS.sub(" ", request.replace("\u2019", "'"))
    out: set[Kind] = set()
    unread = False
    for sentence in re.split(r"[.;!?।\n]|\bbut\b|लेकिन|मगर", text):
        wanted: set[Kind] = set()
        for clause in re.split(r",|\band\b|(?<!\S)और(?!\S)", sentence):
            named = {kind for kind, words in _KINDS.items() if words.search(clause)}
            if _NOT.search(clause):
                out |= named
                unread |= not named and not re.search(r"\bpay|भुगतान", clause, re.IGNORECASE)
            else:
                wanted |= named
        if _ONLY.search(sentence):
            out |= (UNDOABLE | {Kind.SEND}) - wanted if wanted else set()
            unread |= not wanted
    return frozenset(out), unread


# --- The user's answers --------------------------------------------------------------------

_YES = {"yes", "y", "ok", "okay", "yes please", "do it", "yes do it", "haan", "han", "ha"}
_YES |= {"हाँ", "हां", "जी", "जी हाँ", "ठीक है", "करें", "हाँ करें", "हां करें"}
_NO = {"no", "n", "no thanks", "don't", "don't do it", "nahi", "nahin", "नहीं", "जी नहीं", "मत करें"}


def yes_or_no(answer: str) -> bool | None:
    words = " ".join(re.sub(r"[,.!।]", " ", plain(answer)).split())
    return True if words in _YES else False if words in _NO else None


def answered_date(answer: str, quote: str) -> date | None:
    """The date the user gave. A year alone completes the one date in the notice line."""
    found = {d for d in dates(plain(answer)) if d[0]}
    if not found and (year := re.search(r"(?<!\d)(20\d\d)(?!\d)", plain(answer))):
        stated = {(m, d) for _, m, d in dates(plain(quote))}
        given = {(m, d) for _, m, d in dates(plain(answer))} or stated
        found = {(int(year[1]), m, d) for m, d in given}
    if len(found) != 1:
        return None
    year_, month, day = found.pop()
    try:
        return date(year_ or 0, month, day)
    except ValueError:
        return None


def answered_time(answer: str) -> str | None:
    """The time the user gave, unless it could be morning or evening."""
    found = times(plain(answer), certain=True)
    if len(found) != 1:
        return None
    hour, minute = found.pop()
    return f"{hour:02}:{minute:02}" if hour < 24 and minute < 60 else None
