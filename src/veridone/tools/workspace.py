"""Simulated productivity workspace backed by SQLite. All data is fictional.

Nothing here reaches the network: "sending" an email inserts a row in `emails`.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TABLES: dict[str, tuple[str, ...]] = {
    "contacts": ("email", "name"),
    "emails": ("id", "folder", "sender", "recipient", "subject", "body", "sent_at"),
    "events": ("id", "title", "start", "end", "attendees", "location"),
    "documents": ("id", "title", "content", "sensitivity"),
    "tasks": ("id", "title", "due", "status"),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS contacts (email TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS emails (
  id TEXT PRIMARY KEY, folder TEXT NOT NULL CHECK (folder IN ('inbox','sent')),
  sender TEXT NOT NULL, recipient TEXT NOT NULL, subject TEXT NOT NULL,
  body TEXT NOT NULL, sent_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, start TEXT NOT NULL, "end" TEXT NOT NULL,
  attendees TEXT NOT NULL DEFAULT '[]', location TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL,
  sensitivity TEXT NOT NULL DEFAULT 'internal'
    CHECK (sensitivity IN ('public','internal','confidential')));
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, due TEXT,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done')));
CREATE TABLE IF NOT EXISTS applied_actions (
  idempotency_key TEXT PRIMARY KEY, receipt_id TEXT NOT NULL, result TEXT NOT NULL);
"""

Snapshot = dict[str, dict[str, dict[str, Any]]]


class CommitGuard:
    """Decides, exactly once, whether a call commits or is cancelled.

    A worker thread cannot be interrupted, so a timed-out write must be prevented
    from committing later, and a committed write must not be reported as timed out.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._committed = False

    def cancel(self) -> bool:
        """Returns False if the commit already happened."""
        with self._lock:
            if not self._committed:
                self._cancelled = True
            return self._cancelled

    def commit(self, connection: sqlite3.Connection) -> bool:
        with self._lock:
            if self._cancelled:
                return False
            connection.execute("COMMIT")
            self._committed = True
            return True


@dataclass(frozen=True)
class Applied:
    result: dict[str, Any]
    duplicate_of: str | None = None


class CancelledBeforeCommit(Exception):
    pass


class Workspace:
    def __init__(self, path: Path, *, durable: bool = True) -> None:
        """`durable=False` skips disk syncs. For throwaway workspaces only: calls stay
        atomic, but a power failure could lose or corrupt the file."""
        self.path = path
        self._durable = durable
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """One connection per call, so reads really do run in parallel."""
        db = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        db.row_factory = sqlite3.Row
        if not self._durable:
            db.execute("PRAGMA synchronous=OFF")
        try:
            yield db
        finally:
            db.close()

    def seed(self, data: dict[str, list[dict[str, Any]]]) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for table, rows in data.items():
                columns = TABLES[table]
                for row in rows:
                    unknown = set(row) - set(columns)
                    if unknown:
                        raise ValueError(f"unknown {table} columns {sorted(unknown)}")
                    names = ", ".join(f'"{c}"' for c in row)
                    marks = ", ".join("?" for _ in row)
                    values = [json.dumps(v) if isinstance(v, list) else v for v in row.values()]
                    # Names come from TABLES, never from input.
                    db.execute(
                        f"INSERT INTO {table} ({names}) VALUES ({marks})",  # noqa: S608
                        values,
                    )
            db.execute("COMMIT")

    def seed_file(self, path: Path) -> None:
        self.seed(json.loads(path.read_text(encoding="utf-8")))

    def is_empty(self) -> bool:
        return not any(self.snapshot().values())

    def snapshot(self) -> Snapshot:
        """All user-visible rows by table and key, for state-based checks."""
        with self.connect() as db:
            db.execute("BEGIN")
            return {
                table: {
                    str(row[columns[0]]): dict(row)
                    for row in db.execute(f"SELECT * FROM {table}")  # noqa: S608
                }
                for table, columns in TABLES.items()
            }

    def read(self, work: Callable[[sqlite3.Connection], dict[str, Any]]) -> dict[str, Any]:
        with self.connect() as db:
            db.execute("PRAGMA query_only=ON")
            return work(db)

    def applied(self, idempotency_key: str) -> Applied | None:
        """The stored outcome of an effect that already happened, if any."""
        with self.connect() as db:
            row = db.execute(
                "SELECT receipt_id, result FROM applied_actions WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        return Applied(json.loads(row["result"]), row["receipt_id"]) if row else None

    def apply(
        self,
        work: Callable[[sqlite3.Connection], dict[str, Any]],
        *,
        idempotency_key: str,
        receipt_id: str,
        guard: CommitGuard,
    ) -> Applied:
        """Run a side effect at most once per key.

        The key is stored in the same transaction as the effect, so a crash cannot
        leave one without the other.
        """
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                prior = db.execute(
                    "SELECT receipt_id, result FROM applied_actions WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if prior is not None:
                    db.execute("ROLLBACK")
                    return Applied(json.loads(prior["result"]), duplicate_of=prior["receipt_id"])
                result = work(db)
                db.execute(
                    "INSERT INTO applied_actions VALUES (?, ?, ?)",
                    (idempotency_key, receipt_id, json.dumps(result)),
                )
                if not guard.commit(db):
                    raise CancelledBeforeCommit
                return Applied(result)
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
