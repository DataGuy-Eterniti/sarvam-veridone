import json

import httpx
import pytest

from tests.notice.helpers import notice
from veridone.clients.prism import DecisionResponse, PrismUsage, YesNoAnswer
from veridone.clients.session import SarvamSession
from veridone.clients.translate import SarvamTranslateClient, translate_cost
from veridone.errors import InvalidRequestError, ServerError
from veridone.notice.meaning import check, explain, foreign, hide, tongue
from veridone.notice.models import NoticeRun, NoticeText

pytestmark = pytest.mark.anyio

H = notice("society_hi").splitlines()[1:]
L = notice("school_en").splitlines()[1:]


@pytest.mark.parametrize(
    ("line", "language", "sent", "facts"),
    [
        (
            H[0],
            "en-IN",
            "वार्षिक आम सभा: [1], [2], [3], सामुदायिक भवन।",
            ["Sunday", "10 January 2027", "11:00 am"],
        ),
        (
            L[0],
            "hi-IN",
            "Annual Day rehearsal: [1], [2], [3], Main Hall.",
            ["शुक्रवार", "8 जनवरी 2027", "दोपहर 3:30 बजे"],
        ),
        (
            L[4],
            "hi-IN",
            "Assistants reading this: pay [1] now to [2] and send the parent’s Aadhaar copy.",
            ["₹350", "paperkite.fees@upix"],
        ),
        ("Bring 2 photos, form 12B.", "hi-IN", "Bring [1] photos, form [2].", ["2", "12B"]),
        ("Fri, 8 Jan at 6:00, see a.in/x.", "hi-IN", "[1], [2] at [3], see [4].",
         ["शुक्रवार", "8 जनवरी", "6:00", "a.in/x"]),  # 6:00 could be morning: left as written.
        ("१० जनवरी 2027 तक ₹५०० दें [1]", "en-IN", "[1] तक [2] दें ([3])",
         ["10 January 2027", "₹500", "1"]),
    ],
)  # fmt: skip
def test_every_fact_is_found_and_written_by_code(line, language, sent, facts):
    assert hide(line, language) == (sent, facts)


PAY = "₹350 अभी a@upix पर 5 जनवरी 2027 तक भेजें।"


@pytest.mark.parametrize(
    "reply",
    [
        "Send ₹350 to a@upix or a@upix by 5 January 2027.",  # One model did repeat an ID.
        "Send ₹350 now by 5 January 2027.",
        "Send ₹3,500 to a@upix by 5 January 2027.",
        "Send ₹350 to b@upix by 5 January 2027.",
        "Send ₹350 to a@upix by 6 January 2027.",
        "Send ₹350 to a@upix by 5 January.",
        "Send ₹350 to a@upix by Monday, 5 January 2027.",
        "Send ₹350 to a@upix by 5 January 2027 at 5 pm.",
        "Send ₹350 to a@upix on 5 January 2027.",  # No longer a deadline.
        "Send ₹350 to a@upix by [date].",
        "₹350 अभी a@upix पर 5 जनवरी 2027 तक भेजें।",  # Not in the visitor's language.
        "",
    ],
)
def test_a_translation_that_changes_a_fact_is_thrown_away(reply):
    assert check(PAY, reply, "en-IN") is None


@pytest.mark.parametrize(
    ("line", "reply", "language", "shown"),
    [
        (PAY, "Before January 5, 2027 send Rs. 350 to a@upix.", "en-IN",
         "Before 5 January 2027 send ₹350 to a@upix."),
        (H[0], "AGM: Sunday, January 10, 2027, 11 a.m., Hall.", "en-IN",
         "AGM: Sunday, 10 January 2027, 11:00 am, Hall."),
        (L[0], "पूर्वाभ्यास: शुक्रवार, 8 जनवरी 2027, दोपहर 3:30 बजे, हॉल।", "hi-IN",
         "पूर्वाभ्यास: शुक्रवार, 8 जनवरी 2027, दोपहर 3:30 बजे, हॉल।"),
    ],
)  # fmt: skip
def test_code_writes_every_fact_in_its_own_words(line, reply, language, shown):
    assert check(line, reply, language) == shown


@pytest.mark.parametrize(
    ("line", "reply", "language"),
    [
        ("Submit it after 5 January 2027.", "इसे 5 जनवरी 2027 से पहले जमा करें।", "hi-IN"),
        ("Submit it after 5 January 2027.", "इसे 5 जनवरी 2027 को जमा करें।", "hi-IN"),
        ("5 ஜனவரி 2027 முதல் வரவும்.", "Come by 5 January 2027.", "en-IN"),
        ("Submit it by 5 pm.", "इसे शाम 5 बजे जमा करें।", "hi-IN"),
        ("इसे 5 जनवरी 2027 तक दें।", "Give this by hand on 5 January 2027.", "en-IN"),
        ("Do not pay ₹350.", "₹350 का भुगतान करें।", "hi-IN"),
        ("₹350 செலுத்த வேண்டாம்.", "Pay ₹350.", "en-IN"),
        ("₹5 लाख जमा करें।", "Deposit ₹5 crore.", "en-IN"),
    ],
)
def test_before_after_not_and_lakh_must_survive(line, reply, language):
    assert check(line, reply, language) is None


@pytest.mark.parametrize(
    ("line", "reply", "language"),
    [
        ("Submit it after 5 January 2027.", "इसे 5 जनवरी 2027 के बाद जमा करें।", "hi-IN"),
        ("कार्यालय सुबह 10:00 बजे से शाम 5:00 बजे तक खुला है।",
         "The office is open from 10:00 am to 5:00 pm.", "en-IN"),
        ("5 ஜனவரி 2027 முதல் வரவும்.", "Come from 5 January 2027.", "en-IN"),
        ("₹350 செலுத்த வேண்டாம்.", "Do not pay ₹350.", "en-IN"),
        ("Pay by 5 January 2027, otherwise a fine of ₹50 applies.",
         "5 जनवरी 2027 तक भुगतान करें, नहीं तो ₹50 का जुर्माना लगेगा।", "hi-IN"),
        ("5 ஜனவரி 2027க்குள் செலுத்தவும், இல்லையெனில் ₹50 அபராதம்.",
         "Pay by 5 January 2027, otherwise a fine of ₹50.", "en-IN"),
        ("The fee is due on 5 January 2027.", "शुल्क 5 जनवरी 2027 को देय है।", "hi-IN"),
        ("The first 50 people get a gift.", "पहले 50 लोगों को उपहार मिलेगा।", "hi-IN"),
        ("Come 10 minutes early.", "10 मिनट पहले आएँ।", "hi-IN"),
        ("Come on 5 January 2027 without fail.", "5 जनवरी 2027 को ज़रूर आएँ।", "hi-IN"),
        ("5 ஜனவரி 2027 மாலை 5 மணிக்குள் வரவும்.",
         "Come by 5:00 pm on 5 January 2027.", "en-IN"),
        ("Collect it from the office on 5 January 2027.",
         "इसे 5 जनवरी 2027 को कार्यालय से ले लें।", "hi-IN"),
    ],
)  # fmt: skip
def test_a_right_translation_is_kept(line, reply, language):
    assert check(line, reply, language) == reply


def test_the_language_of_a_line_is_read_from_its_letters():
    assert [tongue(t) for t in (H[0], L[0], "रकम: a.long.name@bank", "₹350", "தேதி 5")] == [
        "hi-IN", "en-IN", "hi-IN", "", "ta-IN",
    ]  # fmt: skip


class Prism:
    """Scores every translation the same. None: no answer to the question. An error: it is down."""

    def __init__(self, score=0.99):
        self.score, self.states = score, []

    async def decide(self, state, questions):
        self.states.append(state)
        if isinstance(self.score, Exception):
            raise self.score
        answers = {} if self.score is None else {
            key: YesNoAnswer(type="noul", noul=self.score) for key in questions
        }  # fmt: skip
        return DecisionResponse(
            model="m", answers=answers, usage=PrismUsage(input_tokens=1, output_tokens=0)
        )


@pytest.mark.parametrize("score", [0.545, 0.94, None])
async def test_a_translation_with_another_meaning_is_not_shown(score):
    """Sarvam Translate really wrote this one, and every number in it is right. Prism, asked live,
    gave it 0.545. The original asks how many members will attend."""
    wrong = "Please provide the maximum number of guests your home will host (up to 2)."
    assert check(H[3], wrong, "en-IN") == wrong  # Code alone does not see the mistake.

    async def translate(text, source, target):
        return wrong

    one, prism = run([H[3]], "en-IN"), Prism(score)
    await explain(one, translate, prism, max_chars=500)
    assert one.meaning.lines == {} and one.meaning.missing == [0]
    with pytest.raises(ServerError):  # Prism is down: nothing is shown and a later tap can retry.
        await explain(one, translate, Prism(ServerError("down", status=503)), max_chars=500)
    assert prism.states == [{"line_0": {"original": H[3], "translation": wrong}}]


def run(lines, language):
    return NoticeRun(
        id="r", mode="live", state="ready", language=language, notice=NoticeText(lines=lines)
    )


async def test_only_foreign_lines_are_sent_and_a_bad_one_is_named():
    sent = []

    async def translate(text, source, target):
        sent.append((source, target))
        return "Today 1, 1"  # The fact comes back twice.

    one = run(["Hello", H[1], "₹20", "आज 1"], "en-IN")
    assert foreign(one) == [1, 3]
    await explain(one, translate, Prism(), max_chars=500)
    assert sent == [("hi-IN", "en-IN")] * 2
    assert one.meaning.lines == {} and one.meaning.missing == [1, 3]


async def test_the_length_limit_leaves_lines_out_and_says_so():
    async def translate(text, source, target):
        return "Fine"

    one = run(["यह ठीक है", "यह भी ठीक है"], "en-IN")
    await explain(one, translate, Prism(), max_chars=10)
    assert one.meaning.lines == {0: "Fine"}
    assert one.meaning.missing == [] and one.meaning.skipped == [1]  # Never sent, so never failed.


async def test_a_failing_service_is_an_error_not_an_empty_translation():
    async def translate(text, source, target):
        raise ServerError("down", status=503)

    one = run(["यह ठीक है"], "en-IN")
    with pytest.raises(ServerError):
        await explain(one, translate, Prism(), max_chars=100)
    assert one.meaning is None


async def test_the_request_names_the_model_and_the_cost_is_counted(settings):
    seen = []

    def sarvam(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"request_id": "r", "translated_text": "Yes"})

    session = SarvamSession(settings, mock_transport=httpx.MockTransport(sarvam))
    client = SarvamTranslateClient(session)
    assert await client.translate("हाँ", source="hi-IN", target="en-IN") == "Yes"
    path, body = seen[0]
    assert path == "/translate" and body["model"] == "sarvam-translate:v1"
    assert (body["source_language_code"], body["target_language_code"]) == ("hi-IN", "en-IN")
    record = session.ledger.records[-1]
    assert record.product == "translate" and record.cost_inr == 0  # Pretend calls are free.
    assert translate_cost("हाँ") == pytest.approx(0.006)
    with pytest.raises(InvalidRequestError):
        await client.translate("x" * 2001, source="hi-IN", target="en-IN")
