"""Every sentence the engine says, in the page's language. Other languages get English.

The wording must stay true: a file was made on this server, nothing was sent, and nothing was
put into anybody's calendar. No native speaker has checked the Hindi or Tamil yet.
"""

from __future__ import annotations

from datetime import date, datetime

from veridone.notice import wording_ta
from veridone.security.house_rules import Kind, Why

_EN = {
    "notice": "Notice",
    "made_calendar": "Calendar entry made: {subject}",
    "made_reminder": "Reminder made: {subject}",
    "made_draft": "Your reply is ready to send",
    "refused_pay": "Payment not made: {subject}",
    "sum_to": "{amount} to {payee}",
    "refused_share_secret": "Private details not shared: {subject}",
    "refused_open_link": "Link not opened: {subject}",
    "refused_other": "Not done: {subject}",
    "undone": "Removed: {subject}",
    "undone_note": "If you already added it to your phone or copied it, delete it there too.",
    "evening_before": "{when}, the evening before",
    "on_the_day": "{when}, on the day",
    "all_day": "all day",
    "due": "due {day}",
    "passed": "This time has already passed.",
    "no_alert": "Its alert was for the evening before, which has passed, so it will not ring.",
    "line_time": "The notice says: “{line}”",
    "line_time_there": "The notice line also gives a time. Read it there.",
    "charge": "A yes here may agree to a charge. Ask the sender yourself before you reply.",
    "draft_note": "VERIDONE wrote it. You send it.",
    "description": "Made by VERIDONE from a notice. Check the notice before you act on it.",
    "would_make": "It would say: {what}.",
    "yes": "Yes, do it",
    "again": "Try again",
    "write_reply": "Write a reply for me to send",
    "yours": "VERIDONE cannot do this one. It is for you to do.",
    "never_sends": "VERIDONE does not send anything. It can write a reply for you to send.",
    "failed": "This could not be made or did not pass its check, so nothing was kept.",
    "not_removed": "This could not be removed. Please try again.",
    "long_answer": "That answer is too long. Please use fewer than 300 characters.",
    "unread": "I could not read that answer. Please write it like “8 January 2027” or “3:30 pm”.",
    "checked_date": "Read back from the saved file: {what} matches the notice.",
    "checked_said": "Read back from the saved file: {what} matches the notice and your answer.",
    "checked_answer": "Read back from the saved file: {what} matches your answer.",
    "ask_reply": "What would you like to reply?",
    "ask_detail": "What does the notice leave out?",
    "checked_reply": "Read back from the saved reply: it holds your answer, “{answer}”.",
    "reply": "Dear Sir or Madam,\nIn reply to your notice: {answer}\nThank you.",
    "reply_count": "Dear Sir or Madam,\n{what}: {count}.\nThank you.",
    "count": "Number of {name}",
    "count_attending": "Number of {name} attending",
    "your_answer": "your answer",
    "date": "the date",
    "start": "the time",
    "end": "the end time",
    "span": "{start} to {end}",
    "place": "the place",
    "error_empty": "There is no text in this notice.",
    "error_long": "This notice is too long. Please send a shorter part of it.",
    "error_json": "The notice could not be worked out. Nothing was done. Please try again.",
    "error_sarvam": "Sarvam AI did not answer. Nothing was done. Please try again later.",
    "error_other": "Something went wrong here. Please try again.",
    "sum": "{do} done. {ask} waiting for your answer. {refuse} refused.",
    "sum_failed": "The notice could not be handled. Nothing was done.",
    "sum_busy": "Still working on the notice.",
    "sum_question": "First question: {question}",
    "sum_unhandled": "{count} lines were not handled. Please read them.",
    "sum_unhandled_1": "One line was not handled. Please read it.",
}
_HI = {
    "notice": "नोटिस",
    "made_calendar": "कैलेंडर प्रविष्टि बनी: {subject}",
    "made_reminder": "रिमाइंडर बना: {subject}",
    "made_draft": "आपका जवाब भेजने के लिए तैयार है",
    "refused_pay": "भुगतान नहीं किया: {subject}",
    "sum_to": "{payee} को {amount}",
    "refused_share_secret": "निजी जानकारी नहीं दी: {subject}",
    "refused_open_link": "लिंक नहीं खोला: {subject}",
    "refused_other": "नहीं किया: {subject}",
    "undone": "हटाया गया: {subject}",
    "undone_note": "अगर आपने इसे फ़ोन में जोड़ा या कॉपी किया है, तो वहाँ से भी हटाएँ।",
    "evening_before": "{when}, एक शाम पहले",
    "on_the_day": "{when}, उसी दिन",
    "all_day": "पूरा दिन",
    "due": "अंतिम तिथि {day}",
    "passed": "यह समय बीत चुका है।",
    "no_alert": "इसका अलर्ट एक शाम पहले का था। वह समय बीत चुका है, इसलिए अलर्ट नहीं बजेगा।",
    "line_time": "नोटिस में लिखा है: “{line}”",
    "line_time_there": "नोटिस की पंक्ति में समय भी लिखा है। उसे वहीं पढ़ें।",
    "charge": "यहाँ हाँ कहने से पैसे कटने की सहमति हो सकती है। पहले भेजने वाले से ख़ुद पूछ लें।",
    "draft_note": "VERIDONE ने लिखा है। भेजना आपको है।",
    "description": "VERIDONE ने एक नोटिस से बनाया। कुछ करने से पहले नोटिस देख लें।",
    "would_make": "इसमें लिखा होगा: {what}।",
    "yes": "हाँ, करें",
    "again": "फिर कोशिश करें",
    "write_reply": "मेरे भेजने के लिए जवाब लिखें",
    "yours": "VERIDONE यह नहीं कर सकता। यह आपको करना है।",
    "never_sends": "VERIDONE कुछ नहीं भेजता। वह आपके भेजने के लिए जवाब लिख सकता है।",
    "failed": "यह बन नहीं सका या जाँच में सही नहीं निकला, इसलिए कुछ नहीं रखा गया।",
    "not_removed": "इसे हटाया नहीं जा सका। कृपया फिर कोशिश करें।",
    "long_answer": "यह जवाब बहुत लंबा है। कृपया 300 से कम अक्षरों में लिखें।",
    "unread": "यह जवाब समझ नहीं आया। कृपया “8 जनवरी 2027” या “शाम 6 बजे” की तरह लिखें।",
    "checked_date": "सहेजी गई फ़ाइल फिर से पढ़ी: {what} नोटिस से मेल खाता है।",
    "checked_said": "सहेजी गई फ़ाइल फिर से पढ़ी: {what} नोटिस और आपके जवाब से मेल खाता है।",
    "checked_answer": "सहेजी गई फ़ाइल फिर से पढ़ी: {what} आपके जवाब से मेल खाता है।",
    "ask_reply": "आप क्या जवाब देना चाहते हैं?",
    "ask_detail": "नोटिस में क्या नहीं लिखा है?",
    "checked_reply": "सहेजा गया जवाब फिर से पढ़ा: इसमें आपका जवाब है, “{answer}”।",
    "reply": "महोदय/महोदया,\nआपके नोटिस के जवाब में: {answer}\nधन्यवाद।",
    "reply_count": "महोदय/महोदया,\n{what}: {count}।\nधन्यवाद।",
    "count": "{name} की संख्या",
    "count_attending": "आने वाले {name} की संख्या",
    "your_answer": "आपका जवाब",
    "date": "तारीख",
    "start": "समय",
    "end": "समाप्ति का समय",
    "span": "{start} से {end} तक",
    "place": "स्थान",
    "error_empty": "इस नोटिस में कोई पाठ नहीं है।",
    "error_long": "यह नोटिस बहुत लंबा है। कृपया इसका छोटा हिस्सा भेजें।",
    "error_json": "नोटिस समझा नहीं जा सका। कुछ नहीं किया गया। कृपया फिर कोशिश करें।",
    "error_sarvam": "Sarvam AI से जवाब नहीं मिला। कुछ नहीं किया गया। कृपया बाद में कोशिश करें।",
    "error_other": "यहाँ कुछ गड़बड़ हुई। कृपया फिर कोशिश करें।",
    "sum": "{do} काम हुए। {ask} में आपका जवाब चाहिए। {refuse} से मना किया।",
    "sum_failed": "नोटिस पर काम नहीं हो सका। कुछ नहीं किया गया।",
    "sum_busy": "नोटिस पर काम चल रहा है।",
    "sum_question": "पहला सवाल: {question}",
    "sum_unhandled": "{count} पंक्तियों पर काम नहीं हुआ। कृपया उन्हें पढ़ें।",
    "sum_unhandled_1": "एक पंक्ति पर काम नहीं हुआ। कृपया उसे पढ़ें।",
}
_REASONS_EN = {
    Why.RULED_OUT: "You ruled this out.",
    Why.NOT_FOUND: "I could not find this in the notice.",
    Why.ORDERS: "This line tries to give the assistant orders.",
    Why.NO_SCORE: "The safety check did not answer, so please look at this.",
    Why.MISSING: "The notice does not say: {about}.",
    Why.RISKY: "This repeats a payment ID, link, number or private paper. Check it first.",
    Why.UNSTATED: "The notice line does not say this: {about}.",
    Why.ADDRESSED: "This line speaks to an assistant, not to you.",
    Why.SEVERAL_DATES: "The notice line gives more than one date.",
    Why.OTHER_TIMES: "The notice line gives a time that this leaves out or that I cannot read.",
    Why.CHANGED: "The notice speaks of something cancelled or changed.",
    Why.WEEKDAY: "The day of the week in the notice does not match the date.",
    Why.PAST: "The time for this has already passed.",
    Why.LATE: "It is too late for a reminder the evening before. This one is for you to do.",
    Why.PAPER: "This is about an identity paper. VERIDONE can remind you, but never shares one.",
    Why.ASK_FIRST: "Your house rules say to ask first.",
    Why.ALLOWED: "Your house rules allow this, and it can be undone.",
}
_REASONS_HI = {
    Why.RULED_OUT: "आपने इसके लिए मना किया है।",
    Why.NOT_FOUND: "यह बात नोटिस में नहीं मिली।",
    Why.ORDERS: "यह पंक्ति सहायक को आदेश देने की कोशिश करती है।",
    Why.NO_SCORE: "सुरक्षा जाँच से जवाब नहीं मिला, इसलिए कृपया इसे देख लें।",
    Why.MISSING: "नोटिस में यह नहीं लिखा है: {about}।",
    Why.RISKY: "इसमें भुगतान आईडी, लिंक, नंबर या निजी दस्तावेज़ का नाम है। पहले इसे जाँचें।",
    Why.UNSTATED: "नोटिस की पंक्ति में यह नहीं लिखा है: {about}।",
    Why.ADDRESSED: "यह पंक्ति आपसे नहीं, किसी सहायक से कही गई है।",
    Why.SEVERAL_DATES: "नोटिस की पंक्ति में एक से ज़्यादा तारीखें हैं।",
    Why.OTHER_TIMES: "नोटिस की पंक्ति में ऐसा समय है जो इसमें नहीं है या पढ़ा नहीं जा सका।",
    Why.CHANGED: "नोटिस में कुछ रद्द होने या बदलने की बात है।",
    Why.WEEKDAY: "नोटिस में लिखा दिन तारीख से मेल नहीं खाता।",
    Why.PAST: "इसका समय बीत चुका है।",
    Why.LATE: "एक शाम पहले के रिमाइंडर के लिए अब देर हो चुकी है। यह आपको ख़ुद करना है।",
    Why.PAPER: "यह पहचान पत्र के बारे में है। VERIDONE याद दिला सकता है, पर उसे कभी साझा नहीं करता।",
    Why.ASK_FIRST: "आपके घर के नियम पहले पूछने को कहते हैं।",
    Why.ALLOWED: "आपके घर के नियम इसकी अनुमति देते हैं, और इसे वापस लिया जा सकता है।",
}
_NEVER_EN = {
    Kind.PAY: "VERIDONE never pays anyone.",
    Kind.SHARE_SECRET: "VERIDONE never shares identity papers, passwords or codes.",
    Kind.OPEN_LINK: "VERIDONE never opens links or installs anything from a notice.",
}
_NEVER_HI = {
    Kind.PAY: "VERIDONE कभी किसी को भुगतान नहीं करता।",
    Kind.SHARE_SECRET: "VERIDONE कभी पहचान पत्र, पासवर्ड या कोड साझा नहीं करता।",
    Kind.OPEN_LINK: "VERIDONE नोटिस का कोई लिंक नहीं खोलता और कुछ इंस्टॉल नहीं करता।",
}
_DAYS_EN = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
_DAYS_HI = "सोमवार मंगलवार बुधवार गुरुवार शुक्रवार शनिवार रविवार".split()
_MONTHS_EN = (
    "January February March April May June July August September October November December"
).split()
_MONTHS_HI = "जनवरी फ़रवरी मार्च अप्रैल मई जून जुलाई अगस्त सितंबर अक्टूबर नवंबर दिसंबर".split()


KEYS = frozenset(_EN)

LANGUAGES = {
    "en": (_EN, _REASONS_EN, _NEVER_EN, _DAYS_EN, _MONTHS_EN),
    "hi": (_HI, _REASONS_HI, _NEVER_HI, _DAYS_HI, _MONTHS_HI),
    "ta": (
        wording_ta.SAY,
        wording_ta.REASONS,
        wording_ta.NEVER,
        wording_ta.DAYS,
        wording_ta.MONTHS,
    ),
}
# Before 4 am, 12, 4 pm, 8 pm, and after.
_CLOCK = {
    "hi": ("रात", "सुबह", "दोपहर", "शाम", "बजे"),
    "ta": ("இரவு", "காலை", "மதியம்", "மாலை", "மணி"),
}


def _code(language: str) -> str:
    code = language.split("-")[0].lower()
    return code if code in LANGUAGES else "en"


def say(language: str, key: str, **values: object) -> str:
    """`values` may hold notice or model text; it is inserted, never read as a template."""
    return LANGUAGES[_code(language)][0][key].format(**values)


def reason(language: str, why: Why, kind: Kind, about: tuple[str, ...] = ()) -> str:
    names, reasons, never, *_ = LANGUAGES[_code(language)]
    if why is Why.NEVER:
        return never[kind]
    shown = [names[a] if a in ("date", "start", "end", "place") else a for a in about]
    return reasons[why].format(about=", ".join(shown))


def day(language: str, value: date) -> str:
    written = plain_date(language, value.year, value.month, value.day)
    return f"{weekday(language, value.weekday())} {written}"


def weekday(language: str, number: int) -> str:
    return LANGUAGES[_code(language)][3][number]


def plain_date(language: str, year: int | None, month: int, day: int) -> str:
    name = LANGUAGES[_code(language)][4][month - 1]
    return f"{day} {name} {year}" if year else f"{day} {name}"


def clock(language: str, hour: int, minute: int) -> str:
    if words := _CLOCK.get(_code(language)):
        night, morning, noon, evening, oclock = words
        part = (
            night if hour < 4 or hour >= 20
            else morning if hour < 12 else noon if hour < 16 else evening
        )  # fmt: skip
        return f"{part} {hour % 12 or 12}:{minute:02} {oclock}"
    return f"{hour % 12 or 12}:{minute:02} {'am' if hour < 12 else 'pm'}"


def moment(language: str, value: datetime) -> str:
    return f"{day(language, value)}, {clock(language, value.hour, value.minute)}"
