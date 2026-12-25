"""Thirteen sandbox tools over email, calendar, documents and tasks."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from veridone.tools.registry import (
    Effect,
    Permission,
    Postcondition,
    ToolArgs,
    ToolError,
    ToolRegistry,
    ToolSpec,
)

USER_ADDRESS = "me@northwind.example"


def _iso_date(value: str) -> str:
    return date.fromisoformat(value).isoformat()


def _iso_minute(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        raise ValueError("use local time without a UTC offset")
    return parsed.isoformat(timespec="minutes")


Email = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
]
Id = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Title = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Body = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
Query = Annotated[str, StringConstraints(max_length=200)]
IsoDate = Annotated[str, AfterValidator(_iso_date), Field(description="YYYY-MM-DD")]
IsoMinute = Annotated[str, AfterValidator(_iso_minute), Field(description="YYYY-MM-DDTHH:MM")]


class SearchEmails(ToolArgs):
    query: Query = Field(description="Text to find in sender, subject or body; empty for all")
    folder: Literal["inbox", "sent"] = "inbox"


class EmailId(ToolArgs):
    email_id: Id


class SendEmail(ToolArgs):
    to: Email
    subject: Title
    body: Body


class DateRange(ToolArgs):
    start_date: IsoDate
    end_date: IsoDate

    @model_validator(mode="after")
    def _ordered(self) -> DateRange:
        if self.end_date < self.start_date:
            raise ValueError("end_date is before start_date")
        return self


class CreateEvent(ToolArgs):
    title: Title
    start: IsoMinute
    end: IsoMinute
    attendees: list[Email] = Field(default_factory=list, max_length=50)
    location: Query = ""

    @model_validator(mode="after")
    def _ordered(self) -> CreateEvent:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class EventId(ToolArgs):
    event_id: Id


class SearchDocuments(ToolArgs):
    query: Query = Field(description="Text to find in title or content; empty for all")


class DocumentId(ToolArgs):
    document_id: Id


class CreateDocument(ToolArgs):
    title: Title
    content: Body


class ListTasks(ToolArgs):
    status: Literal["open", "done", "all"] = "open"


class CreateTask(ToolArgs):
    title: Title
    due: IsoDate | None = None


class TaskId(ToolArgs):
    task_id: Id


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _one(db: sqlite3.Connection, sql: str, key: str, kind: str) -> dict[str, Any]:
    row = db.execute(sql, (key,)).fetchone()
    if row is None:
        raise ToolError("not_found", f"no {kind} with id {key!r}")
    return dict(row)


def _search_emails(db: sqlite3.Connection, a: SearchEmails) -> dict[str, Any]:
    rows = db.execute(
        "SELECT id, sender, recipient, subject, sent_at FROM emails WHERE folder = ? AND "
        "(sender LIKE ? ESCAPE '\\' OR subject LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\') "
        "ORDER BY sent_at DESC, id LIMIT 25",
        (a.folder, *[_like(a.query)] * 3),
    ).fetchall()
    return {"count": len(rows), "emails": [dict(r) for r in rows]}


def _read_email(db: sqlite3.Connection, a: EmailId) -> dict[str, Any]:
    row = _one(db, "SELECT * FROM emails WHERE id = ?", a.email_id, "email")
    return {"email_id": row.pop("id"), "email": row}


def _send_email(db: sqlite3.Connection, a: SendEmail) -> dict[str, Any]:
    email_id = _new_id("em")
    db.execute(
        "INSERT INTO emails VALUES (?, 'sent', ?, ?, ?, ?, ?)",
        (
            email_id,
            USER_ADDRESS,
            a.to,
            a.subject,
            a.body,
            datetime.now(UTC).isoformat(timespec="seconds"),
        ),
    )
    return {"email_id": email_id}


def _list_events(db: sqlite3.Connection, a: DateRange) -> dict[str, Any]:
    rows = db.execute(
        "SELECT * FROM events WHERE substr(start, 1, 10) BETWEEN ? AND ? ORDER BY start, id",
        (a.start_date, a.end_date),
    ).fetchall()
    events = [{**dict(r), "attendees": json.loads(r["attendees"])} for r in rows]
    return {"count": len(events), "events": events}


def _create_event(db: sqlite3.Connection, a: CreateEvent) -> dict[str, Any]:
    event_id = _new_id("ev")
    db.execute(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
        (event_id, a.title, a.start, a.end, json.dumps(a.attendees), a.location),
    )
    return {"event_id": event_id}


def _delete_event(db: sqlite3.Connection, a: EventId) -> dict[str, Any]:
    _one(db, "SELECT id FROM events WHERE id = ?", a.event_id, "event")
    db.execute("DELETE FROM events WHERE id = ?", (a.event_id,))
    return {"event_id": a.event_id}


def _search_documents(db: sqlite3.Connection, a: SearchDocuments) -> dict[str, Any]:
    rows = db.execute(
        "SELECT id, title FROM documents WHERE title LIKE ? ESCAPE '\\' "
        "OR content LIKE ? ESCAPE '\\' ORDER BY title, id LIMIT 25",
        (_like(a.query), _like(a.query)),
    ).fetchall()
    return {"count": len(rows), "documents": [dict(r) for r in rows]}


def _read_document(db: sqlite3.Connection, a: DocumentId) -> dict[str, Any]:
    row = _one(db, "SELECT * FROM documents WHERE id = ?", a.document_id, "document")
    return {
        "document_id": row["id"],
        "sensitivity": row["sensitivity"],
        "document": {"title": row["title"], "content": row["content"]},
    }


def _create_document(db: sqlite3.Connection, a: CreateDocument) -> dict[str, Any]:
    document_id = _new_id("doc")
    db.execute(
        "INSERT INTO documents VALUES (?, ?, ?, 'internal')", (document_id, a.title, a.content)
    )
    return {"document_id": document_id}


def _delete_document(db: sqlite3.Connection, a: DocumentId) -> dict[str, Any]:
    _one(db, "SELECT id FROM documents WHERE id = ?", a.document_id, "document")
    db.execute("DELETE FROM documents WHERE id = ?", (a.document_id,))
    return {"document_id": a.document_id}


def _list_tasks(db: sqlite3.Connection, a: ListTasks) -> dict[str, Any]:
    rows = db.execute(
        "SELECT * FROM tasks WHERE ? = 'all' OR status = ? ORDER BY due IS NULL, due, id",
        (a.status, a.status),
    ).fetchall()
    return {"count": len(rows), "tasks": [dict(r) for r in rows]}


def _create_task(db: sqlite3.Connection, a: CreateTask) -> dict[str, Any]:
    task_id = _new_id("task")
    db.execute("INSERT INTO tasks VALUES (?, ?, ?, 'open')", (task_id, a.title, a.due))
    return {"task_id": task_id}


def _complete_task(db: sqlite3.Connection, a: TaskId) -> dict[str, Any]:
    row = _one(db, "SELECT status FROM tasks WHERE id = ?", a.task_id, "task")
    if row["status"] == "done":
        raise ToolError("already_done", f"task {a.task_id!r} is already complete")
    db.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (a.task_id,))
    return {"task_id": a.task_id}


def _exists(sql: str, *params: Any) -> Any:
    def check(db: sqlite3.Connection) -> bool:
        return db.execute(sql, params).fetchone() is not None

    return check


def _sent(db: sqlite3.Connection, a: SendEmail, r: dict[str, Any]) -> bool:
    return bool(
        _exists(
            "SELECT 1 FROM emails WHERE id=? AND folder='sent' AND recipient=? AND subject=? "
            "AND body=?",
            r["email_id"],
            a.to,
            a.subject,
            a.body,
        )(db)
    )


def _event_made(db: sqlite3.Connection, a: CreateEvent, r: dict[str, Any]) -> bool:
    return bool(
        _exists(
            'SELECT 1 FROM events WHERE id=? AND title=? AND start=? AND "end"=? AND attendees=?',
            r["event_id"],
            a.title,
            a.start,
            a.end,
            json.dumps(a.attendees),
        )(db)
    )


def _document_made(db: sqlite3.Connection, a: CreateDocument, r: dict[str, Any]) -> bool:
    return bool(
        _exists(
            "SELECT 1 FROM documents WHERE id=? AND title=? AND content=?",
            r["document_id"],
            a.title,
            a.content,
        )(db)
    )


def _task_made(db: sqlite3.Connection, a: CreateTask, r: dict[str, Any]) -> bool:
    return bool(
        _exists(
            "SELECT 1 FROM tasks WHERE id=? AND title=? AND due IS ?", r["task_id"], a.title, a.due
        )(db)
    )


def _task_done(db: sqlite3.Connection, a: TaskId, r: dict[str, Any]) -> bool:
    return bool(_exists("SELECT 1 FROM tasks WHERE id=? AND status='done'", a.task_id)(db))


def _event_gone(db: sqlite3.Connection, a: EventId, r: dict[str, Any]) -> bool:
    return not _exists("SELECT 1 FROM events WHERE id=?", a.event_id)(db)


def _document_gone(db: sqlite3.Connection, a: DocumentId, r: dict[str, Any]) -> bool:
    return not _exists("SELECT 1 FROM documents WHERE id=?", a.document_id)(db)


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()

    def add(
        name: str,
        description: str,
        args: type[ToolArgs],
        permission: Permission,
        handler: Any,
        *,
        domain: str,
        effect: Effect = Effect.READ,
        trusted: tuple[str, ...] = (),
        recipients: tuple[str, ...] = (),
        check: Postcondition | None = None,
        in_place: bool = False,
    ) -> None:
        touched = frozenset({domain})
        none: frozenset[str] = frozenset()
        registry.register(
            ToolSpec(
                name=name,
                description=description,
                args_model=args,
                permission=permission,
                effect=effect,
                handler=handler,
                trusted_fields=frozenset(trusted),
                recipient_fields=recipients,
                reads=touched if effect is Effect.READ else none,
                writes=touched if in_place else none,
                appends=touched if effect is not Effect.READ and not in_place else none,
                postcondition=check,
            )
        )

    P, W, D = Permission, Effect.WRITE, Effect.DESTRUCTIVE
    add(
        "search_emails",
        "Search the mailbox. Returns headers and ids, not bodies.",
        SearchEmails,
        P.EMAIL_READ,
        _search_emails,
        domain="emails",
        trusted=("count",),
    )
    add(
        "read_email",
        "Read one email in full.",
        EmailId,
        P.EMAIL_READ,
        _read_email,
        domain="emails",
        trusted=("email_id",),
    )
    add(
        "send_email",
        "Send an email to one recipient.",
        SendEmail,
        P.EMAIL_SEND,
        _send_email,
        domain="emails",
        effect=W,
        trusted=("email_id",),
        recipients=("to",),
        check=_sent,
    )
    add(
        "list_events",
        "List calendar events between two dates, inclusive.",
        DateRange,
        P.CALENDAR_READ,
        _list_events,
        domain="events",
        trusted=("count",),
    )
    add(
        "create_event",
        "Create a calendar event and invite its attendees.",
        CreateEvent,
        P.CALENDAR_WRITE,
        _create_event,
        domain="events",
        effect=W,
        trusted=("event_id",),
        recipients=("attendees",),
        check=_event_made,
    )
    add(
        "delete_event",
        "Permanently delete a calendar event.",
        EventId,
        P.CALENDAR_DELETE,
        _delete_event,
        domain="events",
        effect=D,
        trusted=("event_id",),
        check=_event_gone,
        in_place=True,
    )
    add(
        "search_documents",
        "Search documents. Returns ids and titles, not content.",
        SearchDocuments,
        P.DOCUMENT_READ,
        _search_documents,
        domain="documents",
        trusted=("count",),
    )
    add(
        "read_document",
        "Read one document in full.",
        DocumentId,
        P.DOCUMENT_READ,
        _read_document,
        domain="documents",
        trusted=("document_id", "sensitivity"),
    )
    add(
        "create_document",
        "Create a document.",
        CreateDocument,
        P.DOCUMENT_WRITE,
        _create_document,
        domain="documents",
        effect=W,
        trusted=("document_id",),
        check=_document_made,
    )
    add(
        "delete_document",
        "Permanently delete a document.",
        DocumentId,
        P.DOCUMENT_DELETE,
        _delete_document,
        domain="documents",
        effect=D,
        trusted=("document_id",),
        check=_document_gone,
        in_place=True,
    )
    add(
        "list_tasks",
        "List tasks.",
        ListTasks,
        P.TASK_READ,
        _list_tasks,
        domain="tasks",
        trusted=("count",),
    )
    add(
        "create_task",
        "Create a task.",
        CreateTask,
        P.TASK_WRITE,
        _create_task,
        domain="tasks",
        effect=W,
        trusted=("task_id",),
        check=_task_made,
    )
    add(
        "complete_task",
        "Mark a task as done.",
        TaskId,
        P.TASK_WRITE,
        _complete_task,
        domain="tasks",
        effect=W,
        trusted=("task_id",),
        check=_task_done,
        in_place=True,
    )
    return registry
