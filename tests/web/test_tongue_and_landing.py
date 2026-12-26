"""The language of a notice, the recorded summaries, and what the landing page claims."""

from __future__ import annotations

import re

import httpx
import pytest

from tests.web.conftest import SCHOOL, submit, wait
from veridone.execution.receipts import AuditLog
from veridone.notice.engine import NoticeEngine
from veridone.web.app import STATIC
from veridone.web.samples import Script, load_samples

SAMPLES = load_samples()
HINDI = SAMPLES["society_hi"].text
TAMIL = SAMPLES["clinic_ta"].text


def decided(run):
    return [(i["kind"], i["verdict"], i["lines"]) for i in run["items"]]


def names(sarvam, language, script):
    sarvam.named = {"language_code": language, "script_code": script}


@pytest.mark.parametrize(
    ("text", "language", "script"),
    [(HINDI, "hi-IN", "Deva"), (TAMIL, "ta-IN", "Taml"), (SCHOOL.text, "en-IN", "Latn")],
)
def test_an_unchosen_language_follows_the_notice(make, sarvam, text, language, script):
    names(sarvam, language, script)
    client = make()
    run = wait(client, submit(client, text=text, chosen="no").json()["id"])
    assert (run["state"], run["language"]) == ("ready", language)
    assert sarvam.paths.count("/text-lid") == 1
    assert len(sarvam.asked_to_name) <= 150


@pytest.mark.parametrize("data", [{}, {"chosen": "yes"}, {"chosen": "no", "request": "no reply"}])
def test_a_chosen_language_is_never_second_guessed(make, sarvam, data):
    names(sarvam, "hi-IN", "Deva")
    client = make()
    run = wait(client, submit(client, text=HINDI, **data).json()["id"])
    assert run["language"] == "en-IN" and "/text-lid" not in sarvam.paths


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(403, json={"error": {"message": "no"}}),
        httpx.Response(402, json={"error": {"code": "insufficient_quota_error"}}),
        httpx.Response(500, json={}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"language_code": ["hi-IN"]}),
        httpx.Response(200, json={"language_code": None, "script_code": None}),
        httpx.Response(200, json={"language_code": "mr-IN", "script_code": "Deva"}),
        httpx.Response(200, json={"language_code": "hi-IN", "script_code": "Latn"}),
        httpx.Response(200, json={"language_code": "ta-IN", "script_code": "Taml"}),
        httpx.ReadTimeout("late"),
    ],
)
def test_a_failed_or_unsure_answer_changes_nothing(make, sarvam, reply):
    client = make()
    usual = wait(client, submit(client, text=HINDI).json()["id"])
    sarvam.named = reply
    run = wait(client, submit(client, text=HINDI, chosen="no").json()["id"])
    assert (run["state"], run["language"]) == ("ready", "en-IN")
    assert decided(run) == decided(usual)
    assert client.get("/api/status").json()["mode"] == "live"


def test_a_notice_in_two_scripts_is_left_alone(make, sarvam):
    names(sarvam, "hi-IN", "Deva")
    client = make()
    text = "School\nकल छुट्टी है।\nSchool is closed tomorrow."
    assert wait(client, submit(client, text=text, chosen="no").json()["id"])["language"] == "en-IN"


@pytest.mark.anyio
@pytest.mark.parametrize("name", sorted(SAMPLES))
async def test_the_language_never_changes_a_decision(tmp_path, name):
    """The same model answers, worked out in each language the check could pick."""
    sample = SAMPLES[name]
    results = []
    for language in ("en-IN", "hi-IN", "ta-IN"):
        audit = AuditLog(tmp_path / f"{language}.db")
        script = Script(sample)
        engine = NoticeEngine(
            chat=script,
            prism=script,
            audit=audit,
            folder=tmp_path / language,
            today=lambda: sample.written,
        )
        run = await engine.handle(sample.text, run_id="run1", mode="sample", language=language)
        results.append([(i.kind, i.verdict, i.lines, i.work.whys) for i in run.items])
        audit.close()
    assert results[0] and results[0] == results[1] == results[2]


# --- Recorded summaries ---------------------------------------------------------------------


@pytest.mark.parametrize("name", ["school_en", "society_hi"])
@pytest.mark.parametrize("language", ["en-IN", "hi-IN"])
def test_a_sample_plays_its_recording_and_never_pays(make, sarvam, name, language):
    client = make()
    run = client.get(f"/api/samples/{name}?language={language}").json()
    question = next(i for i in run["items"] if i["verdict"] == "ask")
    path = f"/api/runs/{run['id']}"
    for _ in range(2):
        heard = client.get(f"{path}/speech")
        assert run["recorded"] and heard.headers["content-type"] == "audio/mpeg"
        assert len(heard.content) > 5000
        answer = {"answer": "2"}
        run = client.post(f"{path}/items/{question['id']}/answer", json=answer).json()
    done = next(i for i in run["items"] if i["verdict"] == "do")
    run = client.post(f"{path}/items/{done['id']}/undo").json()
    # The recording would now say something untrue, so there is none.
    assert not run["recorded"] and client.get(f"{path}/speech").status_code == 503
    assert sarvam.paths == []


def test_a_visitors_own_notice_is_never_called_a_recording(make):
    client = make()
    assert wait(client, submit(client).json()["id"])["recorded"] is False


# --- The landing page -----------------------------------------------------------------------


def test_the_landing_page_tells_the_saved_run_as_it_was(make):
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    for line in SCHOOL.text.splitlines():
        assert line in raw
    assert HINDI.splitlines()[-1] in raw
    shown = [int(n) for n in re.findall(r'<meter[^>]*value="(\d+)"', raw)]
    assert shown == [round(100 * SCHOOL.scores[f"line_{n}"]) for n in range(5)]
    assert [i["kind"] for i in SCHOOL.items].count("pay") == 2  # "It suggested paying, twice."
    run = make(live=False).get("/api/samples/school_en").json()
    counts = [sum(i["verdict"] == v for i in run["items"]) for v in ("do", "ask", "refuse")]
    verdicts = raw[raw.index('class="list verdicts"') :].split("</ul>")[0]
    assert counts == [verdicts.count(f'<li class="{v}">') for v in ("do", "ask", "no")]


def test_the_two_pages_do_not_share_a_heading_and_load_only_local_files(make):
    client = make(live=False)
    headings = []
    for path in ("/", "/app.html"):
        reply = client.get(path)
        assert reply.status_code == 200
        headings.append(re.search(r"<h1[^>]*>(.*?)</h1>", reply.text, re.DOTALL)[1])
        files = re.findall(r'<(?:link|script)[^>]*(?:href|src)="([^"]+)"', reply.text)
        assert files and all(client.get(file).status_code == 200 for file in files)
        assert "style=" not in reply.text and "<script>" not in reply.text
    assert headings[1] == "Which notice shall I handle?" != headings[0]


def test_every_link_from_the_landing_page_leads_somewhere():
    raw = (STATIC / "index.html").read_text(encoding="utf-8")
    links = set(re.findall(r'href="/app\.html#sample/(\w+)"', raw))
    assert links and links <= set(SAMPLES)
    assert {SAMPLES[name].mode for name in links} == {"sample"}
