"""Plain-code reading of the notice, the user's request and the user's answers. No model."""

from __future__ import annotations

import re
import unicodedata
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
    r"|आएँ|आएं|अनिवार्य|ज़रूरी|जरूरी|अंतिम तिथि"
    r"|தயவு|வேண்டும்|செலுத்த|சமர்ப்பி|கொடுக்க|அனுப்ப|கொண்டு வ|நிரப்ப|தெரிவிக்க|வரவும்",
    re.IGNORECASE,
)

_MATTERS = re.compile(
    r"\bdue\b|\blast (?:date|day)\b|\b(?:today|tomorrow|closed|cancel|postpone)|अंतिम|आखिरी"
    r"|கடைசி|இன்று|நாளை|விடுமுறை|ரத்து|ஒத்திவை",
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


# --- Fees ----------------------------------------------------------------------------------

_AMOUNT = re.compile(
    r"(?:₹|\brs\b\.?|\binr\b|ரூ(?:பாய்)?\.?)\s*(\d[\d,]*(?:\.\d{1,2})?)"
    r"|(?<![\d.,])(\d[\d,]*(?:\.\d{1,2})?)\s*(?:rupees\b|रुपये|रुपए|रुपयों|ரூபா)",
    re.IGNORECASE,
)
_PLACE = re.compile(
    r"\bat\s+(?:the\s+|our\s+|your\s+)?"
    r"((?:(?!(?:by|before|on|at|in|to|of|and|or|from)\b)[^\W\d_][\w'\u2019-]*\s+){0,3}"
    r"(?:counter|office|desk|reception|branch|school|clinic|hospital|bank|library|gate))\b",
    re.IGNORECASE,
)
_PLACE_HI = re.compile(
    r"(?<!\S)((?:(?!(?:शुल्क|फीस|राशि|तक|को|का|की|कृपया|और)\s)[^\s,।\d₹]+\s+){0,2}"
    r"(?:कार्यालय|काउंटर|शाखा|बैंक|स्कूल|विद्यालय|अस्पताल|क्लिनिक))\s+(?:में|पर)(?!\S)"
)


def amounts(line: str) -> list[str]:
    """The sums of money that a line names, each once, as "₹1,200"."""
    text = unicodedata.normalize("NFC", line)
    return list(dict.fromkeys(f"₹{(a or b).rstrip(',')}" for a, b in _AMOUNT.findall(text)))


# A payment ID has no dot after the @. With one, it is an email address.
_PAYEE = re.compile(r"(?<![\w.@-])[A-Za-z0-9][\w.-]*@[A-Za-z][A-Za-z0-9]*(?![\w@-]|\.\w)")


def payees(line: str) -> list[str]:
    """The payment IDs that a line names, whole and as written, each once."""
    return list(dict.fromkeys(_PAYEE.findall(line)))


def fee_place(line: str) -> str:
    """Where a fee is to be paid, in the line's own words. Empty when the line does not say."""
    text = one_line(unicodedata.normalize("NFC", line))
    found = _PLACE.search(text) or _PLACE_HI.search(text)
    return found[1] if found else ""


# --- The user's request --------------------------------------------------------------------

_NOT = re.compile(
    r"\b(?:don'?t|do not|dont|never|no|not|without|except|skip|leave out|mat|nahi|nahin)\b"
    r"|मत|नहीं|(?<!\S)न(?!\S)|बिना|सिवाय|छोड़|रहने\s+द"
    r"|(?<!\S)ना(?=\s+\S)"  # At the end of a request, "ना" only means "please".
    r"|வேண்டாம்|வேணாம்|வேண்டா(?!\S)|இல்லாம|கூடாது|இல்லை|ில்லை|தவிர|ாமல்|ாதே|ாதீர்",
    re.IGNORECASE,
)
_HARMLESS = re.compile(
    r"\b(?:don'?t|do not|dont|never)\s+(?:forget|miss|worry)\b|\bno (?:problem|rush|hurry)\b"
    # "Without fail" and "don't forget" ask for the thing.
    r"|(?<!\S)(?:मत|न|ना|नहीं)\s+भूल(?!कर|के)\S*|बिना\s+भूले"
    r"|(?<!\S)भूल(?:ना|िएगा|िये|िए|ो|ें|े)\s+(?:मत|नहीं)(?!\S)"
    r"|(?:தவறாமல்|தவறாம(?!\S)|தப்பாமல்|மறக்காமல்|மறக்காம(?!\S)|மறவாமல்|தாமதிக்காமல்|தயங்காமல்)"
    r"|(?:மறக்க|மறந்துவிட|கவலைப்பட)\s*(?:வேண்டாம்|வேணாம்|கூடாது)|மறக்காத\S*|மறந்து(?:வி)?டாத\S*|மறந்திடாத\S*",
    re.IGNORECASE,
)
_ONLY = re.compile(r"\b(?:only|sirf)\b|सिर्फ|सिर्फ़|केवल|மட்டும", re.IGNORECASE)
# "Nothing except a reminder" is the opposite of "everything except a reminder".
_EXCEPT = re.compile(r"\b(?:except|besides|other than|but)\b|अलावा|सिवाय|தவிர", re.IGNORECASE)
_NOTHING = re.compile(
    r"\bnothing\b|\bnot\b.*\banything\b|n'?t\b.*\banything\b|कुछ\s+(?:भी\s+|और\s+)?(?:मत|नहीं|न|ना)(?!\S)"
    r"|எதுவும்|எதையும்",
    re.IGNORECASE,
)
_KINDS = {
    Kind.DRAFT: re.compile(
        r"repl(?:y|ies)|respon|answer|draft|write|message|जवाब|उत्तर|jawab|பதில்|எழுத", re.IGNORECASE
    ),
    Kind.SEND: re.compile(
        r"send|repl(?:y|ies)|respon|message|भेज|जवाब|उत्तर|jawab|அனுப்ப|பதில்", re.IGNORECASE
    ),
    Kind.REMINDER: re.compile(r"remind|रिमाइंडर|याद|நினைவூட்ட", re.IGNORECASE),
    Kind.CALENDAR: re.compile(
        r"calend[ae]r|event|appointment|कैलेंडर|நாட்காட்டி|காலண்டர்|கேலெண்டர்", re.IGNORECASE
    ),
}


def ruled_out(request: str) -> tuple[frozenset[Kind], bool]:
    """What the user ruled out, and whether a "not" was left unread (then ask about everything).

    This can only narrow what may be done.
    """
    text = _HARMLESS.sub(" ", request.replace("\u2019", "'"))
    out: set[Kind] = set()
    unread = False
    for sentence in re.split(r"[.;!?।\n]|\bbut\b|लेकिन|मगर|ஆனால்", text):
        if _EXCEPT.search(sentence) and _NOTHING.search(sentence):
            unread = True
            continue
        wanted: set[Kind] = set()
        for clause in re.split(r",|\band\b|(?<!\S)और(?!\S)|மற்றும்", sentence):
            named = {kind for kind, words in _KINDS.items() if words.search(clause)}
            if _NOT.search(clause):
                out |= named
                unread |= not named and not re.search(
                    r"\bpay|भुगतान|பணம்|செலுத்த", clause, re.IGNORECASE
                )
            else:
                wanted |= named
        if _ONLY.search(sentence):
            out |= (UNDOABLE | {Kind.SEND}) - wanted if wanted else set()
            unread |= not wanted
    return frozenset(out), unread


# --- The user's answers --------------------------------------------------------------------

_YES = {"yes", "y", "ok", "okay", "yes please", "do it", "yes do it", "haan", "han", "ha"}
_YES |= {"हाँ", "हां", "जी", "जी हाँ", "ठीक है", "करें", "हाँ करें", "हां करें"}
_YES |= {"ஆம்", "ஆமாம்", "சரி", "செய்", "செய்யவும்", "ஆம் செய்யவும்"}
_NO = {"no", "n", "no thanks", "don't", "don't do it", "nahi", "nahin", "नहीं", "जी नहीं", "मत करें"}
_NO |= {"இல்லை", "வேண்டாம்", "செய்ய வேண்டாம்"}


def yes_or_no(answer: str) -> bool | None:
    words = " ".join(re.sub(r"[,.!।]", " ", plain(answer)).split())
    return True if words in _YES else False if words in _NO else None


# What a notice may ask to have counted, and how a reply names it.
_COUNTED = {
    "adults": "adult adults",
    "children": "child children kid kids",
    "people": "person persons people",
    "members": "member members",
    "guests": "guest guests",
    "students": "student students",
    "parents": "parent parents",
    "सदस्यों": "सदस्य सदस्यों",
    "लोगों": "लोग लोगों",
    "व्यक्तियों": "व्यक्ति व्यक्तियों",
    "बच्चों": "बच्चा बच्चे बच्चों",
}
_COUNTED_BY = {word: name for name, words in _COUNTED.items() for word in words.split()}


def counted(line: str, answer: str) -> tuple[str, str] | None:
    """What the line asks to have counted and the number the user gave, such as
    ("adults_attending", "2"). None unless both are plain."""
    text = plain(line)
    asked = re.search(r"\b(?:number of|how many) ([a-z]+)|कितने (\S+)|(\S+) की संख्या", text)
    given = re.fullmatch(r"(\d{1,3})(?: (\S+))?", plain(answer))
    if not asked or not given:
        return None
    name = _COUNTED_BY.get(next(word for word in asked.groups() if word))
    named = {_COUNTED_BY[w] for w in re.findall(r"[^\s.,;:!?।()]+", text) if w in _COUNTED_BY}
    if not name or named != {name} or (given[2] and _COUNTED_BY.get(given[2]) != name):
        return None
    coming = re.search(r"\b(?:attend|com(?:e|ing)\b|join)|आएँगे|आएंगे|आने वाले|उपस्थित", text)
    return f"{name}_attending" if coming else name, given[1]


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
