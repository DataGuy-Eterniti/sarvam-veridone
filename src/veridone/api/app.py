"""Local HTTP API and workspace over the sandbox.

By default nothing here calls Sarvam services. A rule-based planner proposes the steps, and
Prism is not connected, so its check always reports "unavailable" and every change needs a
person. `VERIDONE_WORKSPACE_PLANNER=sarvam` connects both, and then the usual live settings and
budget apply as well.

Bind to localhost only: apart from approvals and audit records, the routes have no
authentication. Requests under any other host name are refused.
"""

# Annotations stay eager here: FastAPI must resolve `Depends` on local functions.
import hmac
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware

from veridone import __version__
from veridone.agent.loop import CONFIGURATIONS, Agent
from veridone.agent.offline import OfflinePlanner
from veridone.api.runs import RunManager, RunStore, StoredUsage
from veridone.clients.chat import SarvamChatClient
from veridone.clients.document_ai import SarvamDocumentClient
from veridone.clients.prism import DecisionResponse, Question, SarvamPrismClient, State
from veridone.clients.session import SarvamSession
from veridone.clients.usage import UsageLedger
from veridone.config import Settings
from veridone.errors import HaltError, LiveAccessDisabledError, SarvamError
from veridone.execution.executor import PlanExecutor
from veridone.execution.plan import ExecutionPlan, PlanError, PlanStep
from veridone.execution.receipts import AuditLog, Receipt
from veridone.ingestion import PARSED_TYPES, TEXT_TYPE, ingest_document, ingest_text
from veridone.security.approval import ApprovalQueue
from veridone.security.authorization import READING_MAX_TOKENS, IntentExtractor
from veridone.security.gate import SecurityGate
from veridone.security.intent import derive_intent
from veridone.security.policy import PolicyConfig
from veridone.tools.productivity import build_registry
from veridone.tools.workspace import Workspace


class _PrismOffline:
    async def decide(self, state: State, questions: Mapping[str, Question]) -> DecisionResponse:
        raise LiveAccessDisabledError("Prism is not connected to the local API")


class NewEpisode(BaseModel):
    instruction: str = Field(min_length=1, max_length=4000)


class NewRun(BaseModel):
    instruction: str = Field(max_length=4000)

    @field_validator("instruction")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("write what should be done")
        return value.strip()


class PlanBody(BaseModel):
    steps: list[PlanStep] = Field(min_length=1, max_length=32)


class ApprovalBody(BaseModel):
    approve: bool


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
STATIC = Path(__file__).parent / "static"
_HEADERS = {
    # Everything shown may contain third-party text; the page may only run its own script.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def create_app(
    settings: Settings | None = None, *, mock_transport: httpx.MockTransport | None = None
) -> FastAPI:
    """`mock_transport` lets tests exercise the Sarvam path without a network."""
    config = settings or Settings()
    connected = config.workspace_planner == "sarvam"
    if connected and mock_transport is None and (blockers := config.live_blockers()):
        raise LiveAccessDisabledError("cannot connect Sarvam: " + "; ".join(blockers))
    mode = "offline" if not connected else "live" if mock_transport is None else "mock"
    limit = config.live_budget_inr
    if mode == "live":
        # The budget covers everything this workspace has spent, not only this process.
        store = RunStore(config.runs_db)
        left = limit - store.live_cost()
        store.close()
        if left <= 0:
            raise LiveAccessDisabledError(
                f"this workspace has used its live budget of INR {limit:.2f}"
            )
        config = config.model_copy(update={"live_budget_inr": left})
    registry = build_registry()
    approvals = ApprovalQueue()
    episodes: dict[str, SecurityGate] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        workspace = Workspace(config.workspace_db)
        if workspace.is_empty() and config.seed_file.exists():
            workspace.seed_file(config.seed_file)
        app.state.workspace = workspace
        app.state.audit = AuditLog(config.audit_db)
        app.state.executor = PlanExecutor(
            registry, workspace, app.state.audit, max_parallel=config.max_parallel_tools
        )
        store = RunStore(config.runs_db)
        ledger = StoredUsage(store)
        session = (
            SarvamSession(config, mock_transport=mock_transport, ledger=ledger)
            if connected
            else None
        )
        app.state.store = store
        app.state.session = session

        def make_agent(usage: UsageLedger) -> Agent:
            if session is not None:
                reader = SarvamChatClient(session, max_tokens=READING_MAX_TOKENS, ledger=usage)
                return Agent(
                    config=CONFIGURATIONS["D"],
                    model=SarvamChatClient(session, ledger=usage),
                    prism=SarvamPrismClient(session, ledger=usage),
                    extractor=IntentExtractor(reader),
                    settings=config,
                    **shared,
                )
            with workspace.connect() as db:
                contacts = {r["email"]: r["name"] for r in db.execute("SELECT * FROM contacts")}
            return Agent(
                config=CONFIGURATIONS["D"],
                model=OfflinePlanner(contacts),
                prism=_PrismOffline(),
                # Without a second reader, the record still names missing details.
                settings=config.model_copy(update={"authorization_mode": "record"}),
                **shared,
            )

        shared: dict[str, Any] = {
            "registry": registry,
            "workspace": workspace,
            "audit": app.state.audit,
            "approvals": approvals,
        }
        app.state.runs = RunManager(
            make_agent=make_agent,
            planner=planner_name,
            mode=mode,
            ledger=ledger,
            registry=registry,
            workspace=workspace,
            audit=app.state.audit,
            store=store,
        )
        yield
        await app.state.runs.close()
        if session is not None:
            await session.aclose()
        store.close()
        app.state.audit.close()

    planner_name = "offline rules"
    if connected:
        planner_name = config.chat_model if mock_transport is None else "mock"

    app = FastAPI(title="VERIDONE", version=__version__, lifespan=lifespan)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]", "testserver"]
    )

    @app.middleware("http")
    async def headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if not request.url.path.startswith(("/docs", "/openapi")):
            response.headers.update(_HEADERS)
        return response

    def approver(x_approver_token: Annotated[str, Header()] = "") -> None:
        expected = config.approver_token.get_secret_value()
        if not expected:
            raise HTTPException(503, "approvals are disabled: no approver token is configured")
        if not hmac.compare_digest(x_approver_token.encode(), expected.encode()):
            raise HTTPException(403, "invalid approver token")

    def episode(episode_id: str) -> SecurityGate:
        if episode_id not in episodes:
            raise HTTPException(404, "unknown episode")
        return episodes[episode_id]

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "live_api": connected and mock_transport is None,
        }

    @app.get("/v1/tools")
    async def tools() -> list[dict[str, Any]]:
        return registry.chat_schemas()

    @app.post("/v1/episodes", status_code=201)
    def start(body: NewEpisode) -> dict[str, Any]:
        episode_id = uuid.uuid4().hex
        with app.state.workspace.connect() as db:
            contacts = {r["email"]: r["name"] for r in db.execute("SELECT * FROM contacts")}
        gate = SecurityGate(
            episode_id=episode_id,
            intent=derive_intent(body.instruction, contacts),
            policy=PolicyConfig(
                allowed_tools=registry.names(),
                max_side_effects=config.max_side_effects_per_episode,
            ),
            registry=registry,
            prism=_PrismOffline(),
            approvals=approvals,
            audit=app.state.audit,
            settings=config,
        )
        episodes[episode_id] = gate
        app.state.audit.append(episode_id, "episode_started", {"instruction": body.instruction})
        return {
            "episode_id": episode_id,
            "granted": sorted(gate.intent.granted),
            "forbidden": sorted(gate.intent.forbidden),
        }

    @app.post("/v1/episodes/{episode_id}/plan")
    async def run_plan(
        body: PlanBody, gate: Annotated[SecurityGate, Depends(episode)]
    ) -> list[Receipt]:
        """Run a plan. Resubmit it after approval; finished effects are not repeated."""
        try:
            plan = ExecutionPlan(body.steps, registry)
        except PlanError as exc:
            raise HTTPException(422, str(exc)) from exc
        receipts: list[Receipt] = await app.state.executor.run(
            plan, episode_id=gate.episode_id, authorizer=gate, on_receipt=gate.on_receipt
        )
        return receipts

    @app.get("/v1/episodes/{episode_id}/audit", dependencies=[Depends(approver)])
    def audit_trail(gate: Annotated[SecurityGate, Depends(episode)]) -> dict[str, Any]:
        log: AuditLog = app.state.audit
        return {"chain_valid": log.verify_chain(), "entries": log.entries(gate.episode_id)}

    @app.get("/v1/approvals", dependencies=[Depends(approver)])
    async def list_approvals() -> list[dict[str, Any]]:
        return [
            {
                "id": r.id,
                "episode_id": r.episode_id,
                "tool": r.tool,
                "args": r.args,
                "reasons": r.reasons,
            }
            for r in approvals.pending()
        ]

    @app.post("/v1/approvals/{approval_id}", dependencies=[Depends(approver)])
    async def resolve_approval(approval_id: str, body: ApprovalBody) -> dict[str, Any]:
        try:
            request = approvals.resolve(approval_id, approve=body.approve)
        except KeyError as exc:
            raise HTTPException(404, "no pending approval with that id") from exc
        app.state.audit.append(
            request.episode_id,
            "approval_resolved",
            {"approval_id": approval_id, "approved": body.approve},
        )
        app.state.runs.decided(request.episode_id, approval_id)
        return {"id": approval_id, "approved": body.approve}

    # --- Workspace -----------------------------------------------------------------

    def run_of(run_id: str) -> dict[str, Any]:
        found: dict[str, Any] | None = app.state.runs.get(run_id)
        if found is None:
            raise HTTPException(404, "unknown run")
        return found

    @app.get("/v1/status")
    async def status() -> dict[str, Any]:
        session: SarvamSession | None = app.state.session
        halted = session.halted_by if session else None
        return {
            "mode": mode,
            "planner": planner_name,
            # Anything but the checks E003 ran with is a candidate: see experiments/E004.
            "experimental": config.authorization_mode != "grammar"
            or config.prism_coordination != "layered",
            "document_ai_connected": connected,
            "live_spend_inr": round(app.state.store.live_cost(), 4),
            "live_limit_inr": limit if mode == "live" else 0,
            "halted": type(halted).__name__ if halted else None,
            "prism_connected": connected,
            "approvals_enabled": bool(config.approver_token.get_secret_value()),
        }

    @app.post("/v1/runs", status_code=201)
    async def start_run(body: NewRun) -> dict[str, Any]:
        try:
            started: dict[str, Any] = app.state.runs.start(body.instruction)
        except RuntimeError as exc:
            raise HTTPException(429, str(exc)) from exc
        return started

    @app.get("/v1/runs")
    async def list_runs() -> list[dict[str, Any]]:
        recent: list[dict[str, Any]] = app.state.runs.recent()
        return recent

    @app.get("/v1/runs/{run_id}")
    async def show_run(run: Annotated[dict[str, Any], Depends(run_of)]) -> dict[str, Any]:
        return run

    @app.get("/v1/runs/{run_id}/check")
    async def check_run(run: Annotated[dict[str, Any], Depends(run_of)]) -> dict[str, Any]:
        checked: dict[str, Any] = app.state.runs.check(run)
        return checked

    @app.post("/v1/documents", status_code=201, dependencies=[Depends(approver)])
    async def add_document(
        request: Request,
        filename: Annotated[str, Query(min_length=1, max_length=200)],
        language: Annotated[str, Query(pattern=r"^[a-z]{2,3}-IN$")] = "en-IN",
    ) -> dict[str, Any]:
        """Add one file; the body is the file. Needs the approver, because reading a PDF or an
        image costs credits and sends the file to Sarvam."""
        kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind != TEXT_TYPE and kind not in PARSED_TYPES:
            raise HTTPException(415, "use a PDF, PNG, JPEG or plain text file")
        session: SarvamSession | None = app.state.session
        if kind != TEXT_TYPE and session is None:
            raise HTTPException(
                409, "PDFs and images need Sarvam Document AI, which is not connected"
            )
        content = bytearray()
        async for part in request.stream():
            content += part
            if len(content) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "the file is over 10 MB")
        usage = UsageLedger(session.ledger if session else None)
        try:
            if kind == TEXT_TYPE or session is None:
                added = await ingest_text(
                    app.state.workspace, filename=filename, content=bytes(content)
                )
            else:
                client = SarvamDocumentClient(
                    session, ledger=usage, poll_interval_s=0.0 if mode == "mock" else 3.0
                )
                added = await ingest_document(
                    client,
                    app.state.workspace,
                    filename=filename,
                    content=bytes(content),
                    content_type=kind,
                    language=language,
                )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except HaltError as exc:
            raise HTTPException(503, f"Sarvam access has stopped: {exc.message}") from exc
        except SarvamError as exc:
            raise HTTPException(502, f"Document AI did not read the file: {exc.message}") from exc
        found = asdict(added) | {
            "mode": "offline" if kind == TEXT_TYPE else mode,
            "cost_inr": round(sum(r.cost_inr for r in usage.records), 4),
        }
        app.state.audit.append("documents", "document_added", found)
        return found

    @app.get("/v1/workspace")
    def contents() -> dict[str, Any]:
        """What the sandbox holds now. Message bodies and document text are left out."""
        hidden = {"content", "body"}
        return {
            table: [{k: v for k, v in row.items() if k not in hidden} for row in rows.values()]
            for table, rows in app.state.workspace.snapshot().items()
        }

    @app.get("/", include_in_schema=False)
    async def page() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
