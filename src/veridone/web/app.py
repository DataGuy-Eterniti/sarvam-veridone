"""The public web app: anybody may open it, and nobody sees another visitor's notice.

It is separate from `veridone.api`, which is for one person on their own computer. Here every
visitor has a random session cookie, every run belongs to one session, everything is deleted after
a day, and every request that costs money is reserved against the limits before it is sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from veridone import __version__
from veridone.clients.chat import SarvamChatClient
from veridone.clients.document_ai import SarvamDocumentClient
from veridone.clients.language_id import SarvamLanguageClient
from veridone.clients.prism import SarvamPrismClient
from veridone.clients.session import SarvamSession
from veridone.clients.speech import (
    SARVAM_MAX_LISTEN_S,
    UNPROVEN_LANGUAGES,
    SarvamSpeechClient,
    listen_cost,
    speak_cost,
)
from veridone.clients.translate import SarvamTranslateClient, translate_cost
from veridone.clients.usage import PARSE_PRICE_PER_PAGE
from veridone.config import Settings
from veridone.errors import BudgetExceededError, SarvamError
from veridone.execution.receipts import AuditLog
from veridone.notice.calendar_file import join
from veridone.notice.engine import NoticeEngine, summary
from veridone.notice.meaning import explain, foreign, to_send
from veridone.notice.models import Meaning, NoticeRun
from veridone.notice.proposals import RESPONSE_FORMAT
from veridone.notice.wording import say
from veridone.web import requests as incoming
from veridone.web.errors import (
    WebError,
    not_found,
    offline,
    speech_error,
    too_long,
    unavailable,
)
from veridone.web.files import check_audio, check_document, recording_too_big
from veridone.web.samples import Sample, Script, load_samples
from veridone.web.sessions import Visitors
from veridone.web.settings import WebSettings
from veridone.web.store import Limits, Store, StoredRun
from veridone.web.tongue import MOST_INR, identify

log = logging.getLogger("veridone.web")

STATIC = Path(__file__).parent / "static"
VOICE = Path(__file__).parent / "samples" / "voice"  # Recorded summaries of the samples.
MAX_TEXT = 6000
MAX_REQUEST = 500
RUN_TIMEOUT_S = 300.0
NAME_TIMEOUT_S = 4.0  # Naming the language is a nicety, so it may not hold up a notice.
READ_TIMEOUT_S = 25.0  # Sarvam 105B takes about 3 seconds for a notice; sometimes it stalls.
CLEAN_EVERY_S = 600.0
# After Sarvam refuses the key or the account, wait before trying again.
PAUSE_S = 600.0
# For asking Prism again about one item. Even a long notice stays below this.
CHECK_HOLD_INR = 0.25
MAX_TRANSLATED = 600  # The most characters of a notice that are translated: INR 1.20.

_HEADERS = {
    # Everything shown may contain third-party text; the page may only run its own script.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "microphone=(self), camera=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def create_app(
    web: WebSettings | None = None,
    settings: Settings | None = None,
    *,
    mock_transport: httpx.MockTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """`mock_transport` lets tests exercise the live path without a network."""
    site = web or WebSettings()
    config = settings or Settings()
    ready = mock_transport is not None or (site.live and not config.live_blockers())
    languages = [
        code
        for code in (part.strip() for part in site.languages.split(","))
        if code and code not in UNPROVEN_LANGUAGES
    ]
    saved = load_samples()
    # "society_hi.en-IN" is the sample society_hi, read for a visitor who uses English.
    samples = {name: sample for name, sample in saved.items() if "." not in name}
    runs_dir = site.data_dir / "runs"
    paused_until = 0.0
    jobs: set[asyncio.Task[None]] = set()
    locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    store = Store(site.data_dir / "web.db", keep_s=site.keep_hours * 3600, clock=clock)
    visitors = Visitors(store, site)

    def live() -> bool:
        return ready and clock() >= paused_until

    def limits(per_visitor: int, per_address: int) -> Limits:
        return Limits(per_visitor, per_address, site.daily_cap_inr, config.live_budget_inr)

    run_limits = limits(site.runs_per_visitor, site.runs_per_address)
    speech_limits = limits(site.speech_per_visitor, site.speech_per_address)
    translate_limits = limits(site.translations_per_visitor, site.translations_per_address)
    sample_limits = limits(site.samples_per_address, site.samples_per_address)

    # --- Spending ------------------------------------------------------------------------------

    @asynccontextmanager
    async def paid(use: str, hold_inr: float) -> AsyncIterator[SarvamSession]:
        """A Sarvam session of its own, which cannot spend more than was reserved for it.

        Its halt latch is its own too, so one request that runs out of budget stops nobody else.
        """
        nonlocal paused_until
        session = SarvamSession(
            config.model_copy(
                update={
                    "live_budget_inr": hold_inr,
                    "read_timeout_s": min(config.read_timeout_s, READ_TIMEOUT_S),
                }
            ),
            mock_transport=mock_transport,
        )
        failed = True
        try:
            yield session
            failed = False
        finally:
            # Includes the full hold of any request whose outcome is unknown.
            cost = session.committed_inr
            store.settle(use, cost, give_back=failed and cost == 0)
            if session.halted_by and not isinstance(session.halted_by, BudgetExceededError):
                paused_until = clock() + PAUSE_S
                log.error("Sarvam access paused: %s", type(session.halted_by).__name__)
            await session.aclose()

    # --- Runs ----------------------------------------------------------------------------------

    def save(run: NoticeRun) -> None:
        store.save_run(run.id, run.model_dump_json())

    @asynccontextmanager
    async def engine_for(
        run_id: str,
        *,
        session: SarvamSession | None = None,
        sample: Sample | None = None,
        written: date | None = None,
    ) -> AsyncIterator[NoticeEngine]:
        """The audit log sits with the run, so that it is deleted with the run.

        `written` is the day a sample was written. A visitor's own notice has the real today.
        """
        folder = runs_dir  # The engine saves in a folder named after the run.
        audit = AuditLog(runs_dir / run_id / "audit.db")
        try:
            if session is not None:
                yield NoticeEngine(
                    chat=SarvamChatClient(
                        session, reasoning_effort="none", response_format=RESPONSE_FORMAT
                    ),
                    prism=SarvamPrismClient(session),
                    audit=audit,
                    folder=folder,
                )
            else:
                script = Script(sample)
                yield NoticeEngine(
                    chat=script,
                    prism=script,
                    audit=audit,
                    folder=folder,
                    today=(lambda: written) if written else None,
                )
        finally:
            audit.close()

    async def work(
        run: NoticeRun,
        use: str,
        hold: float,
        text: str,
        upload: Upload | None,
        wish: str,
        choose: bool,
    ) -> None:
        error = ""  # A code: the page has the words for it, in the visitor's language.
        try:
            async with paid(use, hold) as session, asyncio.timeout(RUN_TIMEOUT_S):
                if upload is not None:
                    text = await read(session, upload, run.language)
                if choose and (language := await named(session, text)):
                    run = run.model_copy(update={"language": language})
                async with engine_for(run.id, session=session) as engine:
                    run = await engine.handle(
                        text,
                        run_id=run.id,
                        mode="live",
                        language=run.language,
                        request=wish,
                        allowed=run.allowed,
                        on_update=save,
                    )
                if run.state == "failed":
                    raise failure(run)
        except WebError as exc:
            error = exc.code
        except (SarvamError, TimeoutError) as exc:
            log.warning("run failed: %s", type(exc).__name__)
            error = unavailable().code
        except asyncio.CancelledError:
            error = "interrupted"
        except Exception as exc:  # The notice itself is never logged.
            log.error("run failed: %s", type(exc).__name__)
            error = "server_error"
        # The engine has saved a finished run already, and from then on it belongs to the visitor:
        # saving it again could undo an answer that came in meanwhile.
        if error and run.state != "ready":
            save(run.model_copy(update={"state": "failed", "error": error}))

    async def named(session: SarvamSession, text: str) -> str | None:
        """The language of the notice, or None if that is unsure or the service fails.

        It has a session of its own, so that no failure here can stop the notice.
        """
        aside = SarvamSession(
            config.model_copy(
                update={
                    "live_budget_inr": MOST_INR,
                    "read_timeout_s": NAME_TIMEOUT_S,
                    "max_retries": 0,
                }
            ),
            mock_transport=mock_transport,
        )
        try:
            async with asyncio.timeout(NAME_TIMEOUT_S):
                return await identify(SarvamLanguageClient(aside), text, languages)
        except Exception as exc:
            log.warning("language not identified: %s", type(exc).__name__)
            return None
        finally:
            session.settle(0.0, aside.committed_inr)
            await aside.aclose()

    async def read(session: SarvamSession, upload: Upload, language: str) -> str:
        content, kind, pages = upload
        name = "notice." + kind.rpartition("/")[2]  # The visitor's own file name is not sent.
        client = SarvamDocumentClient(
            session, poll_interval_s=2.0 if session.mode == "live" else 0.0
        )
        parsed = await client.parse(
            name, content, kind, language=language, max_pages=pages, job_timeout_s=180.0
        )
        if (extra := parsed.usage.pages_processed - pages) > 0:
            session.settle(0.0, extra * PARSE_PRICE_PER_PAGE)
        text = incoming.clean("\n".join(d.text for d in parsed.documents if d.text)).strip()
        if not text:
            raise WebError(
                "bad_file",
                "I could not find any words in this file. Try a sharper photo in good light, or "
                "paste the text.",
            )
        if len(text) > MAX_TEXT:
            raise too_long(len(text), MAX_TEXT)
        return text

    def owned(request: Request, run_id: str) -> tuple[StoredRun, NoticeRun]:
        session = visitors.current(request)
        found = store.run(run_id, session) if session else None
        if found is None:
            raise not_found()
        return found, NoticeRun.model_validate_json(found.document)

    def finished(request: Request, run_id: str) -> NoticeRun:
        _, run = owned(request, run_id)
        if run.state != "ready":
            raise WebError("busy", "This notice is not ready yet. Please wait a moment.", 409)
        return run

    async def change(
        request: Request,
        run_id: str,
        step: Callable[[NoticeEngine, NoticeRun], Awaitable[NoticeRun]],
        *,
        unchecked: Callable[[NoticeRun], bool] = lambda _: False,
    ) -> dict[str, Any]:
        """Apply an answer or an undo. One at a time per run, so that a double tap is safe.

        `unchecked`: is Prism needed first, because it gave no score when the notice was read?
        """
        stored, _ = owned(request, run_id)
        async with locks.setdefault(run_id, asyncio.Lock()):
            run = finished(request, run_id)
            try:
                if stored.sample is None and live() and unchecked(run):
                    use = store.reserve(
                        session=visitors.current(request) or "",
                        address=incoming.address(request, site.address_header),
                        kind="check",
                        hold_inr=CHECK_HOLD_INR,
                        limits=speech_limits,
                    )
                    async with (
                        paid(use, CHECK_HOLD_INR) as sarvam,
                        engine_for(run_id, session=sarvam) as engine,
                    ):
                        run = await step(engine, run)
                else:
                    sample = samples.get(stored.sample or "")
                    written = sample.written if sample else None
                    async with engine_for(run_id, written=written) as engine:
                        run = await step(engine, run)
            except KeyError:
                raise not_found() from None
            save(run)
            return shown(run)

    def shown(run: NoticeRun) -> dict[str, Any]:
        """`foreign`: the lines that are not in `language`, the visitor's own."""
        lines = foreign(run) if run.state == "ready" else []
        return {
            **run.public(),
            "language": run.language,
            "foreign": lines,
            "recorded": run.mode == "sample" and recording(run) is not None,
        }

    def recording(run: NoticeRun) -> Path | None:
        """The saved voice for exactly these words. After some changes there is none."""
        path = VOICE / f"{spoken_name(summary(run, run.language), run.language)}.mp3"
        return path if path.is_file() else None

    # --- Housekeeping --------------------------------------------------------------------------

    def clean() -> None:
        """Delete expired runs with their calendar files, audit log and spoken summaries."""
        kept = store.expire()
        if runs_dir.is_dir():
            for folder in runs_dir.iterdir():
                if folder.name not in kept:
                    shutil.rmtree(folder, ignore_errors=True)

    async def clean_often() -> None:
        while True:
            await asyncio.sleep(CLEAN_EVERY_S)
            try:
                clean()
            except Exception as exc:
                log.error("cleaning failed: %s", type(exc).__name__)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        clean()
        store.close_holds()
        for _id, document in store.documents():
            run = NoticeRun.model_validate_json(document)
            if run.state in ("reading", "working"):
                save(run.model_copy(update={"state": "failed", "error": "interrupted"}))
        cleaner = asyncio.create_task(clean_often())
        yield
        for job in (cleaner, *jobs):
            job.cancel()
        await asyncio.gather(cleaner, *jobs, return_exceptions=True)
        store.close()

    app = FastAPI(
        title="VERIDONE",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.store = store
    app.state.clean = clean

    # --- Every request -------------------------------------------------------------------------

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        try:
            # Hosts check health under a name of their own, and the answer holds nothing private.
            if path != "/health" and incoming.host(request) not in site.hosts:
                raise WebError("bad_request", "This address is not served here.", 400)
            if path.startswith("/api/") and incoming.cross_site(request):
                raise WebError("bad_request", "Please use the page on this site.", 403)
            response = await call_next(request)
        except WebError as exc:
            response = _error(exc)
        except Exception as exc:
            log.error("request failed: %s", type(exc).__name__)
            response = _error(
                WebError("server_error", "Something went wrong on our side. Please try again.", 500)
            )
        response.headers.update(_HEADERS)
        if not site.allow_http:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(WebError)
    async def told(_: Request, exc: WebError) -> JSONResponse:
        return _error(exc)

    @app.exception_handler(HTTPException)
    async def plain(_: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return _error(not_found())
        return _error(
            WebError("bad_request", "That request did not make sense here.", exc.status_code)
        )

    # --- Routes --------------------------------------------------------------------------------

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__, "mode": "live" if live() else "offline"}

    @app.get("/api/status")
    async def status(request: Request) -> dict[str, Any]:
        session = visitors.current(request)
        left = site.runs_per_visitor - (store.used(session, "run") if session else 0)
        room = min(  # Open holds end in seconds, so they do not make the site look used up.
            site.daily_cap_inr - store.spent(store.day(), held=False),
            config.live_budget_inr - store.spent(held=False),
        )
        return {
            "mode": "live" if live() else "offline",
            "languages": languages,
            "translate": live() and site.translations_per_visitor > 0,
            "speech": live() and site.speech_per_visitor > 0,
            "samples": list(samples),
            "runs_left": max(left, 0) if live() and room >= site.run_hold_inr else 0,
        }

    @app.post("/api/runs", status_code=201)
    async def start(request: Request) -> Response:
        if not live():
            raise offline()
        async with incoming.form(request) as form:
            content = await incoming.upload(form, "file")
            text = incoming.text(form, "text").strip()
            wish = incoming.text(form, "request").strip()
            language = incoming.language(form, languages)
            allowed = incoming.rules(form)
            # The page says "no" when nobody picked a language. A visitor's own words pick one too.
            choose = incoming.text(form, "chosen") == "no" and not wish and len(languages) > 1
        if len(wish) > MAX_REQUEST:
            raise WebError("too_long", f"Please keep your request under {MAX_REQUEST} letters.")
        checked: Upload | None = None
        hold = site.run_hold_inr
        if content is not None:
            kind, pages = await asyncio.to_thread(check_document, content)
            checked = (content, kind, pages)
            hold += pages * PARSE_PRICE_PER_PAGE
        elif not text:
            raise WebError("bad_request", "Add a photo or a PDF, or paste the notice.")
        elif len(text) > MAX_TEXT:
            raise too_long(len(text), MAX_TEXT)
        if choose:
            hold += MOST_INR
        token, session = visitors.ensure(request)
        use = store.reserve(
            session=session,
            address=incoming.address(request, site.address_header),
            kind="run",
            hold_inr=hold,
            limits=run_limits,
        )
        run = NoticeRun(id=uuid.uuid4().hex, mode="live", language=language, allowed=allowed)
        store.add_run(
            run.id, session=session, sample=None, language=language, document=run.model_dump_json()
        )
        job = asyncio.create_task(work(run, use, hold, text, checked, wish, choose))
        jobs.add(job)
        job.add_done_callback(jobs.discard)
        return visitors.remember(JSONResponse(shown(run), 201), token)

    @app.get("/api/runs/{run_id}")
    async def show(request: Request, run_id: str) -> dict[str, Any]:
        return shown(owned(request, run_id)[1])

    @app.post("/api/runs/{run_id}/items/{item_id}/answer")
    async def answer(request: Request, run_id: str, item_id: str) -> dict[str, Any]:
        said = await incoming.answer(request)
        return await change(
            request,
            run_id,
            lambda e, run: e.answer(run, item_id, said),
            unchecked=lambda run: run.item(item_id).work.suspicion is None,
        )

    @app.post("/api/runs/{run_id}/items/{item_id}/undo")
    async def undo(request: Request, run_id: str, item_id: str) -> dict[str, Any]:
        return await change(request, run_id, lambda e, run: e.undo(run, item_id))

    @app.post("/api/runs/{run_id}/translate")
    async def translate(request: Request, run_id: str) -> dict[str, Any]:
        """Only when a visitor asks: it costs far more than reading the notice."""
        async with locks.setdefault(run_id, asyncio.Lock()):
            run = finished(request, run_id)
            if run.meaning is not None or not foreign(run):
                return shown(run)
            if not live():
                raise offline()
            sending = to_send(run, MAX_TRANSLATED)
            if not sending:  # One line alone is too long. Nothing is spent.
                run.meaning = Meaning(skipped=foreign(run))
                save(run)
                return shown(run)
            # Prism then compares each line with its translation, for a fraction of the price.
            hold = translate_cost("".join(sending)) + 0.04 + 0.006 * len(sending)
            use = store.reserve(
                session=visitors.current(request) or "",
                address=incoming.address(request, site.address_header),
                kind="translate",
                hold_inr=hold,
                limits=translate_limits,
            )
            try:
                async with paid(use, hold) as sarvam:
                    client = SarvamTranslateClient(sarvam)
                    await explain(
                        run,
                        lambda text, source, target: client.translate(
                            text, source=source, target=target
                        ),
                        SarvamPrismClient(sarvam),
                        max_chars=MAX_TRANSLATED,
                    )
            except SarvamError as exc:
                raise unavailable() from exc
            save(run)
            return shown(run)

    @app.get("/api/runs/{run_id}/items/{item_id}/file")
    async def calendar(request: Request, run_id: str, item_id: str) -> Response:
        _, run = owned(request, run_id)
        async with engine_for(run_id) as engine:
            try:
                path = engine.file(run, item_id)
            except KeyError:
                path = None
        if path is None or not path.is_file():
            raise not_found()
        name = run.item(item_id).file or path.name
        return FileResponse(path, media_type="text/calendar; charset=utf-8", filename=name)

    @app.get("/api/runs/{run_id}/calendar")
    async def whole_calendar(request: Request, run_id: str) -> Response:
        """Every finished entry of the run in one file."""
        _, run = owned(request, run_id)
        async with engine_for(run_id) as engine:
            paths = [p for i in run.items if i.file and (p := engine.file(run, i.id))]
        if not paths:
            raise not_found()
        content = await asyncio.to_thread(lambda: join([p.read_bytes() for p in paths]))
        name = 'attachment; filename="veridone-entries.ics"'
        return Response(content, 200, {"Content-Disposition": name}, "text/calendar; charset=utf-8")

    @app.get("/api/runs/{run_id}/speech")
    async def speech(request: Request, run_id: str) -> Response:
        """Made only when a visitor asks: it costs more than reading a pasted notice."""
        found, run = owned(request, run_id)
        if found.sample is not None:  # Played from a recording, or not at all: never paid for.
            if path := recording(finished(request, run_id)):
                return FileResponse(path, media_type="audio/mpeg")
            raise WebError("offline", "There is no recording of this result.", 503)
        language = request.query_params.get("language") or run.language
        if language not in languages:
            raise WebError("bad_request", "I cannot speak that language yet.")
        async with locks.setdefault(run_id, asyncio.Lock()):
            words = summary(finished(request, run_id), language)
            key = spoken_name(words, language)
            # Kept in the run's folder, not in the adapter's cache, so it is deleted with the run.
            saved = runs_dir / run_id / f"{key}.audio"
            if not saved.is_file():
                if not live():
                    raise offline()
                hold = speak_cost(words)
                use = store.reserve(
                    session=visitors.current(request) or "",
                    address=incoming.address(request, site.address_header),
                    kind="speech",
                    hold_inr=hold,
                    limits=speech_limits,
                )
                try:
                    async with paid(use, hold) as sarvam:
                        audio, _ = await SarvamSpeechClient(sarvam).speak(words, language=language)
                except SarvamError as exc:
                    raise speech_error(exc) from exc
                saved.write_bytes(audio)
        kind = "audio/wav" if saved.read_bytes()[:4] == b"RIFF" else "audio/mpeg"
        return FileResponse(saved, media_type=kind)

    @app.post("/api/listen")
    async def listen(request: Request) -> Response:
        if not live():
            raise offline()
        async with incoming.form(request, too_large=recording_too_big) as form:
            audio = await incoming.upload(form, "audio")
            language = incoming.language(form, languages)
        kind = check_audio(audio or b"")
        hold = listen_cost(SARVAM_MAX_LISTEN_S)
        token, session = visitors.ensure(request)
        use = store.reserve(
            session=session,
            address=incoming.address(request, site.address_header),
            kind="speech",
            hold_inr=hold,
            limits=speech_limits,
        )
        try:
            async with paid(use, hold) as sarvam:
                heard = await SarvamSpeechClient(sarvam).listen(
                    audio or b"", kind, language=language
                )
        except SarvamError as exc:
            raise speech_error(exc) from exc
        if not heard:
            raise WebError("bad_file", "I heard nothing. Please try again, closer to the phone.")
        return visitors.remember(JSONResponse({"text": heard}), token)

    @app.get("/api/samples/{name}")
    async def show_sample(request: Request, name: str) -> Response:
        """Replays stored model answers through the real engine, in a run of the visitor's own."""
        if name not in samples:
            raise not_found()
        wanted = f"{name}.{request.query_params.get('language', '')}"
        sample = saved.get(wanted, samples[name])
        token, session = visitors.ensure(request)
        store.reserve(
            session=session,
            address=incoming.address(request, site.address_header),
            kind="sample",
            hold_inr=0.0,
            limits=sample_limits,
        )
        run = NoticeRun(id=uuid.uuid4().hex, mode=sample.mode, language=sample.language)
        store.add_run(
            run.id,
            session=session,
            sample=name,
            language=sample.language,
            document=run.model_dump_json(),
        )
        async with engine_for(run.id, sample=sample, written=sample.written) as engine:
            run = await engine.handle(
                sample.text, run_id=run.id, mode=sample.mode, language=sample.language
            )
        if sample.translations:
            replies = sample.translations

            async def replay(text: str, _source: str, _target: str) -> str:
                return replies.get(text, "")

            await explain(run, replay, Script(sample), max_chars=MAX_TRANSLATED)
        save(run)
        return visitors.remember(JSONResponse(shown(run)), token)

    # Both forms work: /app.css and /static/app.css.
    app.mount("/static", StaticFiles(directory=STATIC, check_dir=False), name="static")
    app.mount("/", StaticFiles(directory=STATIC, html=True, check_dir=False), name="page")
    return app


def spoken_name(words: str, language: str) -> str:
    return hashlib.sha256(f"{language}\n{words}".encode()).hexdigest()


def failure(run: NoticeRun) -> WebError:
    """The engine explains a failure in words. The page needs the code, and has its own words."""
    for key, code in (
        ("error_sarvam", "sarvam_unavailable"),
        ("error_long", "too_long"),
        ("error_empty", "bad_file"),
    ):
        if run.error == say(run.language, key):
            return WebError(code, run.error)
    return WebError("server_error", run.error or "")


Upload = tuple[bytes, str, int]  # content, type judged from the content, pages


def _error(exc: WebError) -> JSONResponse:
    return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, exc.status)
