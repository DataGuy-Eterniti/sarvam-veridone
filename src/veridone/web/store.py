"""Visitors, their runs, and what the site has spent. One SQLite file, safe across processes."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from veridone.web.errors import SAMPLES, WebError

INDIA = ZoneInfo("Asia/Kolkata")
_USES_KEPT_S = 48 * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, seen_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, session TEXT NOT NULL, sample TEXT, language TEXT NOT NULL,
    created_at REAL NOT NULL, document TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS uses (
    id TEXT PRIMARY KEY, session TEXT NOT NULL, address TEXT NOT NULL, kind TEXT NOT NULL,
    day TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS uses_by_day ON uses (day, kind);
CREATE TABLE IF NOT EXISTS spending (
    id TEXT PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL, inr REAL NOT NULL,
    settled INTEGER NOT NULL);
"""


@dataclass(frozen=True)
class Limits:
    """The most of one kind of use per day, and the money limits that go with it."""

    per_visitor: int
    per_address: int
    daily_inr: float
    total_inr: float


@dataclass(frozen=True)
class StoredRun:
    id: str
    sample: str | None
    language: str
    document: str


class Store:
    def __init__(
        self, path: Path, *, keep_s: float = 24 * 3600, clock: Callable[[], float] = time.time
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.keep_s = keep_s
        self.clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.execute("PRAGMA secure_delete = ON")  # Deleted notices leave no bytes behind.
        self._db.executescript(_SCHEMA)
        self._db.execute("INSERT OR IGNORE INTO meta VALUES ('salt', ?)", (secrets.token_hex(16),))
        self._salt: str = self._db.execute("SELECT value FROM meta").fetchone()[0]

    def close(self) -> None:
        with self._lock:  # Closing during a write in another thread crashes SQLite.
            self._db.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One writer at a time, across threads and processes."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _digest(self, value: str) -> str:
        return hashlib.sha256(f"{self._salt}:{value}".encode()).hexdigest()

    def day(self) -> str:
        return datetime.fromtimestamp(self.clock(), INDIA).date().isoformat()

    # --- Visitors: only digests of cookies and addresses are kept ------------------------------

    def session(self, token: str) -> str | None:
        """The visitor a cookie belongs to. Tokens this server did not issue are not accepted."""
        digest = self._digest(token)
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM sessions WHERE id = ? AND seen_at > ?",
                (digest, self.clock() - self.keep_s),
            ).fetchone()
        return digest if row else None

    def open_session(self, token: str) -> str:
        """Start a session or extend it, so that it outlives every run it owns."""
        digest = self._digest(token)
        with self._write() as db:
            db.execute(
                "INSERT INTO sessions VALUES (?, ?) "
                "ON CONFLICT (id) DO UPDATE SET seen_at = excluded.seen_at",
                (digest, self.clock()),
            )
        return digest

    # --- Limits and money ----------------------------------------------------------------------

    def reserve(
        self, *, session: str, address: str, kind: str, hold_inr: float, limits: Limits
    ) -> str:
        """Count one use and hold its highest cost, or raise. Checked and written in one
        transaction, so requests arriving together cannot pass a limit together."""
        use, day, address = secrets.token_hex(16), self.day(), self._digest(address)
        with self._write() as db:
            mine, near = db.execute(
                "SELECT COALESCE(SUM(session = ?), 0), COALESCE(SUM(address = ?), 0) "
                "FROM uses WHERE day = ? AND kind = ?",
                (session, address, day, kind),
            ).fetchone()
            if mine >= limits.per_visitor:
                raise WebError(
                    "limit_visitor",
                    f"You have used your {limits.per_visitor} for today. "
                    f"Please come back tomorrow. {SAMPLES}",
                    429,
                )
            if near >= limits.per_address:
                raise WebError(
                    "limit_visitor",
                    "Your network has used its share for today. Please come back tomorrow, or "
                    f"try another connection. {SAMPLES}",
                    429,
                )
            if hold_inr > 0:
                today, total, held = db.execute(
                    "SELECT COALESCE(SUM(CASE WHEN day = ? THEN inr END), 0), "
                    "COALESCE(SUM(inr), 0), "
                    "COALESCE(SUM(CASE WHEN settled = 0 THEN inr END), 0) FROM spending",
                    (day,),
                ).fetchone()
                over = max(today - limits.daily_inr, total - limits.total_inr) + hold_inr
                if 0 < over <= held:  # Other visitors' open holds are in the way, for seconds.
                    raise WebError(
                        "crowded",
                        "Several people are using this right now. Please try again in a minute.",
                        503,
                    )
                if over > 0:
                    raise WebError(
                        "limit_site",
                        "This free site has reached its spending limit for now. "
                        f"Please come back tomorrow. {SAMPLES}",
                        429,
                    )
                db.execute(
                    "INSERT INTO spending VALUES (?, ?, ?, ?, 0)", (use, day, kind, hold_inr)
                )
            db.execute(
                "INSERT INTO uses VALUES (?, ?, ?, ?, ?, ?)",
                (use, session, address, kind, day, self.clock()),
            )
        return use

    def settle(self, use: str, cost_inr: float, *, give_back: bool = False) -> None:
        """Replace a hold with the real cost. `give_back`: do not count it for the visitor."""
        with self._write() as db:
            db.execute("UPDATE spending SET inr = ?, settled = 1 WHERE id = ?", (cost_inr, use))
            if give_back:
                db.execute("DELETE FROM uses WHERE id = ?", (use,))

    def close_holds(self) -> None:
        """After a restart nothing is running: what was held then counts as spent."""
        with self._write() as db:
            db.execute("UPDATE spending SET settled = 1")

    def used(self, session: str, kind: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM uses WHERE session = ? AND kind = ? AND day = ?",
                (session, kind, self.day()),
            ).fetchone()
        return int(row[0])

    def spent(self, day: str | None = None, *, held: bool = True) -> float:
        """Settled costs, for one day or since the database was made, and the open holds."""
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(SUM(inr), 0) FROM spending "
                "WHERE (day = ? OR ? IS NULL) AND (settled = 1 OR ?)",
                (day, day, held),
            ).fetchone()
        return float(row[0])

    # --- Runs ------------------------------------------------------------------------------------

    def add_run(
        self, run_id: str, *, session: str, sample: str | None, language: str, document: str
    ) -> None:
        with self._write() as db:
            db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, session, sample, language, self.clock(), document),
            )

    def save_run(self, run_id: str, document: str) -> None:
        """Does nothing for a run that has been deleted meanwhile."""
        with self._write() as db:
            db.execute("UPDATE runs SET document = ? WHERE id = ?", (document, run_id))

    def run(self, run_id: str, session: str) -> StoredRun | None:
        """A run, but only for the visitor who owns it and only until it expires."""
        with self._lock:
            row = self._db.execute(
                "SELECT id, sample, language, document FROM runs "
                "WHERE id = ? AND session = ? AND created_at > ?",
                (run_id, session, self.clock() - self.keep_s),
            ).fetchone()
        return StoredRun(*row) if row else None

    def documents(self) -> list[tuple[str, str]]:
        with self._lock:
            return self._db.execute("SELECT id, document FROM runs").fetchall()

    def expire(self) -> set[str]:
        """Delete what is too old. Returns the ids of the runs that remain."""
        old = self.clock() - self.keep_s
        with self._write() as db:
            db.execute("DELETE FROM runs WHERE created_at <= ?", (old,))
            db.execute("DELETE FROM sessions WHERE seen_at <= ?", (old,))
            db.execute("DELETE FROM uses WHERE at <= ?", (self.clock() - _USES_KEPT_S,))
            return {row[0] for row in db.execute("SELECT id FROM runs")}
