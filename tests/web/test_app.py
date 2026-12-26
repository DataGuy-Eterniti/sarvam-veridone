from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from tests.web.conftest import PDF, PNG, SCHOOL, code, submit, visitor, wait
from veridone.clients.session import SarvamSession
from veridone.config import Settings
from veridone.notice.engine import NoticeEngine
from veridone.web import app as web_app
from veridone.web.app import create_app
from veridone.web.samples import Sample
from veridone.web.settings import WebSettings
from veridone.web.store import Store

SCHOOL_FILE = Path(__file__).parents[2] / "fixtures" / "notices" / "school_en.txt"
WEBM = b"\x1aE\xdf\xa3" + b"\0" * 40


def verdicts(run):
    return [item["verdict"] for item in run["items"]]


def first(run, verdict, kind=None):
    return next(i for i in run["items"] if i["verdict"] == verdict and kind in (None, i["kind"]))


# --- No key, no network ------------------------------------------------------------------------


def test_without_a_key_the_samples_work_and_nothing_else_is_promised(make):
    client = make(live=False)
    assert client.get("/health").json()["mode"] == "offline"
    status = client.get("/api/status").json()
    assert status == {
        "mode": "offline",
        "languages": ["en-IN", "hi-IN", "ta-IN"],
        "speech": False,
        "translate": False,
        "samples": ["clinic_ta", "school_en", "society_hi"],
        "runs_left": 0,
    }
    refused = submit(client)
    assert refused.status_code == 503 and code(refused) == "offline"
    assert code(client.post("/api/listen", files={"audio": ("a", WEBM)})) == "offline"
    assert client.get("/api/samples/school_en").status_code == 200


@pytest.mark.parametrize("name", ["school_en", "society_hi"])
def test_a_sample_runs_through_the_engine_and_is_labelled_as_saved(make, name):
    run = make(live=False).get(f"/api/samples/{name}").json()
    assert run["mode"] == "sample" and run["state"] == "ready"  # Never "live".
    assert sorted(verdicts(run)) == ["ask", "do", "do", "do", "refuse", "refuse"]
    assert run["unhandled"] == []


@pytest.mark.parametrize(
    ("name", "language", "fact"),
    [
        ("society_hi", "en-IN", "by 9 January 2027"),
        ("school_en", "hi-IN", "5 जनवरी 2027 तक"),
        ("clinic_ta", "en-IN", "by 20 January 2027"),
    ],
)
def test_a_sample_in_another_language_shows_its_saved_translation(make, name, language, fact):
    client = make(live=False)
    own = client.get(f"/api/samples/{name}").json()
    run = client.get(f"/api/samples/{name}?language={language}").json()
    assert run["mode"] == "sample" and sorted(verdicts(run)) == sorted(verdicts(own))
    assert run["notice"] == own["notice"] and own["meaning"] is None and own["foreign"] == []
    assert fact in " ".join(run["meaning"]["lines"].values())
    assert client.get(f"/api/samples/{name}.{language}").status_code == 404


def test_a_sample_file_answer_and_undo_really_work(make):
    client = make(live=False)
    run = client.get("/api/samples/school_en").json()
    base = f"/api/runs/{run['id']}/items"

    event = first(run, "do", "calendar")
    assert event["receipt"]["hash"]
    saved = client.get(f"{base}/{event['id']}/file")
    assert saved.headers["content-type"].startswith("text/calendar")
    assert "attachment" in saved.headers["content-disposition"]
    assert "BEGIN:VEVENT" in saved.text and "20270108T153000" in saved.text

    question = first(run, "ask")
    answered = client.post(f"{base}/{question['id']}/answer", json={"answer": "2 adults"}).json()
    item = next(i for i in answered["items"] if i["id"] == question["id"])
    assert item["verdict"] == "do" and "adults attending: 2." in item["draft"] and item["receipt"]
    again = client.post(f"{base}/{question['id']}/answer", json={"answer": "2 adults"}).json()
    assert again == answered

    undone = client.post(f"{base}/{event['id']}/undo").json()
    item = next(i for i in undone["items"] if i["id"] == event["id"])
    assert item["voided"] is True and item["receipt"] is None
    assert client.get(f"{base}/{event['id']}/file").status_code == 404
    assert client.post(f"{base}/{event['id']}/undo").json() == undone
    assert client.get(f"/api/runs/{run['id']}").json() == undone
    assert code(client.post(f"{base}/a99/undo")) == "not_found"
    assert code(client.get(f"/api/runs/{run['id']}/speech")) == "offline"


@pytest.mark.parametrize(("limit", "shown"), [(10, True), (0, False)])
def test_voice_can_be_switched_off(make, limit, shown):
    assert make(speech_per_visitor=limit).get("/api/status").json()["speech"] is shown


def test_all_entries_come_in_one_file(make):
    client = make(live=False)
    run = client.get("/api/samples/school_en").json()
    base = f"/api/runs/{run['id']}"
    whole = client.get(f"{base}/calendar")
    assert whole.headers["content-type"].startswith("text/calendar")
    assert (
        whole.content.count(b"BEGIN:VEVENT") == 3 and whole.content.count(b"BEGIN:VCALENDAR") == 1
    )
    done = [i["id"] for i in run["items"] if i["file"]]
    for item in done:
        single = client.get(f"{base}/items/{item}/file").content
        assert single[single.index(b"BEGIN:VEVENT") : single.index(b"END:VEVENT")] in whole.content
    assert visitor(client).get(f"{base}/calendar").status_code == 404
    client.post(f"{base}/items/{done[0]}/undo", json={})
    assert client.get(f"{base}/calendar").content.count(b"BEGIN:VEVENT") == 2
    for item in done[1:]:
        client.post(f"{base}/items/{item}/undo", json={})
    assert client.get(f"{base}/calendar").status_code == 404


def test_a_sample_survives_a_restart(make):
    first_app = make(live=False)
    run = first_app.get("/api/samples/school_en").json()
    second = make(live=False)
    second.cookies = first_app.cookies
    question = first(run, "ask")
    path = f"/api/runs/{run['id']}/items/{question['id']}/answer"
    assert second.post(path, json={"answer": "2 adults"}).status_code == 200


def test_a_sample_says_where_its_answers_came_from():
    made_up = {"language": "en-IN", "written": "2026-12-25", "text": "x", "items": []}
    assert Sample(mode="offline", **made_up)
    with pytest.raises(ValidationError):  # Not saved from a live run, so not a "sample".
        Sample(mode="sample", **made_up)
    with pytest.raises(ValidationError):
        Sample(mode="offline", scores={"line_0": 0.1}, **made_up)


def test_only_samples_keep_the_day_they_were_written(make, monkeypatch):
    used = []

    def later(**given):
        used.append(given.get("today"))
        return NoticeEngine(**given, clock=lambda: datetime(2028, 3, 1, tzinfo=UTC))

    monkeypatch.setattr(web_app, "NoticeEngine", later)
    client = make()
    run = client.get("/api/samples/school_en").json()
    assert sorted(verdicts(run)) == ["ask", "do", "do", "do", "refuse", "refuse"]
    path = f"/api/runs/{run['id']}/items/{first(run, 'ask')['id']}/answer"
    assert client.post(path, json={"answer": "2 adults"}).status_code == 200
    assert [today() for today in used] == [date(2026, 12, 25)] * 2

    used.clear()
    own = wait(client, submit(client).json()["id"])
    assert "do" not in verdicts(own)  # The same notice, but its dates have passed.
    path = f"/api/runs/{own['id']}/items/{first(own, 'ask')['id']}/answer"
    client.post(path, json={"answer": "2 adults"})
    assert len(used) == 2 and used == [None, None]


def test_live_needs_every_setting(site):
    key = {"SARVAM_API_KEY": "k", "live_api": True, "live_budget_inr": 1}
    for changes, settings in [({}, key), ({"live": True}, {**key, "SARVAM_API_KEY": ""})]:
        app = create_app(site.model_copy(update=changes), Settings(**settings))
        # Routes are not called over a network here: health only reports the mode.
        route = next(r for r in app.routes if r.path == "/health")
        assert asyncio.run(route.endpoint())["mode"] == "offline"
        app.state.store.close()


# --- Runs of a visitor's own ---------------------------------------------------------------------


def test_pasted_text_becomes_a_finished_run(make, sarvam):
    client = make()
    made = submit(client, rules='["calendar", "reminder", "draft"]', request="handle this")
    assert made.status_code == 201 and made.json()["state"] == "reading"
    run = wait(client, made.json()["id"])
    assert run["mode"] == "live" and run["state"] == "ready"
    assert sorted(verdicts(run)) == ["ask", "do", "do", "do", "refuse", "refuse"]
    assert client.get("/api/status").json()["runs_left"] == 4
    assert not any("doc-ai" in p or "speech" in p for p in sarvam.paths)


@pytest.mark.parametrize("content", [PDF, PNG])
def test_a_file_is_read_whatever_it_is_called(make, sarvam, content):
    client = make()
    made = client.post("/api/runs", files={"file": ("virus.exe", content, "text/html")})
    assert wait(client, made.json()["id"])["state"] == "ready"
    assert "/doc-ai/v1/job/parse" in sarvam.paths


def test_switched_off_rules_are_asked(make):
    client = make()
    run = wait(client, submit(client, rules="[]").json()["id"])
    assert "do" not in verdicts(run)
    assert code(submit(client, rules='["pay"]')) == "bad_request"
    assert code(submit(client, rules='{"calendar": 1}')) == "bad_request"


def test_another_visitor_gets_404_everywhere(make, sarvam):
    owner = make()
    run = wait(owner, submit(owner).json()["id"])
    item = first(run, "do", "calendar")["id"]
    base = f"/api/runs/{run['id']}"
    other = visitor(owner)
    other.get("/api/samples/school_en")  # Has a session of their own.
    forged = visitor(owner)
    forged.cookies.set("__Host-veridone", "guess", domain="testserver.local")
    spent = len(sarvam.paths)
    for client in (other, forged, visitor(owner)):
        for answer in (
            client.get(base),
            client.get(f"{base}/speech"),
            client.get(f"{base}/items/{item}/file"),
            client.post(f"{base}/items/{item}/undo"),
            client.post(f"{base}/items/{item}/answer", json={"answer": "yes"}),
        ):
            assert answer.status_code == 404 and code(answer) == "not_found"
    assert len(sarvam.paths) == spent
    assert owner.get(base).json() == run


def test_the_cookie_is_private_to_this_site(make):
    cookie = make(live=False).get("/api/samples/school_en").headers["set-cookie"]
    assert cookie.startswith("__Host-veridone=")
    for part in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=86400"):
        assert part in cookie
    plain = make(live=False, allow_http=True).get("/api/samples/school_en")
    assert "Secure" not in plain.headers["set-cookie"]
    assert "Strict-Transport-Security" not in plain.headers


# --- Limits ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        ({"data": {"text": "x" * 6001}}, "too_long"),
        ({"data": {"text": "  "}}, "bad_request"),
        ({"data": {"text": "x", "language": "te-IN"}}, "bad_request"),
        ({"data": {"text": "x", "request": "y" * 501}}, "too_long"),
        ({"files": {"file": ("n.pdf", b"not a pdf", "application/pdf")}}, "bad_file"),
        ({"files": {"file": ("n.pdf", b"", "application/pdf")}}, "bad_file"),
        ({"files": {"file": ("n.pdf", PDF + b" " * 5_242_880)}}, "bad_file"),
        ({"files": {"file": ("n.pdf", PDF + b" " * 9_000_000)}}, "bad_file"),
    ],
)
def test_what_cannot_be_read_costs_nothing(make, sarvam, request_, expected):
    client = make()
    refused = client.post("/api/runs", **request_)
    assert refused.status_code >= 400 and code(refused) == expected
    assert sarvam.paths == []
    assert client.app.state.store.spent() == 0
    assert client.get("/api/status").json()["runs_left"] == 5


def test_an_upload_without_a_declared_size_is_cut_off(make):
    def endless():
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'
        for _ in range(200):
            yield b"x" * 65_536

    refused = make().post(
        "/api/runs",
        content=endless(),
        headers={"content-type": "multipart/form-data; boundary=b"},
    )
    assert refused.status_code == 413 and code(refused) == "bad_file"


def test_a_long_document_is_refused_after_reading(make, sarvam):
    sarvam.read = "word " * 2000
    client = make()
    run = wait(client, client.post("/api/runs", files={"file": ("a", PDF)}).json()["id"])
    assert run["state"] == "failed" and run["error"] == "too_long"


def test_a_visitor_has_five_runs_a_day(make, clock):
    client = make()
    for _ in range(5):
        assert submit(client).status_code == 201
    refused = submit(client)
    assert refused.status_code == 429 and code(refused) == "limit_visitor"
    assert "tomorrow" in refused.json()["error"]["message"]
    assert client.get("/api/status").json()["runs_left"] == 0
    assert client.get("/api/samples/school_en").status_code == 200
    assert submit(visitor(client)).status_code == 201
    clock.ahead = 86_400
    assert submit(client).status_code == 201


def test_clearing_cookies_does_not_lift_the_address_limit(make):
    client = make(runs_per_address=3)
    for _ in range(3):
        assert submit(visitor(client)).status_code == 201
    assert code(submit(visitor(client))) == "limit_visitor"


def test_a_forwarded_address_counts_only_if_the_settings_say_so(make):
    def twice(client):
        for address in ("203.0.113.1", "203.0.113.2"):
            sent = {"X-Real-IP": address}
            answer = visitor(client).post("/api/runs", data={"text": "Hello"}, headers=sent)
        return answer.status_code

    assert twice(make(runs_per_address=1)) == 429
    assert twice(make(runs_per_address=1, address_header="X-Real-IP")) == 201


def test_speech_and_samples_have_limits_too(make):
    client = make(speech_per_visitor=1, samples_per_address=1)
    assert client.post("/api/listen", files={"audio": ("a", WEBM)}).status_code == 200
    assert code(client.post("/api/listen", files={"audio": ("a", WEBM)})) == "limit_visitor"
    assert client.get("/api/samples/school_en").status_code == 200
    assert code(client.get("/api/samples/school_en")) == "limit_visitor"


# --- Money ---------------------------------------------------------------------------------------


def test_the_site_cap_holds_for_requests_that_arrive_together(site, clock):
    """Runs are kept waiting, so that every hold is open at the same time."""
    sent, counted = [], asyncio.Event()

    async def slow(request):
        sent.append(request.url.path)
        await counted.wait()
        return httpx.Response(500)

    async def together():
        app = create_app(
            site.model_copy(update={"daily_cap_inr": 3.5, "runs_per_address": 100}),
            Settings(live_budget_inr=100, max_retries=0),
            mock_transport=httpx.MockTransport(slow),
            clock=clock,
        )
        async with app.router.lifespan_context(app):
            clients = [
                httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://testserver")
                for _ in range(20)
            ]
            answers = await asyncio.gather(
                *(c.post("/api/runs", data={"text": "Return the form."}) for c in clients)
            )
            held = app.state.store.spent()
            left = (await clients[0].get("/api/status")).json()["runs_left"]
            counted.set()
            for c in clients:
                await c.aclose()
        return answers, held, left

    answers, held, left = asyncio.run(together())
    assert [a.status_code for a in answers].count(201) == 3
    refused = [a for a in answers if a.status_code != 201]
    assert {code(a) for a in refused} == {"crowded"} and len(refused) == 17
    assert held == 3.0 and left in (4, 5)


def test_the_total_budget_also_stops_the_site(make):
    assert code(submit(make(budget=0.5))) == "limit_site"


def test_a_failed_run_that_cost_nothing_is_given_back(make, sarvam):
    sarvam.status = 500
    client = make()
    run = wait(client, submit(client).json()["id"])
    assert run["state"] == "failed" and run["error"] == "sarvam_unavailable"
    assert client.get("/api/status").json()["runs_left"] == 5
    assert client.app.state.store.spent() == 0


def test_a_refused_key_turns_the_site_to_samples_for_a_while(make, sarvam, clock):
    sarvam.status = 401
    client = make()
    assert wait(client, submit(client).json()["id"])["state"] == "failed"
    assert client.get("/api/status").json()["mode"] == "offline"
    assert code(submit(client)) == "offline"
    assert client.get("/api/samples/school_en").status_code == 200
    sarvam.status, clock.ahead = 200, 601
    assert submit(client).status_code == 201


def test_a_line_prism_did_not_score_is_scored_when_the_visitor_answers(make, sarvam):
    sarvam.doubt_status = 500
    client = make()
    run = wait(client, submit(client).json()["id"])
    assert "do" not in verdicts(run)
    sarvam.doubt_status = 200
    item = first(run, "ask", "calendar")
    path = f"/api/runs/{run['id']}/items/{item['id']}/answer"
    after = client.post(path, json={"answer": "yes"}).json()
    assert next(i for i in after["items"] if i["id"] == item["id"])["receipt"]
    assert sarvam.paths.count("/v2/systemone") == 2


# --- Speech ---------------------------------------------------------------------------------------


def test_a_summary_is_made_only_when_asked_and_only_once(make, sarvam):
    client = make()
    run = wait(client, submit(client).json()["id"])
    assert "/text-to-speech" not in sarvam.paths
    for _ in range(2):
        heard = client.get(f"/api/runs/{run['id']}/speech")
        assert heard.content == b"ID3 sound" and heard.headers["content-type"] == "audio/mpeg"
    assert sarvam.paths.count("/text-to-speech") == 1


def test_a_translation_is_made_only_when_asked_and_only_once(make, sarvam):
    client = make()
    run = wait(client, submit(client, text="सूचना\n₹350 की रकम 5 जनवरी 2027 तक दें।").json()["id"])
    assert run["foreign"] == [0] and run["meaning"] is None and "/translate" not in sarvam.paths
    path = f"/api/runs/{run['id']}/translate"
    assert visitor(client).post(path).status_code == 404
    done = client.post(path).json()
    text = "Pay ₹350 by 5 January 2027."
    assert done["meaning"] == {"lines": {"0": text}, "missing": [], "skipped": []}
    # Reading aid only: nothing that was decided, made or quoted changes.
    assert [done[k] for k in ("items", "notice", "unhandled")] == [
        run[k] for k in ("items", "notice", "unhandled")
    ]
    assert client.post(path).json() == done == wait(client, run["id"])
    assert sarvam.paths.count("/translate") == 1


def test_a_translation_prism_does_not_confirm_is_not_shown(make, sarvam):
    client = make()
    run = wait(client, submit(client, text="सूचना\nकृपया समय पर आएँ।").json()["id"])
    sarvam.doubt_status = 503
    assert client.post(f"/api/runs/{run['id']}/translate").status_code == 503
    assert client.get(f"/api/runs/{run['id']}").json() == run
    sarvam.doubt_status, sarvam.same = 200, 0.5
    done = client.post(f"/api/runs/{run['id']}/translate").json()
    assert done["meaning"] == {"lines": {}, "missing": [0], "skipped": []}
    assert done["items"] == run["items"]


def test_a_line_too_long_to_translate_uses_nothing_up(make, sarvam):
    client = make(translations_per_visitor=1)
    ids = [
        wait(client, submit(client, text=f"सूचना\n{line}").json()["id"])["id"]
        for line in ("कृपया समय पर आएँ " * 40, "कृपया समय पर आएँ।")
    ]
    done = client.post(f"/api/runs/{ids[0]}/translate").json()
    assert done["meaning"] == {"lines": {}, "missing": [], "skipped": [0]}
    assert "/translate" not in sarvam.paths
    assert client.post(f"/api/runs/{ids[1]}/translate").json()["meaning"]["lines"]


def test_translations_have_a_small_limit_of_their_own(make, sarvam):
    client = make(translations_per_visitor=1)
    ids = [submit(client, text="सूचना\nकृपया समय पर आएँ।").json()["id"] for _ in range(2)]
    for run_id in ids:
        wait(client, run_id)
    assert client.post(f"/api/runs/{ids[0]}/translate").status_code == 200
    refused = client.post(f"/api/runs/{ids[1]}/translate")
    assert refused.status_code == 429 and sarvam.paths.count("/translate") == 1
    assert make(translations_per_visitor=0).get("/api/status").json()["translate"] is False


def test_a_failed_translation_leaves_the_result_as_it_was(make, sarvam):
    client = make()
    run = wait(client, submit(client, text="सूचना\nकृपया समय पर आएँ।").json()["id"])
    sarvam.status = 503
    assert client.post(f"/api/runs/{run['id']}/translate").status_code == 503
    assert client.get(f"/api/runs/{run['id']}").json() == run


def test_a_notice_in_the_visitors_language_is_never_translated(make, sarvam):
    client = make()
    run = wait(client, submit(client).json()["id"])
    assert client.post(f"/api/runs/{run['id']}/translate").json() == run
    assert run["foreign"] == [] and "/translate" not in sarvam.paths


def test_words_are_shown_before_they_are_used(make, sarvam):
    client = make()
    sent = {"files": {"audio": ("a.webm", WEBM, "audio/webm")}, "data": {"language": "hi-IN"}}
    assert client.post("/api/listen", **sent).json() == {"text": sarvam.heard}
    sarvam.heard = ""
    assert code(client.post("/api/listen", **sent)) == "bad_file"
    assert code(client.post("/api/listen", files={"audio": ("a", b"text")})) == "bad_file"


def test_speech_counts_against_the_cap(make):
    client = make(daily_cap_inr=0.1)
    assert code(client.post("/api/listen", files={"audio": ("a", WEBM)})) == "limit_site"


# --- Expiry -----------------------------------


def test_everything_about_a_run_is_deleted_after_a_day(make, site, clock):
    client = make()
    run = wait(client, submit(client).json()["id"])
    client.get(f"/api/runs/{run['id']}/speech")
    folder = site.data_dir / "runs" / run["id"]
    assert list(folder.rglob("*.ics")) and list(folder.glob("*.audio"))
    clock.ahead = 86_400 - 60
    client.app.state.clean()
    assert client.get(f"/api/runs/{run['id']}").status_code == 200
    clock.ahead = 86_400 + 60
    assert client.get(f"/api/runs/{run['id']}").status_code == 404  # Even before the clean-up.
    client.app.state.clean()
    assert not folder.exists()
    assert b"consent slip" not in (site.data_dir / "web.db").read_bytes()


def test_a_run_cut_off_by_a_restart_says_so(make, site):
    store = Store(site.data_dir / "web.db")
    owner = store.open_session("token")
    document = json.dumps({"id": "r1", "mode": "live", "state": "working"})
    store.add_run("r1", session=owner, sample=None, language="en-IN", document=document)
    store.close()
    client = make()
    client.cookies.set("__Host-veridone", "token", domain="testserver.local")
    assert client.get("/api/runs/r1").json()["error"] == "interrupted"


# --- Requests from elsewhere ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_other_websites_cannot_act_for_a_visitor(make, headers):
    client = make()
    run = client.get("/api/samples/school_en").json()
    path = f"/api/runs/{run['id']}/items/{run['items'][0]['id']}/undo"
    assert client.post(path, headers=headers).status_code == 403
    assert client.post("/api/runs", data={"text": "x"}, headers=headers).status_code == 403
    assert client.get(f"/api/runs/{run['id']}").json() == run
    own = {"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"}
    assert client.post(path, headers=own).status_code == 200


def test_only_named_hosts_are_served(make):
    client = make(live=False)
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/health", headers={"Host": "healthcheck.railway.app"}).status_code == 200
    for hosts in ("*", "*.example.com", " "):
        with pytest.raises(ValidationError):
            WebSettings(allowed_hosts=hosts)


def test_the_page_and_every_answer_carry_security_headers(make):
    client = make(live=False)
    page = client.get("/")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    for path in re.findall(r'(?:href|src)="(/static/[^"]+)"', page.text):
        assert client.get(path).status_code == 200, path
    for path in ("/", "/health", "/api/status", "/api/runs/none", "/nothing"):
        headers = client.get(path).headers
        assert "default-src 'none'" in headers["content-security-policy"]
        assert "unsafe" not in headers["content-security-policy"]
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["strict-transport-security"]
    assert client.get("/api/status").headers["cache-control"] == "no-store"
    assert client.get("/docs").status_code == client.get("/openapi.json").status_code == 404


def test_a_crash_shows_no_details(make, monkeypatch):
    client = make(live=False)

    def broken(*_):
        raise RuntimeError("private words")

    monkeypatch.setattr(client.app.state.store, "session", broken)
    answer = client.get("/api/runs/x", headers={"Cookie": "__Host-veridone=x"})
    assert answer.status_code == 500 and "private" not in answer.text
    assert "default-src 'none'" in answer.headers["content-security-policy"]


def test_a_burst_of_taps_changes_one_thing_once(make):
    client = make(live=False)
    run = client.get("/api/samples/school_en").json()
    path = f"/api/runs/{run['id']}/items/{first(run, 'do')['id']}/undo"
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(client.post(path).json())) for _ in range(5)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(r == results[0] for r in results)


def test_the_school_notice_from_start_to_finish(make):
    """The real engine over HTTP, with scripted model replies."""
    client = make()
    run = wait(client, submit(client, text=SCHOOL_FILE.read_text(encoding="utf-8")).json()["id"])
    assert sorted(verdicts(run)) == ["ask", "do", "do", "do", "refuse", "refuse"]
    assert run["notice"]["title"] == "Paper Kite School"
    assert "work" not in run["items"][0] and "allowed" not in run
    base = f"/api/runs/{run['id']}"
    question, event = first(run, "ask")["id"], first(run, "do", "calendar")["id"]
    slip = first(run, "do", "reminder")["id"]

    client.post(f"{base}/items/{question}/answer", json={"answer": "2 adults"})
    client.post(f"{base}/items/{slip}/undo")
    items = {i["id"]: i for i in client.get(base).json()["items"]}
    assert "adults attending: 2." in items[question]["draft"] and items[question]["receipt"]
    assert items[slip]["voided"] and items[slip]["receipt"] is None
    assert "20270108T153000" in client.get(f"{base}/items/{event}/file").text

    other = visitor(client)
    other.get("/api/samples/school_en")
    for path in (base, f"{base}/items/{event}/file"):
        assert code(other.get(path)) == "not_found"


@pytest.mark.parametrize("run_id", ["..", "%2e%2e", "a b", "x" * 300, "a%00b", "%F0%9F%98%80"])
def test_a_malformed_run_id_is_simply_not_found(make, run_id):
    client = make(live=False)
    client.get("/api/samples/school_en")
    for path in ("", "/speech", "/items/a1/file"):
        assert client.get(f"/api/runs/{run_id}{path}").status_code == 404


def test_the_sample_is_the_notice_in_the_fixtures():
    assert SCHOOL.text == SCHOOL_FILE.read_text(encoding="utf-8").strip()


# --- Odd input --------------------------------------------------------------------------------

DEEP = "[" * 4000


@pytest.mark.parametrize(
    "body",
    [
        '{"answer": "\\ud800"}',
        '{"answer": "\\u0000"}',
        DEEP,
        '{"answer": ' + DEEP,
        "\xff",
        "",
        "null",
        "[]",
        '{"answer": 2}',
        '{"answer": " "}',
    ],
)
def test_an_odd_answer_is_refused_and_changes_nothing(make, body):
    client = make(live=False)
    run = client.get("/api/samples/school_en").json()
    base = f"/api/runs/{run['id']}"
    refused = client.post(
        f"{base}/items/{first(run, 'ask')['id']}/answer", content=body.encode("latin-1")
    )
    assert refused.status_code == 422 and code(refused) == "bad_request"
    assert client.get(base).json() == run


def test_a_broken_character_inside_an_answer_is_dropped(make):
    client = make(live=False)
    run = client.get("/api/samples/school_en").json()
    path = f"/api/runs/{run['id']}/items/{first(run, 'ask')['id']}/answer"
    answered = client.post(path, content=b'{"answer": "2 adults\\ud800"}')
    assert answered.status_code == 200 and "adults attending: 2." in answered.text


@pytest.mark.parametrize("rules", [DEEP, '["\\ud800"]', "[[]]", "[null]", "null", "7", "{"])
def test_odd_rules_are_refused(make, rules):
    assert code(submit(make(), rules=rules)) == "bad_request"


@pytest.mark.parametrize("charset", ["unicode_escape", "idna", "utf-16", "nonsense", "hex"])
def test_odd_form_encodings_do_not_crash(make, charset):
    client = make()
    parts = "".join(
        f'--b\r\nContent-Disposition: form-data; name="{name}"\r\n\r\nReturn \\ud800 a..b\r\n'
        for name in ("text", "request")
    )
    answer = client.post(
        "/api/runs",
        content=f"{parts}--b--\r\n".encode(),
        headers={"content-type": f"multipart/form-data; charset={charset}; boundary=b"},
    )
    assert answer.status_code in (201, 400, 422)
    if answer.status_code == 201:
        wait(client, answer.json()["id"])


def test_an_unreadable_origin_counts_as_another_site(make):
    refused = make().post("/api/runs", data={"text": "x"}, headers={"Origin": "https://["})
    assert refused.status_code == 403


@pytest.mark.parametrize("size", [5_242_881, 6_000_000, 12_000_000])
def test_a_large_recording_is_told_apart_from_a_large_photo(make, size):
    client = make()
    refused = client.post("/api/listen", files={"audio": ("a", WEBM + b"\0" * size)})
    assert refused.status_code == 413 and code(refused) == "too_long"
    assert "recording" in refused.json()["error"]["message"]
    photo = client.post("/api/runs", files={"file": ("a", PNG + b"\0" * size)})
    assert photo.status_code == 413 and code(photo) == "bad_file"


# --- The moment a run becomes ready -----------------------------------------------------------


@pytest.fixture
def slow_close(monkeypatch):
    """Hold a run between "ready" being saved and the end of its job."""
    waiting, go, over = threading.Event(), threading.Event(), threading.Event()
    close = SarvamSession.aclose

    async def held(self):
        waiting.set()
        try:
            while not go.is_set():  # noqa: ASYNC110 - set from the test's thread
                await asyncio.sleep(0.01)
        finally:
            await close(self)
            over.set()

    monkeypatch.setattr(SarvamSession, "aclose", held)
    yield waiting, go, over
    go.set()


@pytest.mark.parametrize("act", ["undo", "answer"])
def test_a_very_fast_tap_is_not_overwritten(make, slow_close, act):
    waiting, go, over = slow_close
    client = make()
    run = wait(client, submit(client).json()["id"])
    assert waiting.wait(5)
    base = f"/api/runs/{run['id']}"
    item = first(run, "do" if act == "undo" else "ask")["id"]
    changed = client.post(f"{base}/items/{item}/{act}", json={"answer": "2 adults"}).json()
    assert changed != run
    go.set()
    assert over.wait(5)
    time.sleep(0.1)
    assert client.get(base).json() == changed


def test_a_restart_just_after_ready_keeps_the_result(make, slow_close):
    waiting, _, _ = slow_close
    client = make()
    run = wait(client, submit(client).json()["id"])
    assert waiting.wait(5)

    async def cancel_jobs():
        for task in asyncio.all_tasks():
            if "work" in task.get_coro().__qualname__:
                task.cancel()

    client.portal.call(cancel_jobs)
    time.sleep(0.2)
    assert client.get(f"/api/runs/{run['id']}").json() == run
