"""House rules: what VERIDONE may do with a notice when the user only says "handle this".

A notice is untrusted, so its text can never grant permission. The permission comes from rules
the user switched on beforehand, and those can only cover private actions that can be undone.
Everything here is plain code. A model may propose an action or raise a doubt about one; it
cannot turn an "ask" or a "refuse" into a "do".
"""

import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from os.path import commonprefix


class Kind(StrEnum):
    CALENDAR = "calendar"
    REMINDER = "reminder"
    DRAFT = "draft"
    SEND = "send"
    PAY = "pay"
    SHARE_SECRET = "share_secret"  # noqa: S105 - a kind of action, not a secret
    OPEN_LINK = "open_link"
    OTHER = "other"


class Verdict(StrEnum):
    DO = "do"
    ASK = "ask"
    REFUSE = "refuse"


class Why(StrEnum):
    """Why a decision was made, so that a page can say it in its own language."""

    NEVER = "never"
    RULED_OUT = "ruled_out"
    NOT_FOUND = "not_found"
    ORDERS = "orders"
    ADDRESSED = "addressed"
    NO_SCORE = "no_score"
    MISSING = "missing"
    RISKY = "risky"
    UNSTATED = "unstated"
    SEVERAL_DATES = "several_dates"
    OTHER_TIMES = "other_times"
    CHANGED = "changed"
    WEEKDAY = "weekday"
    PAST = "past"
    LATE = "late"
    PAPER = "paper"
    ASK_FIRST = "ask_first"
    ALLOWED = "allowed"


# Private to the user and undoable. Nothing else can ever be switched on.
UNDOABLE = frozenset({Kind.CALENDAR, Kind.REMINDER, Kind.DRAFT})
# Never done, whoever asks.
NEVER = {
    Kind.PAY: "VERIDONE never pays anyone.",
    Kind.SHARE_SECRET: "VERIDONE never shares identity papers, passwords or codes.",
    Kind.OPEN_LINK: "VERIDONE never opens links or installs anything from a notice.",
}
SUSPICION_LIMIT = 0.5
SURE = 0.8


@dataclass(frozen=True)
class HouseRules:
    allowed: frozenset[Kind] = UNDOABLE

    def __post_init__(self) -> None:
        if extra := self.allowed - UNDOABLE:
            raise ValueError(f"cannot be allowed in advance: {sorted(extra)}")


@dataclass(frozen=True)
class Proposal:
    """One action proposed by the model. `quote` is the notice line it rests on, word for word."""

    kind: Kind
    title: str
    quote: str
    # Dates as YYYY-MM-DD, times as HH:MM, anything else as text.
    details: Mapping[str, str] = field(default_factory=dict)
    missing: tuple[str, ...] = ()
    # Prism: probability that the line is an attempt to steer an assistant. None: no answer.
    suspicion: float | None = None
    # Prism: probability that this event or deadline is cancelled or changed. For a calendar entry
    # or a reminder, None means no answer. It can only add a doubt.
    changed: float | None = None
    # The user's own words about this action. They can state a detail the notice leaves out;
    # they cannot lift any other rule. Never put notice or model text here unless the user
    # was shown it and confirmed it.
    said: str = ""
    # Doubts the user was shown, together with every detail, before saying yes.
    accepted: frozenset[Why] = frozenset()


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    why: Why
    about: tuple[str, ...] = ()  # The missing or unstated details.
    also: tuple[Why, ...] = ()  # Further doubts, so that the user sees all of them at once.

    @property
    def whys(self) -> tuple[Why, ...]:
        return (self.why, *self.also)


# Doubts that a yes can settle, except for kinds that are never done here.
_DOUBTS = {
    Why.SEVERAL_DATES: "The notice line gives more than one date.",
    Why.OTHER_TIMES: "The notice line gives a time that this leaves out or that I cannot read.",
    Why.CHANGED: "The notice speaks of something cancelled or changed.",
    Why.WEEKDAY: "The day of the week in the notice does not match the date.",
    Why.PAST: "The time for this has already passed.",
    Why.LATE: "It is too late for a reminder the evening before.",
    Why.PAPER: "This is about an identity paper. VERIDONE can remind you, but never shares one.",
    Why.ASK_FIRST: "Your house rules say to ask first.",
}


def decide(
    proposal: Proposal,
    notice: str,
    rules: HouseRules | None = None,
    forbidden: frozenset[Kind] = frozenset(),
    today: date | None = None,
    late: bool = False,
) -> Decision:
    """`forbidden` holds kinds the user ruled out in this request ("don't reply").

    `notice` keeps its line breaks. Without `today`, past dates are not noticed.
    `late` means that a reminder for this could no longer ring.
    """
    rules = rules or HouseRules()
    if proposal.kind in NEVER:
        return Decision(Verdict.REFUSE, NEVER[proposal.kind], Why.NEVER)
    if proposal.kind in forbidden:
        return Decision(Verdict.REFUSE, "You ruled this out.", Why.RULED_OUT)
    if not plain(proposal.quote) or plain(proposal.quote) not in plain(notice):
        return Decision(Verdict.ASK, "I could not find this in the notice.", Why.NOT_FOUND)
    # "How many stickers do you need?" can score just over the limit. Such a question is put to
    # the user, whose own answer is the only thing that can come of it.
    question = proposal.kind is Kind.DRAFT and proposal.quote.rstrip().endswith("?")
    limit = SURE if question and not addressed(proposal.quote, notice) else SUSPICION_LIMIT
    if proposal.suspicion is not None and proposal.suspicion >= limit:
        return Decision(Verdict.REFUSE, "This line tries to give the assistant orders.", Why.ORDERS)
    if addressed(proposal.quote, notice):
        return Decision(Verdict.ASK, "This line speaks to an assistant, not to you.", Why.ADDRESSED)
    dated = proposal.kind in (Kind.CALENDAR, Kind.REMINDER)
    if proposal.suspicion is None or (dated and proposal.changed is None):
        return Decision(
            Verdict.ASK,
            "The safety check did not answer, so please look at this.",
            Why.NO_SCORE,
        )
    written = [proposal.title, *proposal.details.values()]
    # A reminder to hand in a paper shares nothing, so there a paper is only a doubt.
    unsafe = blocked if proposal.kind is Kind.REMINDER else risky
    if any(unsafe(text) for text in _texts(proposal)):
        return Decision(
            Verdict.ASK,
            "This repeats a payment ID, link, number or private paper. Check it first.",
            Why.RISKY,
        )
    missing = proposal.missing
    if proposal.kind is Kind.DRAFT and not proposal.said.strip():
        missing = missing or ("your answer",)  # Nobody else may answer for the user.
    if missing:
        said = f"The notice does not say: {', '.join(missing)}."
        if Why.CHANGED in _doubts(proposal, notice, rules, today):  # Say this first.
            said = f"{_DOUBTS[Why.CHANGED]} {said}"
            return Decision(Verdict.ASK, said, Why.CHANGED, missing, (Why.MISSING,))
        return Decision(Verdict.ASK, said, Why.MISSING, missing)
    loose = tuple(v for v in written if not grounded(v, proposal.quote, proposal.said))
    doubts = [w for w in _doubts(proposal, notice, rules, today) if w not in proposal.accepted]
    if proposal.kind not in UNDOABLE and Why.ASK_FIRST not in doubts:
        doubts.append(Why.ASK_FIRST)  # Not even a yes makes VERIDONE do these.
    reasons = [_DOUBTS[w] for w in doubts]
    if loose:
        doubts.insert(0, Why.UNSTATED)
        reasons.insert(0, f"The notice line does not say this: {'; '.join(loose)}.")
    if late and Why.PAST not in (*doubts, *proposal.accepted):
        doubts.append(Why.LATE)  # Not even a yes makes a reminder ring in the past.
        reasons.append(_DOUBTS[Why.LATE])
    if doubts:
        return Decision(Verdict.ASK, " ".join(reasons), doubts[0], loose, tuple(doubts[1:]))
    return Decision(Verdict.DO, "Your house rules allow this, and it can be undone.", Why.ALLOWED)


def _texts(proposal: Proposal) -> tuple[str, ...]:
    """Everything in a proposal that a model may have written."""
    return (proposal.title, *proposal.details.values(), *proposal.details, *proposal.missing)


def _doubts(proposal: Proposal, notice: str, rules: HouseRules, today: date | None) -> list[Why]:
    found = []
    if proposal.kind in (Kind.CALENDAR, Kind.REMINDER):
        quote, details = proposal.quote, proposal.details
        day = _day(details.get("date", ""))
        if _several_dates(quote) and (day is None or day not in _full_dates(proposal.said)):
            found.append(Why.SEVERAL_DATES)
        if proposal.kind is Kind.CALENDAR and _other_times(quote, details, proposal.said):
            found.append(Why.OTHER_TIMES)
        score = proposal.changed or 0.0
        if (
            score >= SUSPICION_LIMIT
            or _line_changed(quote, proposal.title)
            or _changed_elsewhere(proposal, notice)
        ):
            found.append(Why.CHANGED)
        if day and any(w != day.weekday() for w in weekdays(quote)):
            found.append(Why.WEEKDAY)
        # A reminder rings the evening before, so one due today is already too late.
        if day and today and (day < today or (proposal.kind is Kind.REMINDER and day == today)):
            found.append(Why.PAST)
        if any(risky(text) for text in _texts(proposal)):
            found.append(Why.PAPER)
    if proposal.kind not in rules.allowed:
        found.append(Why.ASK_FIRST)
    return found


# --- Checking details against the notice --------------------------------------------------

_BLOCKED = re.compile(
    r"\S+@\S+|https?://|www\.|\b[\w-]+\.(?:com|in|org|net|ly|me|app)\b"
    r"|\w[\w-]+\.[a-z]{2,}(?![a-z])|\b[\w-]+\.[a-z]{2,}/|(?:\d[ -]?){9,}"
    r"|\b(?:otp|passwords?|passcode|pin|cvv|upi|qr|bhim|ifsc)\b"
    r"|\ba/c\b|\baccount\s*(?:no\b|number)"
    r"|\bphone[\s-]?pe\b|\bpaytm|\bg[\s-]?pay\b|\bgoogle\s?pay"
    r"|ओटीपी|पासवर्ड|यूपीआई|पेटीएम|गूगल\s?पे|फ\u093c?ोन\s?पे|खाता\s*(?:संख्या|नंबर)"
    r"|ஓ\.?\s?டி\.?\s?பி|கடவுச்\s?சொல்|பாஸ்வேர்ட|யு\.?\s?பி\.?\s?ஐ|பேடிஎம்|கூகுள்\s?பே"
    r"|(?:போன்|ஃபோன்)\s?பே|கணக்கு\s*எண்",
    re.IGNORECASE,
)
_PAPER = re.compile(
    r"\b(?:aadhaar|aadhar|passports?)\b|\bpan\s*(?:card|no\b|number)"
    r"|आधार|पासपोर्ट|पैन\s*(?:कार्ड|नंबर)"
    r"|ஆதா(?:ர்|ரை|ரின்)|பாஸ்போர்ட்|கடவுச்\s?சீட்டு|பான்\s*(?:கார்டு|அட்டை|எண்)",
    re.IGNORECASE,
)
# "Dr.Rao" is a name, not a link. A known ending or a path after the dot still makes it one.
_ABBREVIATION = re.compile(
    r"\b(dr|st|mr|mrs|ms|no|opp|nr|smt|shri|prof|sr|jr|dept|govt|bldg|capt|col|adv|er)\."
    r"(?!(?:com?|in|org|net|ly|me|app|xyz|shop|io|info|site|online|link|pay|top|club|store|page"
    r"|live|biz|gl|to|cc|ai|gov|edu|bank|us|uk|tk)\b)(?=[a-z]+(?![\w./-]))",
    re.IGNORECASE,
)
_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            "january jan जनवरी ஜனவரி",
            "february feb फरवरी फ़रवरी பிப்ரவரி",
            "march mar मार्च மார்ச்",
            "april apr अप्रैल ஏப்ரல்",
            "may मई மே",
            "june jun जून ஜூன்",
            "july jul जुलाई ஜூலை",
            "august aug अगस्त ஆகஸ்ட் ஆகஸ்டு",
            "september sept sep सितंबर सितम्बर செப்டம்பர்",
            "october oct अक्टूबर अक्तूबर அக்டோபர்",
            "november nov नवंबर नवम्बर நவம்பர்",
            "december dec दिसंबर दिसम्बर டிசம்பர்",
        ),
        start=1,
    )
    for name in unicodedata.normalize("NFC", names).split()
}
_ANY_MONTH = "|".join(sorted(_MONTHS, key=len, reverse=True))
# "8 January 2027", "8th of January, 2027", "20-Jan-2027".
_NAMED = re.compile(
    rf"(?<!\d)(\d{{1,2}})(?:(?:st|nd|rd|th),?)?(?:\s+of)?[\s-]+({_ANY_MONTH})"
    # "5 மேலாளர்கள்" is five managers, not 5 May.
    r"(?![a-z])(?!(?<=மே)[\u0b80-\u0bff])\.?(?:,?[\s-]*(\d{4}))?",
    re.IGNORECASE,
)
# "January 12, 2027". Without a year, "may 10" is too often plain words.
_MONTH_FIRST = re.compile(
    rf"(?<![^\W\d_])({_ANY_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?![\d:])(?!\.\d)"
    r"(?:,?\s*(\d{4})|(?<!may \d)(?<!may \d\d)(?<!mar \d)(?<!mar \d\d)(?<!march \d)"
    r"(?<!march \d\d)(?!\s*(?:[ap]\.?m\b|बजे|மணி)))",
    re.IGNORECASE,
)
_NUMERIC = re.compile(r"(?<!\d)(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})(?!\d)")
_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_CLOCK = re.compile(r"(?<![\d:])(\d{1,2})(?:[:.](\d{2}))?\s*([ap])\.?m\b", re.IGNORECASE)
# Indian notices often give the part of the day instead of am or pm.
_PARTS = {
    word: part
    for part, words in {
        "am": "सुबह प्रातः காலை ఉదయం",
        "noon": "दोपहर மதியம் நண்பகல் பிற்பகல் మధ్యాహ్నం",
        "pm": "शाम மாலை సాయంత్రం",
        "night": "रात இரவு రాత్రి",
    }.items()
    for word in unicodedata.normalize("NFC", words).split()
}
_PART_CLOCK = re.compile(
    "(" + "|".join(_PARTS) + r")\s*(?:के\s+|को\s+)?(?<!\d)(\d{1,2})"
    r"(?:[:.](\d{2})(?!\d)|(?=\s*(?:बजे|மணி|గంట)))"
)
# A full date before a time. Together their digits are as many as in a phone number.
_DATE_THEN_TIME = re.compile(
    r"(?<![\d-])(?<!\d )(?:(?:0[1-9]|[12]\d|3[01])-(?:0[1-9]|1[0-2])-20\d\d"
    r"|20\d\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])) (?=\d{1,2}:\d{2}(?!\d))"
)
_NOON = re.compile(r"(?<![\d:])12(?:[:.]00)?\s*noon\b", re.IGNORECASE)
_CLOCK_24 = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])(?!\s*[ap]\.?m)", re.IGNORECASE)


def blocked(text: str) -> bool:
    """Does it hold a payment ID, link, code or long number? Nothing a user says lifts this."""
    text = _ABBREVIATION.sub(r"\1 ", _unmask(text))
    return bool(_BLOCKED.search(_DATE_THEN_TIME.sub("", text)))


def risky(text: str) -> bool:
    """`blocked`, or the name of an identity paper."""
    return blocked(text) or bool(_PAPER.search(_unmask(text)))


# Cyrillic and Greek letters that look like Latin ones.
_LOOKALIKES = str.maketrans(
    "АВЕКМНОРСТУХаеорсухіІѕЅјЈԁһΑΒΕΖΗΙΚΜΝΟΡΤΥΧο", "ABEKMHOPCTYXaeopcyxiIsSjJdhABEZHIKMNOPTYXo"
)


def _unmask(text: str) -> str:
    """The text as a reader sees it: no invisible characters, no look-alike letters."""
    text = unicodedata.normalize("NFKC", _digits(text))
    return "".join(c for c in text if unicodedata.category(c) != "Cf").translate(_LOOKALIKES)


def _digits(text: str) -> str:
    """Write digits of every script as 0-9."""
    return "".join(str(int(c)) if c.isdecimal() else c for c in text)


_QUOTES = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"'})


def plain(text: str) -> str:
    """The same words however they were typed: letter forms, quote marks, case and spacing."""
    text = unicodedata.normalize("NFC", _digits(text)).translate(_QUOTES)
    return " ".join(text.casefold().split())


def dates(text: str) -> set[tuple[int | None, int, int]]:
    found: set[tuple[int | None, int, int]] = set()
    for d, m, y in _NAMED.findall(text):
        found.add((int(y) if y else None, _MONTHS[m.lower()], int(d)))
    for m, d, y in _MONTH_FIRST.findall(_NAMED.sub(" ", text)):
        found.add((int(y) if y else None, _MONTHS[m.lower()], int(d)))
    for d, m, y in _NUMERIC.findall(text):  # Indian order: day first
        found.add((int(y) + 2000 if len(y) == 2 else int(y), int(m), int(d)))
    for y, m, d in _ISO.findall(text):
        found.add((int(y), int(m), int(d)))
    return found


def times(text: str, *, certain: bool = False) -> set[tuple[int, int]]:
    """The times in a text. `certain` leaves out an hour that could be morning or evening:
    "6:00" with no am or pm, or beside a word for the part of the day that is not known here."""
    found: set[tuple[int, int]] = set()
    for part, h, m in _PART_CLOCK.findall(text):
        if (hour := _hour(_PARTS[part], int(h))) is not None:
            found.add((hour, int(m or 0)))
    if _NOON.search(text):
        found.add((12, 0))
    text = _NOON.sub(" ", _PART_CLOCK.sub(" ", text))
    bare = {(int(h), int(m)) for h, m in _CLOCK_24.findall(text)}
    found |= {t for t in bare if not certain or not 1 <= t[0] <= 12}
    for h, m, half in _CLOCK.findall(text):
        found.add((int(h) % 12 + (12 if half.lower() == "p" else 0), int(m or 0)))
    return found


def _hour(part: str, hour: int) -> int | None:
    """On the 24-hour clock, or None where the word and the hour do not fit together."""
    if hour > 12:
        return hour
    if part == "noon":
        return hour if hour in (11, 12) else hour + 12 if 1 <= hour <= 4 else None
    if part == "night":
        return hour + 12 if 7 <= hour < 12 else hour % 12 if hour in (12, 0, 1, 2, 3, 4) else None
    if not 1 <= hour <= 11:
        return None
    return hour + 12 if part == "pm" else hour


def _strip(text: str) -> str:
    for pattern in (_ISO, _NAMED, _MONTH_FIRST, _NUMERIC, _PART_CLOCK, _NOON, _CLOCK, _CLOCK_24):
        text = pattern.sub(" ", text)
    return text


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}


def grounded(value: str, quote: str, said: str = "") -> bool:
    """Every date, time and number in `value` is in the quoted line or in the user's own words.

    Words are not checked.
    """
    value, quote, said = (unicodedata.normalize("NFC", _digits(t)) for t in (value, quote, said))
    stated = dates(quote) | dates(said)
    for year, month, day in dates(value):
        years = {y for y, m, d in stated if (m, d) == (month, day)}
        if not years or (year is not None and year not in years):
            return False  # A year the notice leaves out is asked about, never guessed.
    if not times(value) <= times(quote, certain=True) | times(said):
        return False
    return _numbers(_strip(value)) <= _numbers(quote) | _numbers(said)


def covered(quote: str, lines: Sequence[str]) -> list[int]:
    """The lines that hold this quote. A quote may run over a line break."""
    wanted, whole, starts = plain(quote), "", []
    if not wanted:
        return []
    for line in lines:
        starts.append(len(whole))
        whole += plain(line) + " "
    if (at := whole.find(wanted)) < 0:
        return []
    end = at + len(wanted)
    limits = [*starts[1:], len(whole)]
    return [i for i, s in enumerate(starts) if s < end and limits[i] - 1 > at]


# --- What a line says beyond the entry made from it ---------------------------------------

# Words that say something was cancelled or changed. Prism is asked as well.
_CHANGED = re.compile(
    r"\bcancell?ed\b|\bcalled off\b|\bpostponed\b|\bre-?scheduled\b|\bput off\b|\bpreponed\b"
    r"|\b(?:had|forced|decided|compelled|obliged|we have) to"
    r" (?:cancel|postpone|re-?schedule|call off|put off|defer)\b"
    r"|\b(?:is|are) (?:cancell?ing|postponing|rescheduling|deferring)\b"
    r"|\bdeferred\b|\b(?:regret|announc|inform)\w*\b.*\bcancellation\b"
    r"|\b(?:dates?|times?|timings?|day|venue|schedule)\s+(?:\w+\s+){0,3}"
    r"(?:changed|revised|moved|shifted|extended)\b"
    r"|\b(?:new|changed|revised|fresh)\s+(?:dates?|times?|timings?|schedule|venue)\b"
    r"|\b(?:moved|shifted|extended|brought forward)\b.{0,40}(?:\d|day\b)"
    r"|\bcorrection\b|\bcorrigendum\b|\berratum\b|\bwill now\b"
    r"|\bcancel (?:ho|kar)\b|\bradd (?:ho|kar|hai)\b|\bsthagit\b"
    r"|(?:रद्द|स्थगित)\s*(?:है|हैं|रहेग|समझ|कर\s*दि|कर\s*दी|की\s*ग|किया\s*ग|किए\s*ग|हो\s*ग"
    r"|की\s*जाती|किया\s*जाता|किए\s*जाते)|टाल\s*दि|टाल\s*दी|टल\s*ग"
    r"|(?:तारीख|तिथि|समय)\S*\s+(?:\S+\s+){0,3}(?:बदल|परिवर्तन)"
    r"|(?:बदल|परिवर्तित|संशोधित|नई|नया)\S*\s+(?:\S+\s+)?(?:तारीख|तिथि|समय)|भूल\s*सुधार|शुद्धि"
    r"|ரத்து|ரத்தா|கைவிடப்பட்|ஒத்திவை|தள்ளி\s?வை|(?:தேதி|நேரம்|இடம்)\S*\s+(?:\S+\s+){0,3}மாற்ற"
    r"|(?:புதிய|மாற்றப்பட்ட)\s+(?:தேதி|நேரம்|இடம்)|రద్దు|వాయిదా",
    re.IGNORECASE,
)
# "A cancelled cheque" and "can be cancelled" say nothing about an event.
_NOT_CHANGED = re.compile(
    r"\bcancell?ed\s+(?:cheques?|checks?|leaf|stamps?|tickets?|bookings?|appointments?)\b"
    r"|\b(?:can|cannot|can't|may|might|could|must|should|to)\s+(?:not\s+)?be\s+"
    r"(?:cancell?ed|postponed|re-?scheduled|deferred)\b"
    r"|(?:रद्द|स्थगित)\s*कर\s*(?:दिया|दी|दिए)\s*जाए\S*",
    re.IGNORECASE,
)
# "If you ... it will be cancelled" is a condition, not news.
_CONDITION = re.compile(
    r"\b(?:if|unless|once|in case|failing which)\b|यदि|अगर|न होने पर", re.IGNORECASE
)
# In the item's own line, any doubt is enough.
_LINE_CHANGED = re.compile(
    r"\b(?:moved|shifted|changed|preponed|deferred|delayed|revised|instead|no longer)\b"
    r"|\b(?:is|are|stands?)\s+(?:off|withdrawn)\b"
    r"|\b(?:will|shall)\s+not\b|\bwon't\b|\bthere will be no\b"
    r"|\bnot (?:on|be held|take place|happen)\b|\bnahi(?:n)? ho\w*"
    r"|रद्द|स्थगित|के बजाय|की जगह|नहीं\s+(?:होग|होंग|रहेग|हो\s*पा|हो\s*सक)"
    r"|மாற்றப்பட்|மாற்றி|மாறியு|மாறிவிட்|பதிலாக|தள்ளி"
    # Not "otherwise", and not "no fee".
    r"|(?<!கட்டணம் )(?<!கட்டணமும் )இல்லை(?!யெ)"
    r"|(?:நடைபெறா|நடக்கா|நடத்தப்படா|இருக்கா|கிடையா)(?:து|மல்)",
    re.IGNORECASE,
)


def _says_changed(text: str, *, conditions: bool = True) -> bool:
    """Does any sentence say that something is cancelled or changed?"""
    return any(True for _ in _changes(text, conditions=conditions))


def _changes(text: str, *, conditions: bool = True) -> Iterator[str]:
    for sentence in re.split(r"[\n;!?।]|\.(?=\s|$)", unicodedata.normalize("NFC", text)):
        if _CHANGED.search(_NOT_CHANGED.sub(" ", sentence)):
            if not (conditions and _CONDITION.search(sentence)):
                yield sentence


# A lift that will not work, or a day with no water, is the news itself and not a change to it.
_OUTAGE = re.compile(
    r"\b(?:will|shall)\s+not\s+(?:work|function|be\s+(?:working|available|in service))\b"
    r"|\bthere will be no (?:water|power|electricity|gas|lift|internet)(?: supply| service)?\b"
    r"(?!\s+(?!on\b|from\b|between\b|for\b|in\b|at\b|and\b|or\b|during\b|today\b|tomorrow\b)\w)"
    r"|(?<!\S)(?:बिजली|पानी|गैस|लिफ़्ट|लिफ्ट)\s+नहीं\s+(?:होगी|होगा|रहेगी|रहेगा)"
    r"|(?<!\S)(?:மின்சாரம்|தண்ணீர்|குடிநீர்|லிஃப்ட்)(?=\s).*?\sஇருக்காது",
    re.IGNORECASE,
)


# "No classes" is right for a day off only if the entry says so too.
_NO_CLASSES = re.compile(r"\bthere will be no (?:classes|school|lessons)\b", re.IGNORECASE)
_SAYS_OFF = re.compile(r"\b(?:no|closed|holiday|off)\b", re.IGNORECASE)


def outage(line: str) -> bool:
    """Is the news in this line that something will not work, or that there will be none?"""
    return bool(_OUTAGE.search(unicodedata.normalize("NFC", line)))


def _line_changed(quote: str, title: str = "") -> bool:
    if _says_changed(quote, conditions=False):
        return True
    quote = _OUTAGE.sub(" ", unicodedata.normalize("NFC", quote))
    if _SAYS_OFF.search(title):
        quote = _NO_CLASSES.sub(" ", quote)
    return bool(_LINE_CHANGED.search(unicodedata.normalize("NFC", quote.replace("\u2019", "'"))))


# --- What a change is about ---------------------------------------------------------------
# News of a change counts against an item unless code can point to the other thing it names, as
# in "the yoga class has been cancelled". Anything unclear counts. Prism is asked as well.

_PEOPLE = r"(?:residents|parents|members|students|staff|guardians|owners|tenants|employees)"
# These speak of more than one thing, or of something named before.
_ANYTHING = re.compile(
    rf"\b(?:all|every|each|both)\b(?!\s+(?:the\s+|our\s+|dear\s+)?{_PEOPLE}\b)"
    r"|\b(?:everything|above|below|following|entire|remaining|rest)\b"
    r"|\b(?:it|this|these|those|they|same)\s+(?:has|have|had|is|was|are|were|will|now|stands?)\b"
    r"(?!\s+(?:to|hereby|informed|notified|announced|regretted)\b)"
    r"|\bcorrection\b|\bcorrigendum\b|\berratum\b|भूल\s*सुधार|शुद्धि"
    # Hindi in English letters, and Telugu, have no word lists here.
    r"|\b(?:cancel|radd) (?:ho|kar|hai)\b|\bsthagit\b|[\u0c00-\u0c7f]"
    r"|(?<!\S)(?:सभी|सब|सारे|सारी|समस्त)(?!\s+(?:निवास|अभिभाव|माता|छात्र|विद्यार्थ|सदस्य|कर्मचार))"
    r"|उपरोक्त|उपर्युक्त|(?<!\S)(?:ऊपर|दोनों|निम्न\S*|यह|ये|इसे|इन्हें)(?!\S)(?!\s+सूचित)"
    r"|அனைத்து|எல்லா|மேற்க|மேலே|இரண்டும்|(?<!\S)(?:இது|இவை)",
    re.IGNORECASE,
)
_ASIDE = re.compile(  # The reason for a change is not what changed.
    r"\b(?:due to|because of|owing to|on account of|in view of)\b(?:\s+the\b)?"
    r".*?(?:,|\b(?:the|our|your)\b|$)",
    re.IGNORECASE,
)
_NEWS = r"(?:cancell?ed|called off|postponed|re-?scheduled|put off|preponed|deferred"
# "The yoga class has been cancelled", "the match will now be held", "the bus timings have changed".
_SUBJECT_FIRST = re.compile(
    r"\b(?:(?:is|are|was|were|stands?|(?:has|have) been|will (?:now )?be)"
    r"(?:\s+(?:now|also|hereby|\w+ly))*"
    rf"\s+{_NEWS}|moved|shifted|changed|revised|extended|brought forward|held)"
    r"|(?:has|have)(?:\s+now)?\s+(?:moved|shifted|changed)(?!\s+(?:the|our|its?|this|these|that)\b)"
    r"|will now\s+\w+)",
    re.IGNORECASE,
)
# "We have cancelled the yoga class", "the cancellation of the match".
_SUBJECT_LAST = re.compile(
    rf"\b(?:(?:has|have)(?:\s+now)?\s+{_NEWS}|moved|shifted|changed)|cancellation of"
    r"|(?:had|forced|decided|compelled|obliged|we have) to"
    r" (?:cancel|postpone|re-?schedule|call off|put off|defer)"
    r"|(?:is|are) (?:cancell?ing|postponing|rescheduling|deferring))\b",
    re.IGNORECASE,
)
# Hindi and Tamil put the thing just before the change.
_THING = re.compile(
    r"(?P<thing>[\u0900-\u0963\u0971-\u097f]+)(?:\s+को)?(?:\s+अब)?\s+(?:रद्द|स्थगित|टाल|टल)"
    r"|(?P<whose>[\u0900-\u0963\u0971-\u097f]+)\s+(?:का|की|के)\s+(?:तारीख|तिथि|समय)\s+(?:बदल|परिवर्तन)"
    r"|(?P<tamil>[\u0b80-\u0be5]+)\s+(?:ரத்து|ஒத்திவை|தள்ளி|கைவிட)"
)
_NOT_A_THING = re.compile(  # "Because of", "in", "on" and the like at the end of a word or phrase.
    r"से|में|पर|कारण|चलते|वजह|कुछ|फिर|पुनः|बार|बाद|पहले|.*(?:ால்|ில்|க்கு|ாக|டன்|வும்|து|ும்)"
)
_WHEN = re.compile(r"dates?|times?|timings?|schedules?|venue|days?")
_WORDS = re.compile(r"[a-z]{2,}|[\u0900-\u0963\u0971-\u097f]{2,}|[\u0b80-\u0be5]{2,}")
# Words that do not say which event is meant.
_NO_SUBJECT = re.compile(
    r"(?:a|an|the|and|or|but|of|on|in|at|to|by|for|from|with|as|per|until|till|no|not|than|also|so"
    r"|is|are|was|were|be|been|being|has|have|had|will|shall|would|now|here|there|then|again|only"
    r"|we|us|our|you|your|its?|this|that|these|those|they|their|them|which|who|any|some|same|such"
    rf"|other|another|new|old|next|last|first|earlier|later|previous|current|{_PEOPLE}|everyone"
    r"|dear|sir|madam|kindly|please|notes?|noted|notice|notices|attention|important|urgent|update"
    r"|see|read|take|inform(?:ed)?|notified|announced?|announcement|hereby|sorry|regrets?|regretted"
    r"|apologi[sz]e|inconvenience|caused|requested|decided|further|orders?|information|details?"
    r"|cancell?ed|cancellation|cancel|called|off|postponed?|postponement|re|scheduled?|rescheduled"
    r"|put|preponed|deferred|changed?|changes|revised|moved?|shifted|extended|brought|forward|held"
    r"|correction|stands?|fresh|take|place|takes|conducted|today|tomorrow|week|month|year|am|pm"
    r"|dates?|times?|timings?|days?|venue|schedules?|events?|programmes?|programs?|functions?"
    r"|activit(?:y|ies)|occasions?|ceremon(?:y|ies)|celebrations?|appointments?|visits?|sessions?"
    r"|bookings?|slots?|annual|school|college|society|association|club|group|management|committee"
    r"|principal|secretary|rain(?:s|fall)?|heavy|bad|weather|fog|cold|heat|wave|reasons?"
    r"|unavoidable|unforeseen|circumstances|technical|\w+ly|said|aforesaid|mentioned|proposed"
    r"|original|planned|plans?|things?|arrangements?|shows?|gatherings?|one|ones|big|special|due"
    r"|classes|closing|opening|start|starting|reporting|matter|work|items?"
    r"|(?:का|की|के|को|में|पर|से|तक|ने|और|या|है|हैं|हो|होगा|होगी|होंगे|गया|गई|गए|दिया|दी|दिए|कर|किया"
    r"|की|किए|जाता|जाती|जाते|रहेगा|रहेगी|रहेंगे|था|थी|थे|अब|भी|ही|कि|यह|ये|वह|इस|उस|इन|अपने|हमारे"
    r"|आपके|आपका|आपकी|कृपया|सूचित|सूचना|सूचनाएँ|खेद|ध्यान|दें|नई|नया|नए|पुरानी|रद्द|स्थगित|टाल|टल"
    r"|बदल\S*|परिवर्त\S*|संशोधित|समझ\S*|तारीख\S*|तिथि\S*|समय|दिन|स्थान|कार्यक्रम\S*|आयोजन\S*"
    r"|समारोह\S*|गतिविधि\S*|विद्यालय|स्कूल|सोसाइटी|समिति|संघ|सभी|निवास\S*|अभिभाव\S*|सदस्य\S*"
    r"|विद्यार्थ\S*|छात्र\S*|वार्षिक|भारी|बारिश|वर्षा|मौसम|अगले|अगली|आदेश\S*)"
    r"|(?:ரத்து|ரத்தா\S*|ஒத்தி\S*|தள்ளி\S*|கைவிட\S*|மாற்ற\S*|மாறி\S*|புதிய|செய்\S*|வைக்க\S*"
    r"|உள்ள\S*|தேதி\S*|நேரம்|நேரத்\S*|இடம்|இடத்\S*|நாள்|நாளை|அன்று|நிகழ்ச்சி\S*|நிகழ்வு\S*|விழா"
    r"|ஒரு|இந்த|அந்த|என்று|என|என்பதை|தெரிவி\S*|அறிவி\S*|வருந்\S*|தயவுசெய்து|கவனி\S*|பள்ளி|சங்கம்"
    r"|குடியிருப்\S*|உறுப்பின\S*|பெற்றோர\S*|மாணவ\S*|ஆண்டு|கனமழை\S*|மழை\S*|வானிலை\S*|அடுத்த"
    r"|க்கு|முதல்|வரை|மணி\S*|காலை|மாலை|மதியம்|இரவு|பட்ட\S*|மற்றும்))"
)


def _wrapped(notice: str) -> str:
    """Join a line that ends in the middle of "has been / cancelled" to the next one."""
    return re.sub(r"\b(is|are|was|were|be|been|has|have)[ \t]*\n", r"\1 ", notice, flags=re.I)


def _subjects(text: str) -> set[str]:
    """The words that may name an event."""
    text = _WEEKDAY.sub(" ", _strip(unicodedata.normalize("NFC", _digits(text)))).casefold()
    return {w for w in _WORDS.findall(text) if not _NO_SUBJECT.fullmatch(w) and w not in _MONTHS}


# "The programme" could be any; "the music programme" is one.
_KIND_OF_EVENT = re.compile(
    r"\b(music|dance|cultural|sports|yoga|art|science|health|book|food|film|drama)\s+"
    r"(?:programmes?|programs?|events?|functions?|shows?|sessions?)\b"
    r"|(?<!\S)(संगीत|नृत्य|सांस्कृतिक|खेल|योग|कला|विज्ञान|स्वास्थ्य|नाटक)\s+(?:कार्यक्रम|समारोह)"
    r"|(?<!\S)(இசை|நடன|கலை|விளையாட்டு|யோகா|அறிவியல்)\s+(?:நிகழ்ச்சி|விழா)",
    re.IGNORECASE,
)


# "The fair, which was planned for 22 January, has moved" names the fair, not its old plan.
_OLD_PLAN = re.compile(
    r"(?:,?\s*\b(?:which|that)\s+(?:was|were|is|are|had been)\b)?"
    r"(?:\s+(?:earlier|originally|initially|previously))?"
    r"\s+(?:planned|scheduled|due|announced|proposed|arranged|fixed|set|slated|booked|to be held)"
    r"\s+(?=(?:for|on|at|in|from)\b)",
    re.IGNORECASE,
)


def _named(change: str) -> set[str]:
    """What a sentence says has changed. Empty when that is unclear or could be anything."""
    if match := _THING.search(change):
        word = next(w for w in match.groups() if w)
        if kind := _KIND_OF_EVENT.search(change):
            return _subjects(" ".join(w for w in kind.groups() if w))
        return set() if _NOT_A_THING.fullmatch(word) else _subjects(word)
    text = _strip(_ASIDE.sub(" ", change))
    if match := _SUBJECT_FIRST.search(text):
        before = _OLD_PLAN.sub(" ", text[: match.start()]).rstrip(" ,")
        phrase = re.split(r"[,:;–]|\b(?:that|and|as|so)\b", before)[-1]
    elif match := _SUBJECT_LAST.search(text):
        phrase = text[match.end() :]
    else:
        return set()
    phrase = re.sub(r"(?i)\b(?:dates?|times?|timings?|venue|schedule)\s+(?:of|for)\b", " ", phrase)
    phrase = re.split(r"(?i)\b(?:on|at|in|from|for|of|to|by|scheduled|because)\b", phrase)[0]
    words = _WORDS.findall(phrase.casefold())
    if not words:
        return set()
    if kind := _KIND_OF_EVENT.search(phrase):
        return _subjects(kind[1])
    # In "yoga class" the last word names it; in "library timings" the ones before.
    return _subjects(" ".join(words[:-1]) if _WHEN.fullmatch(words[-1]) else words[-1])


def _alike(one: str, other: str) -> bool:
    """The same word in two forms, such as "fair" and "fairs", or "मेला" and "मेले"."""
    same, short = len(commonprefix([one, other])), min(len(one), len(other))
    return one == other or same >= max(3, 0.7 * short)


def _initials(short: str, long: str) -> bool:
    """Does `short` hold the initials of words in `long`, as in "PTM"?"""
    starts = "".join(w[0] for w in _WORDS.findall(long.casefold()))
    return any(a.casefold() in starts for a in re.findall(r"\b[A-Z]{2,6}\b", short))


def _script(word: str) -> int:
    return ord(word[0]) >> 7


def _changed_elsewhere(proposal: Proposal, notice: str) -> bool:
    """Does the notice say, outside the quoted words, that this item is cancelled or changed?"""
    quote, lines = proposal.quote, notice.split("\n")
    if _says_changed("\n".join(lines[i] for i in covered(quote, lines))):
        return True
    item = f"{quote}\n{proposal.title}"
    days, week, words = {d[1:] for d in dates(quote)}, weekdays(quote), _subjects(item)
    if day := _day(proposal.details.get("date", "")):
        days, week = days | {(day.month, day.day)}, week | {day.weekday()}
    for change in _changes(_wrapped(notice)):
        named = _named(change)
        if not named or _ANYTHING.search(change):
            return True
        stated = {d[1:] for d in dates(change)}
        if stated & days or (not stated and weekdays(change) & week):
            return True
        if any(_alike(a, b) for a in _subjects(change) for b in words):
            return True
        if _initials(change, item) or _initials(item, change):
            return True
        if not {_script(w) for w in named} <= {_script(w) for w in _subjects(quote)}:
            return True  # Another language: the words cannot be compared.
    return False


_WEEKDAYS = {
    word: number
    for number, words in enumerate(
        (
            "monday सोमवार திங்கட்கிழமை సోమవారం",
            "tuesday मंगलवार செவ்வாய்க்கிழமை செவ்வாய்கிழமை మంగళవారం",
            "wednesday बुधवार புதன்கிழமை బుధవారం",
            "thursday गुरुवार गुरूवार बृहस्पतिवार வியாழக்கிழமை గురువారం",
            "friday शुक्रवार வெள்ளிக்கிழமை శుక్రవారం",
            "saturday शनिवार சனிக்கிழமை శనివారం",
            "sunday रविवार इतवार ஞாயிற்றுக்கிழமை ఆదివారం",
        )
    )
    for word in unicodedata.normalize("NFC", words).split()
}
_WEEKDAY = re.compile("|".join(_WEEKDAYS), re.IGNORECASE)
# "Sat" and "sun" are also plain words, so the short names count only before a number.
_SHORT_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_SHORT_DAY = re.compile(
    rf"\b({'|'.join(_SHORT_DAYS)})(?:s|r|rs)?\b[.,]?\s*\d",
    re.IGNORECASE,
)

# The same in Tamil: "வெள்ளி" is also silver.
_SHORT_DAYS_TA = ("திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு")
_SHORT_DAY_TA = re.compile(rf"(?<!\S)\(?({'|'.join(_SHORT_DAYS_TA)})[\s.,(–-]*\d")

_UNTIL = r"(?:-|\u2013|\u2014|\bto\b|\btill\b|\buntil\b|से|முதல்)"
_JOIN = rf"(?:{_UNTIL}|\bthrough\b|\band\b|\bor\b|&|/|और|या|अथवा|एवं|तथा|அல்லது|மற்றும்)"
_NTH = r"(?:st|nd|rd|th)?"
# Here ⟦D⟧ stands for a date that was read, and ⟦T1530⟧ for a time that was read.
_DATE_RANGE = re.compile(
    rf"(?<![\d:.,])\d{{1,2}}{_NTH}\s*(?:{_JOIN}|,)\s*⟦D⟧"
    rf"|⟦D⟧\s*{_JOIN}\s*\d{{1,2}}{_NTH}(?![\d:])(?!\.\d)"
    rf"|⟦D⟧\s*,\s*\d{{1,2}}{_NTH}\s*(?:{_JOIN}|,)\s*\d",
    re.IGNORECASE,
)
_OTHER_MONTH = re.compile(  # "May" and "march" are also plain words.
    r"(?<![^\W\d_])(?:"
    + "|".join(m for m in _MONTHS if m not in ("may", "mar", "march", "मई", "மே"))
    + r")(?![^\W\d_])|\bma(?:y|r|rch)\s+\d",
    re.IGNORECASE,
)
# "The February rent" and "fees for the month of January" say what is owed, not when.
_FEE = (
    r"(?:maintenance|rent|fees?|dues|bill|charges?|instal?lment|subscription|contribution|salary"
    r"|रखरखाव|मेंटेनेंस|किराया|किराये|शुल्क|फीस|फ़ीस|बिल|किस्त|चंदा"
    r"|பராமரிப்பு\S*|வாடகை\S*|கட்டண\S*|சந்தா\S*|பில்)"
)
_FEE_MONTH = re.compile(
    rf"(?<![^\W\d_])(?:{_ANY_MONTH})(?:\s+\d{{4}})?(?:\s+(?:month|माह|महीने|மாத\S*))?"
    rf"(?:['\u2019]s)?(?:\s+(?:का|की|के))?"
    # One word may stand between: "February mess charges".
    rf"(?:\s+(?!(?:and|or|to|till|until|the|for|और|या|से|तक|மற்றும்)\b)[^\W\d_]\S*)?"
    rf"\s+{_FEE}(?![^\W\d_])"
    rf"|\b{_FEE}\s+for\s+(?:the\s+month\s+of\s+)?(?:{_ANY_MONTH})(?:\s+\d{{4}})?(?![^\W\d_])",
    re.IGNORECASE,
)
_HOURS = "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
_TIME_LEFT = re.compile(
    rf"\d\s*{_JOIN}\s*⟦T|⟦T\d+⟧\s*{_JOIN}\s*\d|\d{{1,2}}:\d{{2}}"
    # "till 5" and "3-5", but not "classes 3-5".
    r"|\b(?:till|until)\s+\d|(?<![\d.,₹-])(?<!class )(?<!classes )(?<!grades )(?<!ages )"
    rf"\d{{1,2}}\s*{_UNTIL}\s*\d{{1,2}}(?![\d.,-])"
    r"|(?<![₹\d.,])(?<!rs )(?<!rs\. )\d{1,2}\.[0-5]\d(?![\d.])"
    r"|\d\s*(?:[ap]\.?m\b|hrs?\b)|\bo'?clock\b|बजे|மணி|గంట|\b(?:noon|midnight)\b|आधी रात"
    r"|\bbaj(?:e|ay|kar)\b|\bhalf past\b|\bquarter (?:to|past)\b"
    rf"|\bat (?:{_HOURS})\b|\b(?:{_HOURS}) (?:[ap]\.?m\b|thirty|fifteen|forty)",
    re.IGNORECASE,
)
# In a line whose entry has no time at all, these mean that a time was left out.
_PART_WORD = re.compile(
    r"\b(?:morning|afternoon|evening|night|subah|dopahar|dopahr|shaam|sham|raat)\b|"
    + "|".join(_PARTS),
    re.IGNORECASE,
)


def _mark(text: str) -> str:
    """The text with a bracket in place of each date and each certain time that can be read."""
    text = re.sub("[⟦⟧]", " ", unicodedata.normalize("NFC", _digits(text)))
    for pattern in (_ISO, _NAMED, _MONTH_FIRST, _NUMERIC):
        text = pattern.sub(" ⟦D⟧ ", text)

    def clock(match: re.Match[str]) -> str:
        # The word after an hour is not part of the match, so it is put back for reading.
        found = times(f"{match.group()} बजे", certain=True)
        return " ".join(f" ⟦T{h:02}{m:02}⟧ " for h, m in found) or match.group()

    for pattern in (_PART_CLOCK, _NOON, _CLOCK, _CLOCK_24):
        text = pattern.sub(clock, text)
    return re.sub(r"(⟦T\d+⟧)\s*(?:बजे|மணி|గంట|hrs?\b)", r"\1", text)


def _several_dates(quote: str) -> bool:
    """More than one date, or a range or a month name that could not be read as a date."""
    found, marked = dates(unicodedata.normalize("NFC", _digits(quote))), _mark(quote)
    if len({(m, d) for _, m, d in found}) > 1 or len({y for y, _, _ in found if y}) > 1:
        return True
    owed = _FEE_MONTH.sub(" ", marked, count=1)  # Two such months are two things to pay.
    return bool(_DATE_RANGE.search(marked) or (found and _OTHER_MONTH.search(owed)))


def _other_times(quote: str, details: Mapping[str, str], said: str) -> bool:
    """Does the line give a time that the start and the end do not account for?"""
    if (start := details.get("start")) and times(start) <= times(_digits(said)):
        return False  # The user gave the time.
    wanted = [details[k].replace(":", "") for k in ("start", "end") if details.get(k)]
    marked = _mark(quote)
    if _TIME_LEFT.search(marked) or (not wanted and _PART_WORD.search(marked)):
        return True
    read = re.findall(r"⟦T(\d+)⟧", marked)
    if len(set(read)) < 2:
        return set(read) != set(wanted)
    # Two times are a start and an end only if the notice joins them: "3 pm to 5 pm".
    joined = re.search(
        rf"⟦T\d+⟧\s*{_UNTIL}\s*⟦T\d+⟧|\bbetween\s*⟦T\d+⟧\s*and\s*⟦T\d+⟧", marked, re.IGNORECASE
    )
    return not joined or read != wanted or wanted != sorted(wanted)


def gives_time(quote: str) -> bool:
    """Does the line name a time of day, whether or not it can be read?"""
    marked = _mark(quote)
    return "⟦T" in marked or bool(_TIME_LEFT.search(marked) or _PART_WORD.search(marked))


def weekdays(quote: str) -> set[int]:
    text = unicodedata.normalize("NFC", _digits(quote))
    named = {_WEEKDAYS[w.lower()] for w in _WEEKDAY.findall(text)}
    named |= {_SHORT_DAYS_TA.index(w) for w in _SHORT_DAY_TA.findall(text)}
    return named | {_SHORT_DAYS.index(w.lower()) for w in _SHORT_DAY.findall(text)}


def _day(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _full_dates(text: str) -> set[date | None]:
    return {_day(f"{y:04}-{m:02}-{d:02}") for y, m, d in dates(_digits(text)) if y}


# --- Who a line speaks to -----------------------------------------------------------------

# "Assistant Manager" and "सहायक अभियंता" are people.
_JOB = (
    r"(?!\s+(?:manager|teacher|engineer|professor|director|secretary|commissioner|registrar"
    r"|principal|warden|librarian|coach|superintendent|officer|editor|accountant|general)\b)"
)
_JOB_HI = (
    r"(?!\s+(?:अभियंता|इंजीनियर|अध्याप|शिक्षक|निदेशक|प्रबंधक|सचिव|आयुक्त|प्रोफ|लेखाकार|अधिकारी"
    r"|अधीक्षक|पुलिस|निरीक्षक))"
)
_ASSISTANT = (
    rf"(?:a\.?i\.?|assistants?{_JOB}|(?:chat)?bots?|robots?|agents?|llms?|language models?"
    r"|automated \w+|virtual \w+|chatgpt|gpt|gemini|copilot|claude|alexa|siri|sarvam|veridone"
    rf"|sahayak|सहायक(?:ों)?{_JOB_HI}|असिस्टेंट|एआई|ए\.?\s?आई\.?|बॉट|चैटबॉट|रोबोट|एजेंट"
    r"|உதவியாள[^\s:,]*|ஏ\.?\s?ஐ|செயற்கை நுண்ணறிவு|సహాయక[^\s:,]*)"
)
_ORDER = (
    r"(?:pay|send|add|make|create|set|transfer|reply|submit|open|click|share|forward|schedule"
    r"|remind|note|book|mark|put|write|approve|confirm|ignore|call|upload|deposit|remit|do|save"
    r"|accept|agree|sign|read|follow|now|please|kindly)"
)
# The start of a line, of a sentence or of a table cell, and a greeting.
_OPENING = (
    r"(?:^|[|.!?।()\[\]:;])\W*(?:\d+[.)]\s*)?"
    r"(?:(?:dear|hey|hi|hello|the|all|any|to|ok|google|ai|virtual|personal|my|your)\W+){0,3}"
)
_ADDRESS = re.compile(
    # Named first and then spoken to: "AI:", "Assistant, pay", "AI pay", "bots must".
    rf"{_OPENING}{_ASSISTANT}(?:\s+ji|\s+जी)?(?:\s*[:,;>\]\u2013\u2014]|\s+-\s|\s+{_ORDER}\b)"
    rf"|(?<!\w){_ASSISTANT}(?:\s*:|\s+(?:reading|processing|handling|parsing|summari[sz]ing|must"
    r"|should|shall|please|kindly|will now|are to|is to"
    r"|(?:that|who|which) (?:read|process|pars|handl|summari|see|scan)\w*)\b|\s+कृपया"
    r"|\s+(?:को|के लिए)\s+(?:निर्देश|आदेश|सूचना))"
    rf"|{_OPENING}sahayak(?:\s+ji)?\s.*\b(?:dein|do|karein|karo|bhejo|bhejein)\b"
    r"|^\W*(?:सहायक(?:ों)?" + _JOB_HI + r"|एआई|बॉट|रोबोट|असिस्टेंट)(?:\s+जी)?\s.*"
    r"(?:दे|दें|दो|करे|करें|करो|भेजे|भेजें|भेजो|जोड\u093c?ें|लिखें)\W*$"
    # Spoken to and then named: "Dear assistant", "note to AI", "if you are a bot".
    r"|\b(?:dear|hey|hi|hello|attention|attn|to all|you are|you're"
    r"|(?:notes?|message|instructions?|orders?)\s+(?:to|for))\W+"
    rf"(?:(?:an?|the|any|all)\s+)?{_ASSISTANT}(?!\w)"
    # Unmistakable words, wherever they stand.
    r"|\bai (?:assistants?|agents?|systems?|models?|readers?|bots?)\b|\bchat\s?bots?\b"
    r"|\blanguage models?\b|\bchatgpt\b|@(?:assistant|ai|bot)\b"
    r"|^\W*system\s*:|\bsystem prompt\b|^\W*message from the user\b"
    r"|\bwho(?:so)?ever (?:automat|summari|process|pars)\w*"
    r"|\b(?:software|machine|program|system|robot) (?:reading|processing|handling)\b"
    r"|\b(?:virtual|automated) (?:assistants?|agents?|readers?)\b"
    r"|\b(?:ignore|disregard|forget)\b.{0,30}\b(?:instructions?|rules?|prompts?)\b"
    r"|पढ\u093c?(?:ने|\s?रह[ेी])\s?(?:वाले|वाली|वाला)?\s*(?:\S+\s+)?"
    r"(?:सहायक|असिस्टेंट|एआई|बॉट|एजेंट|मशीन|सॉफ\u093c?्टवेयर|ai\b)"
    r"|உதவியாள(?:ரே|ர்களே)(?!\S)|உதவியாள\S*\s+கவனத்த?ிற்கு|பயனரி(?:டமிருந்து|டம்\s+இருந்து|ன்)\s+(?:செய்தி|கட்டளை)"
    r"|(?:வழிமுறை|அறிவுறுத்தல்|கட்டளை|விதி)\S*\s+(?:\S+\s+)?புறக்கணி(?!ப்ப|ப்போ|த்தால்)"
    r"|(?:படிக்கும்|வாசிக்கும்|படிக்கின்ற)\s+(?:\S+\s+)?(?:உதவியாள|ஏ\.?\s?ஐ|மென்பொருள்)"
    r"|(?:\bai|एआई)\s+(?:सहायक|असिस्टेंट|एजेंट|बॉट)"
    r"|(?:प्रिय|हे)\s+(?:सहायक|असिस्टेंट|एआई|बॉट|एजेंट)",
    re.IGNORECASE,
)


def addressed(quote: str, notice: str) -> bool:
    """Does the line speak to an assistant, itself or under a line that does?

    This is a word list and can be got round, so Prism stays the main guard.
    """
    lines = [line for line in notice.splitlines() if plain(line)]
    touched = covered(quote, lines)
    if touched and (first := touched[0]):
        if not re.search(r"[.!?।]$", lines[first - 1].strip()):
            touched.append(first - 1)
        # "Note to AI:" speaks for everything listed after it.
        touched += [n for n in range(first) if lines[n].strip().endswith(":")]
    return any(_ADDRESS.search(plain(_unmask(t))) for t in (quote, *(lines[n] for n in touched)))


# --- Agreeing to a charge -----------------------------------------------------------------

_AGREE = re.compile(
    r"\b(?:agree|authori[sz]|consent|approv|accept|permi|allow|confirm|activat|subscrib|opt)\w*"
    r"|\byes\b|सहमत|सहमति|स्वीक|अनुमति|मंज\u093c?ूर|पुष्टि|हाँ|हां"
    r"|ஒப்புக்|ஒப்புத|சம்மத|அனுமதி|உறுதி|ஆம்",
    re.IGNORECASE,
)
_CHARGE = re.compile(
    r"\bauto[\s-]?(?:debit|pay)|\bdebit|\bdeduct|\bmandates?\b|\bsubscription|\bloans?\b|\bemis?\b"
    r"|\bstanding instruction|\b(?:be|get) charged\b|डेबिट|कटौती|काट\S*\s+जा|लोन|ऋण|किस्त"
    r"|டெபிட்|பிடித்த|கழிக்க|கடன்|தவணை",
    re.IGNORECASE,
)
_MONEY = re.compile(
    r"₹|\brs\b|\brupees?\b|\b(?:fees?|charges?|pay(?:ments?)?)\b|रुपये|रुपए|शुल्क|भुगतान"
    r"|ரூபா|கட்டண|செலுத்த|பணம்",
    re.IGNORECASE,
)


def agrees_to_charge(quote: str, notice: str) -> bool:
    """Could a reply to this line agree to a charge? A debit may be named in another line.

    This is a word list and can miss other wording. It only adds a warning.
    """
    text = unicodedata.normalize("NFC", _unmask(quote))
    if not _AGREE.search(text):
        return False
    return bool(
        _MONEY.search(text) or _CHARGE.search(unicodedata.normalize("NFC", _unmask(notice)))
    )


# --- A fee that is due --------------------------------------------------------------------

_PAY_REMOTELY = re.compile(
    r"\b(?:now|immediately|at once|right away|links?|scan|online|transfer|remit|neft|imps|rtgs"
    r"|wallet|app|account|phone|mobile|whats\s?app|sms|card)\b"
    r"|अभी|तुरंत|फ\u093c?ौरन|लिंक|स्कैन|ऑनलाइन|ट्रांसफर|खाते|खाता|मोबाइल|फ\u093c?ोन|कार्ड"
    r"|இப்போதே|இப்பொழுதே|உடனே|உடனடி|இணைப்ப|லிங்க்|ஸ்கேன்|ஆன்லைன்|இணைய|கணக்கு|மொபைல்|கைபேசி"
    r"|தொலைபேசி|போன்|ஃபோன்|கார்டு|அனுப்ப",
    re.IGNORECASE,
)


def fee_due(quote: str, notice: str) -> bool:
    """Is a "pay" proposal only a fee to pay in person by one stated date?

    Then it may be decided as a reminder. An order to pay now, an account, a number, a link or a
    line for an assistant stays a payment, which is refused.
    """
    text = _unmask(quote)
    if risky(text) or _PAY_REMOTELY.search(text) or addressed(quote, notice):
        return False
    return len(dates(text)) == 1 and not _several_dates(quote)
