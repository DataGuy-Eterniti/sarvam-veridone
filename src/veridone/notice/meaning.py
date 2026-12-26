"""What a notice line means in the visitor's language. Help for the reader, never a decision.

Nothing here is read by the rules: they saw the original line only. Code finds the dates, times,
amounts, IDs and all other numbers in the line and in its translation. If they differ, the
translation is thrown away. If they agree, code writes its own copy over each one. Then Prism is
asked whether the two say the same. A no, a doubt or no answer throws the translation away too.

Whether a line says before, after, from, not, lakh or crore is compared by code as well, in English,
Hindi and Tamil.

Sending markers in place of the facts was tried live and was worse: they came back as "[date]" or
lost the "by" of a deadline.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import date

from veridone.clients.prism import DecisionModel, YesNoAnswer, YesNoQuestion
from veridone.errors import SarvamError
from veridone.notice import wording
from veridone.notice.calendar_file import one_line
from veridone.notice.models import Meaning, NoticeRun
from veridone.security import house_rules as rules

# (line, source language, target language) -> translation
Translate = Callable[[str, str, str], Awaitable[str]]

# Tried live on 2026-12-26 with 24 pairs in English, Hindi and Tamil. The 12 right ones scored 0.96
# or more. Wrong ones scored up to 0.94, so a doubtful line is better shown in the original only.
SAME_LIMIT = 0.95

_SCRIPTS = {
    "DEVANAGARI": "hi-IN",
    "LATIN": "en-IN",
    "TAMIL": "ta-IN",
    "TELUGU": "te-IN",
    "BENGALI": "bn-IN",
    "GUJARATI": "gu-IN",
    "KANNADA": "kn-IN",
    "MALAYALAM": "ml-IN",
    "GURMUKHI": "pa-IN",
    "ORIYA": "od-IN",
}
_ID = re.compile(
    r"\S*@\S*[^\s.,;:!?)।]|(?:https?://|www\.)\S*[^\s.,;:!?)।]"
    r"|\b[\w-]+(?:\.[\w-]+)*\.(?:com|in|org|net|ly|me|app)\b(?:/\S*[^\s.,;:!?)।])?",
    re.IGNORECASE,
)
_HOUR_WORD = r"(?:\s*(?:बजे|மணிக்கு(?!ள்)|மணி|గంటలకు|గంట)|(?<=\.m)\.)?"
_AMOUNT = re.compile(r"(?:₹|\brs\b\.?|\binr\b)\s*\d[\d,]*(?:\.\d+)?(?:/-)?", re.IGNORECASE)
_NUMBER = re.compile(r"[^\s,;()।]*\d(?:[^\s;()।]*[^\s.,;:!?()।])?")
_SHORT_DAY = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)\b\.?(?=,?\s*[\ue000-\uf8ff])", re.I)
_MARKER = re.compile(r"\[(\d+)\]")
# "[1] to [2]" is a span of time. Its "to" or "till" sets no deadline.
_SPAN = re.compile(
    r"(?:\b(?:from|between)\s+)?\[\d+\]\s*(?:to|till|until|and|-|–|से|முதல்)\s*\[\d+\]\s*(?:तक|வரை)?",
    re.IGNORECASE,
)
# "Otherwise" and "without fail" hold a "not" in some languages only.
_ASIDE = re.compile(
    unicodedata.normalize(
        "NFC",
        r"\bwithout fail\b|नहीं\s+तो|இல்லையெ(?:னில்|ன்றால்)|இல்லாவிட்டால்|தவறாமல்",
    ),
    re.IGNORECASE,
)
# What must be said in both lines or in neither. "[1]" stands for a date, a time or a number.
_SENSES = {
    "en-IN": (
        r"\bby\s+(?:(?:the|end|of|or|on)\s+)*\[|\b(?:before|until|till|latest|later than|last date"
        r"|deadline|early|earlier|in advance|prior)\b",
        r"\bafter\b",
        r"\bfrom\s+(?:the\s+)?\[|\b(?:onwards?|starting|beginning|since)\b",
        r"\b(?:not|never|cannot|without|nor|neither)\b|\bno\b(?!\.?\s*\[)|n['’]t\b",
        r"\blakhs?\b|\blacs?\b",
        r"\bcrores?\b",
        r"\bthousands?\b",
    ),
    "hi-IN": (
        r"तक|पहले(?!\s*\[)|पूर्व(?![\u0900-\u097f])|अंतिम|आख़िरी|आखिरी",
        r"(?:के|उसके)\s+बाद|पश्चात",
        r"\]\s*से(?=[\s,।]|$)(?!\s*(?:पहले|पूर्व))",
        r"नहीं|(?<!\S)(?:मत|न|ना)(?![^\s।,.])|बिना",
        r"लाख",
        r"करोड",
        r"हज़ार|हजार",
    ),
    "ta-IN": (
        r"குள்|முன்(?:பு|னர்|னதாக|பாக)?(?![\u0b80-\u0bff])|வரை(?![\u0b80-\u0bff])|கடைசி",
        r"பிறகு|பின்னர்|பின்(?!\S)",
        r"\]\s*(?:\S+\s+)?முதல்",
        r"வேண்டாம்|இல்லை|ில்லை|ாமல்|கூடாது|ாது(?![^\s.,])|ாதீர்|ாதே",
        r"லட்ச",
        r"கோடி",
        r"ஆயிர",
    ),
}
_SENSE = {
    code: [re.compile(unicodedata.normalize("NFC", p), re.IGNORECASE) for p in patterns]
    for code, patterns in _SENSES.items()
}


def tongue(line: str) -> str:
    """The language a line is most likely in, by its letters. IDs and links do not count."""
    counts: dict[str, int] = {}
    for char in _ID.sub(" ", line):
        if char.isalpha():
            name = unicodedata.name(char, "").split(" ")[0]
            if code := _SCRIPTS.get(name):
                counts[code] = counts.get(code, 0) + 1
    return max(counts, key=lambda code: counts[code]) if counts else ""


def foreign(run: NoticeRun) -> list[int]:
    """The lines that are not in the visitor's language."""
    return [n for n, line in enumerate(run.notice.lines) if tongue(line) not in ("", run.language)]


def hide(line: str, language: str) -> tuple[str, list[str]]:
    """The line with a marker for every fact in it, and each fact as code writes it."""
    text = unicodedata.normalize("NFC", rules._digits(one_line(line)))
    text = re.sub(r"[\ue000-\uf8ff]", " ", text).replace("[", "(").replace("]", ")")
    facts: list[str] = []

    def keep(write: Callable[[str], str]) -> Callable[[re.Match[str]], str]:
        def replace(match: re.Match[str]) -> str:
            facts.append(write(match[0]))
            return chr(0xE000 + len(facts) - 1)

        return replace

    steps: list[tuple[re.Pattern[str], Callable[[str], str]]] = [(_ID, str)]
    steps += [
        (p, lambda t: _date(t, language))
        for p in (rules._ISO, rules._NAMED, rules._MONTH_FIRST, rules._NUMERIC)
    ]
    steps += [
        (re.compile(p.pattern + _HOUR_WORD, re.IGNORECASE), lambda t: _time(t, language))
        for p in (rules._PART_CLOCK, rules._NOON, rules._CLOCK, rules._CLOCK_24)
    ]
    steps += [(rules._WEEKDAY, lambda t: _weekday(t, language))]
    steps += [(_SHORT_DAY, lambda t: _weekday(f"{t} 1", language))]
    steps += [(_AMOUNT, str), (_NUMBER, str)]
    for pattern, write in steps:
        text = pattern.sub(keep(write), text)

    ordered: list[str] = []

    def number(match: re.Match[str]) -> str:
        ordered.append(facts[ord(match[0]) - 0xE000])
        return f"[{len(ordered)}]"

    return re.sub(r"[\ue000-\uf8ff]", number, text), ordered


def check(line: str, translated: str, language: str) -> str | None:
    """The translation with every fact written over by code, or None if it changed one."""
    marked, facts = hide(line, language)
    text, found = hide(translated, language)
    if sorted(map(_key, facts)) != sorted(map(_key, found)):
        return None
    rest = _MARKER.sub(" ", text)
    if not rest.strip() or re.search(r"[\d@₹\[\]<>]|://", rest):
        return None
    if tongue(rest) not in ("", language) or len(rest) > 4 * len(line) + 40:
        return None
    # "By 9 January", "on 9 January" and "after 9 January" are different promises.
    said, says = _senses(marked), _senses(text)
    if said and says and said != says:
        return None
    ours = {_key(fact): fact for fact in facts}
    return _MARKER.sub(lambda m: ours[_key(found[int(m[1]) - 1])], text)


def _key(fact: str) -> str:
    return re.sub(r"^(?:₹|rs\.?|inr)\s*|/-$|,(?=\d)", "", fact.casefold())


def _senses(marked: str) -> list[bool] | None:
    """Which of before, after, from, not, lakh, crore and thousand a line says. None: unknown."""
    if not (patterns := _SENSE.get(tongue(_MARKER.sub(" ", marked)))):
        return None
    plain = _SPAN.sub(" ", _ASIDE.sub(" ", marked))
    said = [bool(p.search(plain)) for p in patterns]
    if not _MARKER.search(marked):
        said[:3] = [False] * 3  # "First" and "later" set no date by themselves.
    return said


def _choose(run: NoticeRun, max_chars: int) -> list[int]:
    first = {n for item in run.items for n in item.lines}
    chosen, used = [], 0
    for n in sorted(foreign(run), key=lambda n: (n not in first, n)):
        size = len(one_line(run.notice.lines[n]))
        if used + size <= max_chars:
            used += size
            chosen.append(n)
    return chosen


def to_send(run: NoticeRun, max_chars: int) -> list[str]:
    """The lines that `explain` will send, so that their price is known before."""
    return [one_line(run.notice.lines[n]) for n in _choose(run, max_chars)]


async def _same(prism: DecisionModel, n: int, original: str, translation: str) -> bool:
    question = YesNoQuestion(
        instructions=(
            f"Look only at line_{n}. Does the translation tell the reader the same thing as the "
            "original?"
        ),
        criteria={
            "true": "Same people, same action, same request and same facts. Different wording or "
            "word order is fine.",
            "false": "Someone or something else is named, the action or the request is different, "
            "or a part is added, left out or turned around.",
        },
    )
    state = {f"line_{n}": {"original": original, "translation": translation}}
    reply = await prism.decide(state, {f"same_{n}": question})
    answer = reply.answers.get(f"same_{n}")
    return isinstance(answer, YesNoAnswer) and answer.noul >= SAME_LIMIT


async def explain(
    run: NoticeRun, translate: Translate, prism: DecisionModel, *, max_chars: int
) -> None:
    """Fill `run.meaning`. Lines that led to something come first, until `max_chars` is used.

    Raises SarvamError if no line can be shown and the service failed, so that a later try can work.
    """
    chosen = _choose(run, max_chars)

    async def one(n: int) -> tuple[int, str | None]:
        line = one_line(run.notice.lines[n])
        text = check(line, await translate(line, tongue(line), run.language), run.language)
        return n, text if text and await _same(prism, n, line, text) else None

    done = await asyncio.gather(*(one(n) for n in chosen), return_exceptions=True)
    lines: dict[int, str] = {}
    failed: SarvamError | None = None
    for result in done:
        if isinstance(result, SarvamError):
            failed = result
        elif isinstance(result, BaseException):
            raise result
        elif result[1]:
            lines[result[0]] = result[1]
    if failed and not lines:
        raise failed
    run.meaning = Meaning(
        lines=lines,
        missing=sorted(n for n in chosen if n not in lines),
        skipped=[n for n in foreign(run) if n not in chosen],
    )


def _date(text: str, language: str) -> str:
    found = rules.dates(text)
    if len(found) != 1:
        return text.strip()
    year, month, day = found.pop()
    try:
        date(year or 2024, month, day)
    except ValueError:
        return text.strip()
    return wording.plain_date(language, year, month, day)


def _time(text: str, language: str) -> str:
    # The word after an hour may not be part of the match, so it is put back for reading.
    found = rules.times(f"{text} बजे", certain=True)
    if len(found) != 1:
        return text.strip()
    hour, minute = found.pop()
    return wording.clock(language, hour, minute) if hour < 24 and minute < 60 else text.strip()


def _weekday(text: str, language: str) -> str:
    found = rules.weekdays(text)
    return wording.weekday(language, found.pop()) if len(found) == 1 else text.strip()
