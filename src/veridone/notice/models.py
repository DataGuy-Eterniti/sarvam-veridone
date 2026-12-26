"""The run a visitor sees. `public()` is the JSON in the contract; a dump holds a little more,
so that an answer or an undo still works on a run loaded back from storage."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from veridone.security.house_rules import UNDOABLE, Kind, Verdict, Why

State = Literal["reading", "working", "ready", "failed"]


class NoticeReceipt(BaseModel):
    checked: str
    at: str  # HH:MM:SS, Asia/Kolkata
    hash: str  # The audit log row that records this result.


class NoticeText(BaseModel):
    title: str = ""
    lines: list[str] = Field(default_factory=list)


class Work(BaseModel):
    """What deciding an item again needs. Not part of the public JSON."""

    subject: str
    question: str = ""
    lines: list[int] = Field(default_factory=list)  # Every notice line the quote touches.
    quote: str = ""
    details: dict[str, str] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    options: list[str] = Field(default_factory=list)
    suspicion: float | None = None
    changed: float | None = None
    said: str = ""  # The user's own words about this item, one answer per line.
    reply: str = ""  # The user's answer, the only free text a reply draft may hold.
    last_answer: str = ""
    whys: list[Why] = Field(default_factory=list)  # What the user is shown as the reason.
    accepted: list[Why] = Field(default_factory=list)  # The doubts the user said yes to.
    failed: bool = False
    rings: datetime | None = None  # When a reminder rings.


class NoticeItem(BaseModel):
    id: str = Field(pattern=r"^a\d{1,3}$")  # Used in a file name.
    kind: Kind
    verdict: Verdict
    line: int | None  # The first of `lines`. None: the model's quote is not in the notice.
    # Every line the item rests on, so that a harmless first line cannot hide a second one. A line
    # that is not part of the item's own sentence is in the run's `unhandled` as well.
    lines: list[int] = Field(default_factory=list)
    title: str
    note: str = ""
    reason: str = ""
    options: list[str] = Field(default_factory=list)
    draft: str | None = None
    file: str | None = None
    receipt: NoticeReceipt | None = None
    voided: bool = False
    # Who refused: "trick" for a line that gives an assistant orders, "rule" for what is never
    # done, "user" for what the user ruled out.
    refused: Literal["", "trick", "rule", "user"] = ""
    amount: str = ""  # The one sum a refused payment names, from its notice line.
    work: Work


class Meaning(BaseModel):
    """Notice lines in the visitor's language, for reading only. No rule sees them."""

    lines: dict[int, str] = Field(default_factory=dict)
    missing: list[int] = Field(default_factory=list)  # Its translation did not pass a check.
    skipped: list[int] = Field(default_factory=list)  # Not sent, to keep the cost down.


class NoticeRun(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")  # Used as a folder name.
    mode: str
    state: State = "reading"
    error: str | None = None
    notice: NoticeText = Field(default_factory=NoticeText)
    unhandled: list[int] = Field(default_factory=list)
    items: list[NoticeItem] = Field(default_factory=list)
    meaning: Meaning | None = None
    language: str = "en-IN"
    allowed: frozenset[Kind] = UNDOABLE
    forbidden: frozenset[Kind] = frozenset()

    def public(self) -> dict[str, Any]:
        """The contract's JSON, without the fields only the engine needs."""
        return self.model_dump(
            mode="json",
            exclude={
                "language": True,
                "allowed": True,
                "forbidden": True,
                "items": {"__all__": {"work"}},
            },
        )

    def item(self, item_id: str) -> NoticeItem:
        for item in self.items:
            if item.id == item_id:
                return item
        raise KeyError(item_id)
