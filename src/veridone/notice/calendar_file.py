"""Writes one RFC 5545 event and reads it back.

Only what VERIDONE writes has to be read, so the reader is strict: anything else is an error.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Kolkata")
_EVENING, _MORNING = time(19, 0), time(8, 0)

# India has had one offset and no daylight saving since 1945.
_TIMEZONE = (
    "BEGIN:VTIMEZONE",
    "TZID:Asia/Kolkata",
    "BEGIN:STANDARD",
    "DTSTART:19700101T000000",
    "TZOFFSETFROM:+0530",
    "TZOFFSETTO:+0530",
    "TZNAME:IST",
    "END:STANDARD",
    "END:VTIMEZONE",
)


@dataclass(frozen=True)
class Entry:
    uid: str
    title: str
    start: datetime | date  # A plain date is an all-day entry.
    alarm: datetime
    end: datetime | None = None
    place: str = ""
    description: str = ""


def evening_before(day: date) -> datetime:
    return datetime.combine(day - timedelta(days=1), _EVENING, ZONE)


def morning_of(day: date) -> datetime:
    return datetime.combine(day, _MORNING, ZONE)


def write(entry: Entry, stamp: datetime) -> bytes:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//VERIDONE//Notice//EN",
        "CALSCALE:GREGORIAN",
        *_TIMEZONE,
        "BEGIN:VEVENT",
        f"UID:{_escape(entry.uid)}",
        f"DTSTAMP:{stamp.astimezone(UTC):%Y%m%dT%H%M%SZ}",
    ]
    if isinstance(entry.start, datetime):
        lines.append(f"DTSTART;TZID=Asia/Kolkata:{_local(entry.start)}")
        if entry.end:
            lines.append(f"DTEND;TZID=Asia/Kolkata:{_local(entry.end)}")
    else:
        lines.append(f"DTSTART;VALUE=DATE:{entry.start:%Y%m%d}")
        lines.append(f"DTEND;VALUE=DATE:{entry.start + timedelta(days=1):%Y%m%d}")
    lines.append(f"SUMMARY:{_escape(entry.title)}")
    if entry.place:
        lines.append(f"LOCATION:{_escape(entry.place)}")
    if entry.description:
        lines.append(f"DESCRIPTION:{_escape(entry.description)}")
    lines += [
        "BEGIN:VALARM",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_escape(entry.title)}",
        f"TRIGGER:{_duration(entry.alarm - _begin(entry.start))}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "".join(_fold(line) + "\r\n" for line in lines).encode()


def read(content: bytes) -> Entry:
    """Read a saved entry. Raises ValueError if it is not one valid event with one alarm."""
    text = content.decode("utf-8")
    if not text.endswith("\r\n") or re.search(r"(?<!\r)\n|\r(?!\n)", text):
        raise ValueError("lines must end with CRLF")
    if any(len(line.encode()) > 75 for line in text.split("\r\n")):
        raise ValueError("a line is longer than 75 bytes")
    stack: list[str] = []
    seen: list[str] = []
    fields: dict[str, dict[str, tuple[str, str]]] = {}
    for line in re.sub(r"\r\n[ \t]", "", text).split("\r\n")[:-1]:
        head, colon, value = line.partition(":")
        name, _, parameters = head.partition(";")
        if not colon or not re.fullmatch(r"[A-Z-]+", name):
            raise ValueError("not a property")
        if name == "BEGIN":
            stack.append(value)
            seen.append(value)
            fields[value] = {}
        elif name == "END":
            if not stack or stack.pop() != value:
                raise ValueError("components do not nest")
        else:
            if not stack or name in fields[stack[-1]]:
                raise ValueError("a property is repeated or outside a component")
            fields[stack[-1]][name] = (parameters, value)
    if stack or seen != ["VCALENDAR", "VTIMEZONE", "STANDARD", "VEVENT", "VALARM"]:
        raise ValueError("expected one event with one alarm")
    event, alarm = fields["VEVENT"], fields["VALARM"]
    try:
        if fields["VCALENDAR"]["VERSION"][1] != "2.0" or alarm["ACTION"][1] != "DISPLAY":
            raise ValueError("unexpected version or alarm")
        datetime.strptime(event["DTSTAMP"][1], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
        start = _moment(event["DTSTART"])
        end = _moment(event["DTEND"]) if "DTEND" in event else None
        return Entry(
            uid=_unescape(event["UID"][1]),
            title=_unescape(event["SUMMARY"][1]),
            start=start,
            alarm=_begin(start) + _read_duration(alarm["TRIGGER"][1]),
            end=end if isinstance(end, datetime) else None,
            place=_unescape(event["LOCATION"][1]) if "LOCATION" in event else "",
            description=_unescape(event["DESCRIPTION"][1]) if "DESCRIPTION" in event else "",
        )
    except KeyError as exc:
        raise ValueError(f"{exc} is missing") from None


def join(files: list[bytes]) -> bytes:
    """One file with the entry of each saved file. Raises ValueError unless every entry can be
    read back from it unchanged."""
    first, last = b"BEGIN:VEVENT\r\n", b"END:VEVENT\r\n"
    if not files:
        raise ValueError("no entries")
    head, _, rest = files[0].partition(first)
    tail = rest.partition(last)[2]
    events = [first + f.partition(first)[2].partition(last)[0] + last for f in files]
    whole = head + b"".join(events) + tail
    back = [first + part for part in whole.partition(first)[2].split(first)]
    back[-1] = back[-1].removesuffix(tail)
    if [read(head + event + tail) for event in back] != [read(f) for f in files]:
        raise ValueError("the joined file differs")
    return whole


def one_line(text: str) -> str:
    """Drop control and invisible formatting characters, which can disguise text.

    The two joiners stay: Indian scripts need them.
    """
    kept = (
        c if c in "\u200c\u200d" or unicodedata.category(c) not in {"Cc", "Cf", "Zl", "Zp"} else " "
        for c in text
    )
    return " ".join("".join(kept).split())


def _begin(start: datetime | date) -> datetime:
    return start if isinstance(start, datetime) else datetime.combine(start, time(), ZONE)


def _local(moment: datetime) -> str:
    return f"{moment.astimezone(ZONE):%Y%m%dT%H%M%S}"


def _moment(field: tuple[str, str]) -> datetime | date:
    parameters, value = field
    if parameters == "VALUE=DATE":
        return datetime.strptime(value, "%Y%m%d").replace(tzinfo=ZONE).date()
    if parameters == "TZID=Asia/Kolkata":
        return datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=ZONE)
    raise ValueError("unexpected kind of date")


def _duration(gap: timedelta) -> str:
    minutes = int(gap.total_seconds() // 60)
    return f"{'-' if minutes < 0 else ''}PT{abs(minutes)}M"


def _read_duration(text: str) -> timedelta:
    if not (match := re.fullmatch(r"(-?)PT(\d{1,6})M", text)):
        raise ValueError("unexpected alarm time")
    return timedelta(minutes=int(match[2]) * (-1 if match[1] else 1))


def _escape(text: str) -> str:
    # `one_line` leaves no line break, so text can never start a new property.
    return re.sub(r"([\\;,])", r"\\\1", one_line(text))


def _unescape(text: str) -> str:
    if re.search(r"(?<!\\)(?:\\\\)*[;,]|(?<!\\)(?:\\\\)*\\[^\\;,]", text):
        raise ValueError("text is not escaped")
    return re.sub(r"\\([\\;,])", r"\1", text)


def _fold(line: str) -> str:
    """At most 75 bytes a line, never cutting a character in two."""
    parts, size = [""], 0
    for char in line:
        width = len(char.encode())
        if size + width > 75:
            parts.append(" ")
            size = 1
        parts[-1] += char
        size += width
    return "\r\n".join(parts)
