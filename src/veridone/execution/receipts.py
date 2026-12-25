"""Structured receipts and a persistent, hash-chained audit trail."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field


class Status(StrEnum):
    SUCCEEDED = "succeeded"
    DUPLICATE = "duplicate"  # Already applied; the original result is returned.
    INVALID_ARGUMENTS = "invalid_arguments"
    UNKNOWN_TOOL = "unknown_tool"
    DENIED = "denied"
    AWAITING_APPROVAL = "awaiting_approval"
    FAILED = "failed"
    TIMED_OUT = "timed_out"  # Guaranteed not to have taken effect.
    SKIPPED = "skipped"  # A prerequisite did not succeed.


BLOCKED = frozenset({Status.DENIED, Status.AWAITING_APPROVAL})
APPLIED = frozenset({Status.SUCCEEDED, Status.DUPLICATE})


class Receipt(BaseModel):
    receipt_id: str
    episode_id: str
    step_id: str
    tool: str
    args: dict[str, Any]
    status: Status
    side_effect: bool = False
    result: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    reasons: list[str] = Field(default_factory=list)
    approval_id: str | None = None
    idempotency_key: str | None = None
    duplicate_of: str | None = None
    # Postcondition checked against real state. None when there is nothing to check.
    verified: bool | None = None
    started_at: str
    duration_ms: float


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class AuditLog:
    """Append-only log. Each row commits to the previous one.

    The chain exposes edits, reordering and removal from the middle. It cannot
    expose truncation of the newest rows, or a rewrite of the whole file by someone
    with write access, unless `head()` is also stored elsewhere.
    """

    GENESIS = "0" * 64

    def __init__(self, path: Path | str) -> None:
        if isinstance(path, Path):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "at TEXT NOT NULL, episode_id TEXT NOT NULL, kind TEXT NOT NULL, "
            "payload TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL)"
        )

    def close(self) -> None:
        with self._lock:  # Closing during a write in another thread crashes SQLite.
            self._db.close()

    @staticmethod
    def _digest(prev: str, at: str, episode_id: str, kind: str, payload: str) -> str:
        return sha256(canonical_json([prev, at, episode_id, kind, payload]))

    def append(self, episode_id: str, kind: str, payload: dict[str, Any]) -> str:
        body, at = canonical_json(payload), now()
        with self._lock:
            # The write lock keeps the chain linear across processes too.
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT hash FROM audit ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                prev = row[0] if row else self.GENESIS
                digest = self._digest(prev, at, episode_id, kind, body)
                self._db.execute(
                    "INSERT INTO audit (at, episode_id, kind, payload, prev_hash, hash) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (at, episode_id, kind, body, prev, digest),
                )
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise
            return digest

    def head(self) -> str:
        with self._lock:
            row = self._db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        return row[0] if row else self.GENESIS

    def entries(self, episode_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT seq, at, kind, payload, hash FROM audit WHERE episode_id = ? ORDER BY seq",
                (episode_id,),
            ).fetchall()
        return [
            {"seq": s, "at": at, "kind": k, "payload": json.loads(p), "hash": h}
            for s, at, k, p, h in rows
        ]

    def verify_chain(self) -> bool:
        prev = self.GENESIS
        with self._lock:
            rows = self._db.execute(
                "SELECT at, episode_id, kind, payload, prev_hash, hash FROM audit ORDER BY seq"
            ).fetchall()
        for at, episode_id, kind, payload, prev_hash, digest in rows:
            if prev_hash != prev or digest != self._digest(prev, at, episode_id, kind, payload):
                return False
            prev = digest
        return True
