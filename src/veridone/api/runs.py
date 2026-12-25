"""Workspace runs: the agent engine, made observable and resumable.

A run is one request carried through planning, permission checks, execution and verification. The
manager drives `Agent` sessions, records what the engine reports, and stores each run so that the
history survives a restart. It decides nothing: every status shown comes from the engine.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from veridone.agent.loop import Agent, Session
from veridone.clients.usage import UsageLedger, UsageRecord
from veridone.execution.receipts import APPLIED, AuditLog, Receipt, Status, canonical_json, now
from veridone.tools.registry import ToolRegistry
from veridone.tools.workspace import Workspace

Doc = dict[str, Any]
MAX_ACTIVE_RUNS = 8


class RunStore:
    """Finished and paused runs as JSON documents. For display; receipts and the audit log are
    the evidence."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
            "state TEXT NOT NULL, document TEXT NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS usage (at TEXT NOT NULL, product TEXT NOT NULL, "
            "mode TEXT NOT NULL, ok INTEGER NOT NULL, cost_inr REAL NOT NULL)"
        )

    def close(self) -> None:
        self._db.close()

    def add_usage(self, record: UsageRecord) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO usage VALUES (?, ?, ?, ?, ?)",
                (now(), record.product, record.mode, record.ok, record.cost_inr),
            )

    def live_cost(self) -> float:
        """What live requests have cost since the database was made, before tax."""
        with self._lock:
            row = self._db.execute(
                "SELECT COALESCE(SUM(cost_inr), 0) FROM usage WHERE mode = 'live'"
            ).fetchone()
        return float(row[0])

    def save(self, doc: Doc) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
                "state = excluded.state, document = excluded.document",
                (doc["id"], doc["created_at"], doc["state"], json.dumps(doc, ensure_ascii=False)),
            )

    def get(self, run_id: str) -> Doc | None:
        with self._lock:
            row = self._db.execute("SELECT document FROM runs WHERE id = ?", (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def recent(self, limit: int) -> list[Doc]:
        with self._lock:
            rows = self._db.execute(
                "SELECT document FROM runs ORDER BY created_at DESC, id LIMIT ?", (limit,)
            ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def close_open_runs(self) -> None:
        """Approvals live in memory, so a run that was open at shutdown cannot continue."""
        for doc in self.recent(1000):
            if doc["state"] in ("running", "waiting"):
                self.save({**doc, "state": "interrupted"})


class StoredUsage(UsageLedger):
    """Writes every record down, so that a restart does not forget what was spent."""

    def __init__(self, store: RunStore) -> None:
        super().__init__()
        self.store = store

    def add(self, record: UsageRecord) -> None:
        super().add(record)
        self.store.add_usage(record)


def usage_of(ledger: UsageLedger) -> Doc:
    """What one run has used so far. Costs are list-price estimates before tax."""
    records = ledger.records
    return {
        "requests": {
            product: sum(r.product == product for r in records)
            for product in sorted({r.product for r in records})
        },
        "failed": sum(not r.ok for r in records),
        "cost_inr": round(sum(r.cost_inr for r in records), 4),
    }


class Run:
    """One open run. `document` is what the interface shows."""

    def __init__(self, instruction: str, planner: str, mode: str, ledger: UsageLedger) -> None:
        self.ledger = ledger
        self.clock = time.perf_counter()
        self.lock = asyncio.Lock()
        self.session: Session | None = None
        self.steps: dict[str, Doc] = {}
        self.document: Doc = {
            "id": uuid.uuid4().hex,
            "created_at": now(),
            "instruction": instruction,
            "planner": planner,
            # "offline": no model. "mock": scripted replies. "live": Sarvam's services.
            "mode": mode,
            "usage": usage_of(ledger),
            "state": "running",
            "phase": "plan",
            "actions": [],
            "notes": [],
            "steps": [],
            "answer": "",
            "completion": None,
            "error": None,
        }

    def at(self) -> float:
        return round((time.perf_counter() - self.clock) * 1000, 1)


class RunManager:
    def __init__(
        self,
        *,
        make_agent: Callable[[UsageLedger], Agent],
        planner: str,
        mode: str,
        ledger: UsageLedger,
        registry: ToolRegistry,
        workspace: Workspace,
        audit: AuditLog,
        store: RunStore,
    ) -> None:
        self.make_agent = make_agent
        self.planner = planner
        self.mode = mode
        self.ledger = ledger
        self.registry = registry
        self.workspace = workspace
        self.audit = audit
        self.store = store
        self.live: dict[str, tuple[Run, Agent]] = {}
        self._by_episode: dict[str, str] = {}
        self._jobs: set[asyncio.Task[None]] = set()
        store.close_open_runs()

    # --- Driving ---------------------------------------------------------------------

    def start(self, instruction: str) -> Doc:
        """Raises RuntimeError when too many runs are open."""
        if len(self.live) >= MAX_ACTIVE_RUNS:
            raise RuntimeError("too many runs are open; decide or finish one first")
        ledger = UsageLedger(self.ledger)
        run = Run(instruction, self.planner, self.mode, ledger)
        agent = self.make_agent(ledger)
        self.live[run.document["id"]] = (run, agent)
        self.store.save(run.document)
        self._spawn(run, self._begin(run, agent))
        return run.document

    def decided(self, episode_id: str, approval_id: str) -> None:
        """Carry on after a person decided. Does nothing for episodes that are not runs."""
        run_id = self._by_episode.get(episode_id)
        if run_id in self.live:
            run, agent = self.live[run_id]
            for view in run.steps.values():
                if view["approval_id"] == approval_id:
                    # Settled at once, so that nobody is offered the same decision twice.
                    view |= {"approval_id": None, "status": "planned"}
                    run.document["state"] = "running"
            self._spawn(run, self._resume(run, agent, approval_id))

    async def close(self) -> None:
        for job in list(self._jobs):
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)

    def _spawn(self, run: Run, work: Any) -> None:
        async def guarded() -> None:
            async with run.lock:
                try:
                    await work
                except Exception as exc:  # Shown to the user; nothing further runs.
                    run.document |= {"state": "stopped", "error": type(exc).__name__}
                    self.live.pop(run.document["id"], None)
                run.document["usage"] = usage_of(run.ledger)
                self.store.save(run.document)

        job = asyncio.create_task(guarded())
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    async def _begin(self, run: Run, agent: Agent) -> None:
        run.session = session = await agent.open(
            run.document["instruction"], lambda event, data: self._observe(run, event, data)
        )
        self._by_episode[session.episode.episode_id] = run.document["id"]
        run.document["episode_id"] = session.episode.episode_id
        if session.record is not None:
            run.document["actions"] = [e.model_dump(mode="json") for e in session.record.entries]
            run.document["notes"] = list(session.record.notes)
        await agent.advance(session, pause=True)
        await self._settle(run, agent, session)

    async def _resume(self, run: Run, agent: Agent, approval_id: str) -> None:
        session = run.session
        if session is None or approval_id not in session.waiting:
            return
        run.document |= {"state": "running", "phase": "execute"}
        await agent.resolve(session, approval_id)
        if not session.waiting:
            await agent.advance(session, pause=True)
        await self._settle(run, agent, session)

    async def _settle(self, run: Run, agent: Agent, session: Session) -> None:
        if session.waiting:
            run.document |= {"state": "waiting", "phase": "check"}
            return
        reached = run.document["phase"]
        run.document["phase"] = "verify"
        episode = await agent.finish(session)
        run.document |= {
            "state": "stopped" if episode.error else "done",
            # A run that broke off keeps the phase it had reached.
            "phase": reached if episode.error else "done",
            "answer": episode.final_text,
            "error": episode.error,
            "completion": episode.completion.model_dump(mode="json")
            if episode.completion
            else None,
            "finished_ms": run.at(),
        }
        self.live.pop(run.document["id"], None)

    # --- What the engine reports --------------------------------------------------------

    def _observe(self, run: Run, event: str, data: Doc) -> None:
        if event == "planning":
            run.document["phase"] = "plan"
        elif event == "planned":
            run.document["phase"] = "check"
            for step in data["steps"]:
                spec = self.registry.get(step["tool"])
                view = {
                    **step,
                    "turn": data["turn"],
                    "changes_data": spec.has_side_effect if spec else False,
                    "deletes": spec is not None and spec.effect.value == "destructive",
                    "status": "planned",
                    "reasons": [],
                    "approval_id": None,
                    # One entry for each time the engine took the step up. A step that waited
                    # for a person has two.
                    "attempts": [],
                }
                run.steps[step["id"]] = view
                run.document["steps"].append(view)
        elif event in ("checking", "decided"):
            view_ = self._step_for(run, data, "planned" if event == "checking" else "checking")
            if view_ is None:
                return
            if event == "checking":
                view_["attempts"].append({"start": run.at()})
                view_["status"] = "checking"
            else:
                view_["attempts"][-1]["decided"] = run.at()
                view_["reasons"] = data["reasons"]
                view_["status"] = "running" if data["outcome"] == "allow" else "checking"
                if data["outcome"] == "allow":
                    run.document["phase"] = "execute"
        elif event == "receipt":
            receipt = data["receipt"]
            view_ = run.steps.get(receipt["step_id"])
            if view_ is None:
                return
            waiting = receipt["status"] == Status.AWAITING_APPROVAL.value
            view_ |= {
                "status": receipt["status"],
                "args": receipt["args"],
                "approval_id": receipt["approval_id"] if waiting else None,
                "receipt": receipt,
            }
            view_["reasons"] = receipt["reasons"] or (
                [receipt["error_message"]] if receipt["error_message"] else []
            )
            if view_["attempts"]:
                view_["attempts"][-1]["end"] = run.at()

    def _step_for(self, run: Run, call: Doc, status: str) -> Doc | None:
        """The step a decision belongs to. The engine reports the call, not the step."""
        wanted = canonical_json([call["tool"], call["args"]])
        for view in run.steps.values():
            again = view["status"] == Status.AWAITING_APPROVAL.value and status == "planned"
            if view["status"] != status and not again:
                continue
            spec = self.registry.get(view["tool"])
            try:
                args = spec.args_model.model_validate(view["args"]) if spec else None
            except ValidationError:
                continue
            if args and canonical_json([view["tool"], args.model_dump(mode="json")]) == wanted:
                return view
        return None

    # --- Reading and checking -----------------------------------------------------------

    def get(self, run_id: str) -> Doc | None:
        return self.live[run_id][0].document if run_id in self.live else self.store.get(run_id)

    def recent(self, limit: int = 50) -> list[Doc]:
        found = []
        for doc in self.store.recent(limit):
            doc = self.get(doc["id"]) or doc
            steps = [s for s in doc["steps"] if s["changes_data"]]
            found.append(
                {k: doc[k] for k in ("id", "created_at", "instruction", "state", "planner")}
                | {"mode": doc.get("mode", "offline")}
                | {
                    "changes": sum(s["status"] in _APPLIED for s in steps),
                    "waiting": sum(s["status"] == Status.AWAITING_APPROVAL.value for s in steps),
                    "refused": sum(s["status"] == Status.DENIED.value for s in steps),
                    "verdict": (doc["completion"] or {}).get("verdict"),
                }
            )
        return found

    def check(self, doc: Doc) -> Doc:
        """Look again, now: is every reported change still in the workspace, and is the audit
        chain intact? A later run may legitimately have undone a change."""
        entries = {}
        if doc.get("episode_id"):
            for entry in self.audit.entries(doc["episode_id"]):
                if entry["kind"] == "receipt":
                    entries[entry["payload"]["receipt_id"]] = entry
        rows = []
        with self.workspace.connect() as db:
            for step in doc["steps"]:
                if not step.get("receipt"):
                    continue
                receipt = Receipt.model_validate(step["receipt"])
                spec = self.registry.get(receipt.tool)
                in_effect = None
                if spec and spec.postcondition and receipt.status in APPLIED:
                    args = spec.args_model.model_validate(receipt.args)
                    in_effect = spec.postcondition(db, args, receipt.result or {})
                logged = entries.get(receipt.receipt_id)
                rows.append(
                    {
                        "step_id": receipt.step_id,
                        "receipt_id": receipt.receipt_id,
                        "in_effect": in_effect,
                        "matches_audit_log": logged is not None
                        and logged["payload"] == receipt.model_dump(mode="json"),
                        "audit_hash": logged["hash"] if logged else None,
                    }
                )
        return {"checked_at": now(), "chain_valid": self.audit.verify_chain(), "receipts": rows}


_APPLIED = {s.value for s in APPLIED}
