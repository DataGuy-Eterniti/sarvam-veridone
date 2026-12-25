from datetime import date, datetime, timedelta

import pytest

from veridone.notice.calendar_file import ZONE, Entry, evening_before, one_line, read, write

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=ZONE)
DAY = date(2027, 1, 8)


def entry(**changes):
    base = {"uid": "u@veridone", "title": "Rehearsal", "alarm": evening_before(DAY)}
    return Entry(**{**base, "start": datetime(2027, 1, 8, 15, 30, tzinfo=ZONE), **changes})


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"end": datetime(2027, 1, 8, 17, 0, tzinfo=ZONE), "place": "Main Hall; Block A, Floor 1"},
        {"start": DAY},
        {"title": "वार्षिक आम सभा और बैठक " * 12 + "अंत"},
        {"title": r"a\nb\\ ; , \, \;", "description": "x\\"},
        {"start": evening_before(DAY)},
    ],
)
def test_what_is_written_is_read_back(changes):
    assert read(write(entry(**changes), NOW)) == entry(**changes)


def test_the_file_follows_the_rules_of_the_format():
    raw = write(entry(title="स" * 80), NOW)
    text = raw.decode()
    assert text.count("\n") == text.count("\r\n")
    assert max(len(line) for line in raw.split(b"\r\n")) <= 75
    assert "DTSTART;TZID=Asia/Kolkata:20270108T153000\r\n" in text
    assert "DTSTAMP:20261225T063000Z\r\n" in text
    assert "TRIGGER:-PT1230M\r\n" in text  # 19:00 the evening before
    assert "BEGIN:VTIMEZONE\r\n" in text


def test_text_cannot_add_a_property():
    evil = "Trip\r\nATTENDEE:mailto:x@y.example\nEND:VEVENT\u2028URL:http://x.example\u202e"
    back = read(write(entry(title=one_line(evil), place=evil), NOW))
    assert "\n" not in back.title
    assert b"\r\nATTENDEE" not in write(entry(title=evil), NOW)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"\r\n", b"\n"),
        (b"END:VALARM\r\n", b""),
        (b"UID:u@veridone\r\n", b""),
        (b"SUMMARY:Rehearsal", b"SUMMARY:Rehearsal, two"),
        (b"SUMMARY:Rehearsal", b"SUMMARY:A\r\nSUMMARY:B"),
        (b"T153000", b"T993000"),
        (b";TZID=Asia/Kolkata", b""),
    ],
)
def test_a_damaged_file_is_not_accepted(old, new):
    with pytest.raises(ValueError):
        read(write(entry(), NOW).replace(old, new))


def test_the_evening_before():
    assert evening_before(date(2027, 1, 1)) == datetime(2026, 12, 31, 19, 0, tzinfo=ZONE)
    assert evening_before(DAY).utcoffset() == timedelta(hours=5, minutes=30)
