"""Speech adapter against a mock transport. No request leaves the process."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import struct
import time

import httpx
import pytest
from pydantic import SecretStr

from veridone.clients import speech
from veridone.clients.chat import SarvamChatClient
from veridone.clients.session import SarvamSession
from veridone.clients.speech import (
    LISTEN_PRICE_PER_MINUTE,
    SarvamSpeechClient,
    audio_seconds,
    listen_cost,
    speak_cost,
)
from veridone.errors import (
    BudgetExceededError,
    InsufficientCreditsError,
    InvalidRequestError,
    LiveExecutionHaltedError,
    RequestTimeoutError,
    ResponseFormatError,
)

pytestmark = pytest.mark.anyio

MP3 = b"ID3\x04" + bytes(20)
HEARD = {"request_id": "req_l", "transcript": " नमस्ते, आप कैसे हैं? ", "language_code": "hi-IN"}
SPOKEN = {"request_id": "req_s", "audios": [base64.b64encode(MP3).decode()]}


class Server:
    """Replies with one item every time and records requests."""

    def __init__(self, status, body):
        self.reply = (status, body)
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        status, body = self.reply
        if isinstance(body, type):
            raise body("simulated", request=request)
        return httpx.Response(status, json=body)


def session(settings, server):
    return SarvamSession(settings, mock_transport=httpx.MockTransport(server))


def live_session(settings, server, budget):
    """Live accounting over a transport that cannot reach the network."""
    s = SarvamSession(
        settings.model_copy(
            update={
                "sarvam_api_key": SecretStr("not-a-real-key"),
                "live_api": True,
                "live_budget_inr": budget,
            }
        )
    )
    s._http = httpx.AsyncClient(
        base_url="https://api.sarvam.ai", transport=httpx.MockTransport(server)
    )
    return s


# --- Recordings, built the way browsers write them -----------------------------------------


def element(name, body, *, unknown=False):
    size = b"\x01" + b"\xff" * 7 if unknown else struct.pack(">Q", len(body) | 1 << 56)
    return bytes.fromhex(name) + size + body


def webm(seconds, *, duration=None):
    """Chrome: unknown sizes, no duration in the header, 60 ms packets."""
    info = element("2ad7b1", (1_000_000).to_bytes(3, "big"))
    if duration is not None:
        info += element("4489", struct.pack(">d", duration * 1000))
    clusters = b""
    for start in range(0, round(seconds * 1000), 10_000):
        blocks = element("e7", start.to_bytes(4, "big"))
        for at in range(start, min(start + 10_000, round(seconds * 1000)), 60):
            blocks += element("a3", b"\x81" + struct.pack(">h", at - start) + b"\x80opus")
        clusters += element("1f43b675", blocks, unknown=True)
    segment = element("1549a966", info) + clusters
    return element("1a45dfa3", b"") + element("18538067", segment, unknown=True)


def box(name, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", len(body) + 8, name) + body


def mp4(seconds, *, fragmented):
    """Safari: AAC, 1024 ticks a frame. Fragmented files have no length in the header."""
    rate = 48_000
    frames = round(seconds * rate / 1024)
    whole = 0 if fragmented else round(seconds * 1000)
    mdhd = box(b"mdhd", struct.pack(">IIIIII", 0, 0, 0, rate, 0, 0))
    moov = box(
        b"moov",
        box(b"mvhd", struct.pack(">IIIII", 0, 0, 0, 1000, whole)),
        box(b"trak", box(b"mdia", mdhd)),
        box(b"mvex", box(b"trex", struct.pack(">IIIIII", 0, 1, 1, 1024, 0, 0))),
    )
    out = box(b"ftyp", b"iso5") + moov
    if fragmented:
        half = frames // 2
        by_default = box(b"trun", struct.pack(">II", 0, half))
        listed = box(
            b"trun",
            struct.pack(">II", 0x300, frames - half),
            struct.pack(">II", 1024, 99) * (frames - half),
        )
        for trun in (by_default, listed):
            out += box(b"moof", box(b"traf", box(b"tfhd", struct.pack(">II", 0, 1)), trun))
    return out + box(b"mdat", b"aac")


def ogg(seconds):
    def page(granule, body):
        head = struct.pack("<4sBBqIIIB", b"OggS", 0, 0, granule, 7, 0, 0, 1)
        return head + bytes([len(body)]) + body

    head = b"OpusHead\x01\x01" + struct.pack("<HIhB", 312, 48_000, 0, 0)
    end = round(seconds * 48_000) + 312
    return page(0, head) + page(0, b"OpusTags") + page(end // 2, b"a") + page(end, b"b")


def wav(seconds, *, streamed=False):
    data = bytes(round(seconds * 16_000) * 2)
    size = 0xFFFFFFFF if streamed else len(data)
    fmt = struct.pack("<HHIIHH", 1, 1, 16_000, 32_000, 2, 16)
    return (
        b"RIFF"
        + bytes(4)
        + b"WAVEfmt "
        + struct.pack("<I", 16)
        + fmt
        + (b"data" + struct.pack("<I", size) + data)
    )


@pytest.mark.parametrize(
    "audio",
    [
        webm(12),
        webm(12, duration=12),
        mp4(12, fragmented=True),
        mp4(12, fragmented=False),
        ogg(12),
        wav(12),
        wav(12, streamed=True),
    ],
    ids=["chrome", "webm-header", "safari", "mp4-header", "ogg", "wav", "wav-streamed"],
)
async def test_recording_length_is_read_from_the_file(audio):
    assert audio_seconds(audio) == pytest.approx(12, abs=0.07)


async def test_the_longer_of_header_and_packets_counts():
    assert audio_seconds(webm(28, duration=3)) == pytest.approx(28, abs=0.07)


@pytest.mark.parametrize("make", [webm, lambda s: mp4(s, fragmented=True), ogg, wav])
async def test_damaged_recordings_never_crash_the_length_check(make):
    audio = make(1)
    for cut in range(0, min(len(audio), 400)):
        audio_seconds(audio[:cut])
        audio_seconds(audio[:cut] + b"\xff\x00\xff" + audio[cut + 3 :])


# --- Prices --------------------------------------------------------------------------------


async def test_costs_follow_the_price_page():
    assert listen_cost(60) == pytest.approx(0.49)
    assert listen_cost(25) == pytest.approx(25 * LISTEN_PRICE_PER_MINUTE / 60)
    assert listen_cost(24.01) == listen_cost(25)  # Billed per second; part seconds go up.
    assert listen_cost(0) == 0
    assert speak_cost("x" * 1000) == pytest.approx(2.00)
    assert speak_cost("x") == pytest.approx(0.002)  # No rounding up to a block of 1,000.
    assert speak_cost("नमस्ते") == pytest.approx(6 * 0.002)
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            listen_cost(bad)


# --- Listen --------------------------------------------------------------------------------


async def test_listen_request_and_reply(settings):
    server = Server(200, HEARD)
    async with session(settings, server) as s:
        text = await SarvamSpeechClient(s).listen(
            webm(3), "audio/webm;codecs=opus", language="hi-IN"
        )
    assert text == "नमस्ते, आप कैसे हैं?"
    request = server.requests[0]
    assert str(request.url) == "https://api.sarvam.ai/speech-to-text"
    assert request.headers["content-type"].startswith("multipart/form-data")
    for field, value in (
        (b"model", b"saaras:v4"),
        (b"mode", b"transcribe"),
        (b"language_code", b"hi-IN"),
    ):
        assert b'name="' + field + b'"\r\n\r\n' + value in request.content
    assert b'name="file"; filename="speech.webm"\r\nContent-Type: audio/webm\r\n' in request.content
    record = s.ledger.records[0]
    assert (record.product, record.model, record.ok) == ("speech", "saaras:v4", True)
    assert (record.request_id, record.mode, record.cost_inr) == ("req_l", "mock", 0.0)


@pytest.mark.parametrize(
    ("audio", "content_type"),
    [
        (mp4(3, fragmented=True), "audio/mp4"),
        (ogg(3), "audio/ogg; codecs=opus"),
        (wav(3), "audio/wav"),
    ],
)
async def test_other_browser_formats_are_sent(settings, audio, content_type):
    server = Server(200, HEARD)
    async with session(settings, server) as s:
        await SarvamSpeechClient(s).listen(audio, content_type, language="en-IN")
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("audio", "content_type", "language", "code"),
    [
        (webm(26), "audio/webm", "hi-IN", "too_long"),
        (mp4(26, fragmented=True), "audio/mp4", "hi-IN", "too_long"),
        (ogg(25.5), "audio/ogg", "hi-IN", "too_long"),
        (b"", "audio/webm", "hi-IN", "bad_file"),
        (webm(1) + bytes(speech.MAX_LISTEN_BYTES), "audio/webm", "hi-IN", "bad_file"),
        (wav(1), "audio/webm", "hi-IN", "bad_file"),
        (wav(1), "text/html", "hi-IN", "bad_file"),
        (wav(1), "audio/wav", "fr-FR", None),
    ],
)
async def test_unusable_recordings_are_refused_before_sending(
    settings, audio, content_type, language, code
):
    server = Server(200, HEARD)
    async with session(settings, server) as s:
        with pytest.raises(InvalidRequestError) as caught:
            await SarvamSpeechClient(s).listen(audio, content_type, language=language)
        assert s.halted_by is None
    assert caught.value.code == code
    assert server.requests == []


async def test_listen_cost_is_held_and_kept(settings):
    async with live_session(settings, Server(200, HEARD), 1.0) as s:
        await SarvamSpeechClient(s).listen(wav(4.5), "audio/wav", language="en-IN")
        assert s.committed_inr == pytest.approx(listen_cost(5))
    assert not s.ledger.records[0].cost_is_upper_bound


async def test_unknown_length_holds_the_thirty_second_maximum(settings):
    unknown = ogg(3)[:-1]
    assert audio_seconds(unknown) is None
    async with live_session(settings, Server(200, HEARD), 1.0) as s:
        await SarvamSpeechClient(s).listen(unknown, "audio/ogg", language="en-IN")
        assert s.committed_inr == pytest.approx(0.245)
    assert s.ledger.records[0].cost_is_upper_bound


# --- Speak ---------------------------------------------------------------------------------


async def test_speak_request_and_reply(settings):
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        audio, content_type = await SarvamSpeechClient(s).speak("नमस्ते", language="hi-IN")
    assert (audio, content_type) == (MP3, "audio/mpeg")
    assert str(server.requests[0].url) == "https://api.sarvam.ai/text-to-speech"
    assert json.loads(server.requests[0].content) == {
        "text": "नमस्ते",
        "language_code": "hi-IN",
        "speaker": "aparna_hi_customer",
        "model": "bulbul:v4-flash",
        "output_audio_codec": "mp3",
    }
    assert s.ledger.records[0].request_id == "req_s"


@pytest.mark.parametrize("on_disk", [True, False])
async def test_a_replay_sends_and_costs_nothing(settings, tmp_path, on_disk):
    server = Server(200, SPOKEN)
    folder = tmp_path / "speech" if on_disk else None
    async with live_session(settings, server, 1.0) as s:
        client = SarvamSpeechClient(s, cache=folder)
        first = await client.speak("Done.", language="en-IN")
        spent = s.committed_inr
        assert spent == pytest.approx(speak_cost("Done."))
        if on_disk:
            client = SarvamSpeechClient(s, cache=folder)  # As after a restart.
        s.halted_by = InsufficientCreditsError("none left")
        assert await client.speak("Done.", language="en-IN") == first
        assert s.committed_inr == spent
        s.halted_by = None
        assert (len(server.requests), len(s.ledger.records)) == (1, 1)
        await client.speak("Done.", language="ta-IN")
        await client.speak("Done!", language="en-IN")
        assert len(server.requests) == 3


async def test_the_voice_and_model_are_part_of_the_cache_key(settings, monkeypatch):
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        client = SarvamSpeechClient(s)
        await client.speak("Done.", language="en-IN")
        monkeypatch.setitem(speech.VOICES, "en-IN", "aparna_en_companion")
        await client.speak("Done.", language="en-IN")
        monkeypatch.setattr(speech, "SPEAK_MODEL", "bulbul:v5")
        await client.speak("Done.", language="en-IN")
    assert len(server.requests) == 3


async def test_two_requests_at_once_pay_once(settings):
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        client = SarvamSpeechClient(s)
        await asyncio.gather(*(client.speak("Done.", language="en-IN") for _ in range(3)))
    assert len(server.requests) == 1


async def test_mock_audio_is_never_replayed_as_live(settings, tmp_path):
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        await SarvamSpeechClient(s, cache=tmp_path).speak("Done.", language="en-IN")
    async with live_session(settings, server, 1.0) as s:
        await SarvamSpeechClient(s, cache=tmp_path).speak("Done.", language="en-IN")
    assert len(server.requests) == 2


async def test_cached_speech_expires_after_a_day(settings, tmp_path):
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        client = SarvamSpeechClient(s, cache=tmp_path)
        await client.speak("Done.", language="en-IN")
        (path,) = tmp_path.iterdir()
        old = time.time() - 25 * 3600
        os.utime(path, (old, old))
        client.prune_cache()
        assert list(tmp_path.iterdir()) == []
        await client.speak("Done.", language="en-IN")
    assert len(server.requests) == 2


async def test_an_unwritable_cache_does_not_lose_the_audio(settings, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        client = SarvamSpeechClient(s, cache=blocked)
        assert (await client.speak("Done.", language="en-IN"))[0] == MP3
        await client.speak("Done.", language="en-IN")
    assert len(server.requests) == 1


@pytest.mark.parametrize("text", ["  ", "x" * 2501])
async def test_unusable_text_is_refused_before_sending(settings, text):
    server = Server(200, SPOKEN)
    async with session(settings, server) as s:
        with pytest.raises(InvalidRequestError):
            await SarvamSpeechClient(s).speak(text, language="en-IN")
    assert server.requests == []


# --- Shared budget, halt and failures ------------------------------------------------------


async def test_budget_refusal_comes_before_sending(settings):
    server = Server(200, SPOKEN)
    async with live_session(settings, server, 0.01) as s:
        with pytest.raises(BudgetExceededError):
            await SarvamSpeechClient(s).speak("Too long for the budget", language="en-IN")
    async with live_session(settings, server, 0.01) as s:
        with pytest.raises(BudgetExceededError):
            await SarvamSpeechClient(s).listen(wav(5), "audio/wav", language="en-IN")
    assert server.requests == []


async def test_402_halts_every_adapter(settings):
    body = {"error": {"message": "no credits", "code": "insufficient_quota_error"}}
    server = Server(402, body)
    async with session(settings, server) as s:
        client = SarvamSpeechClient(s)
        with pytest.raises(InsufficientCreditsError):
            await client.speak("Done.", language="en-IN")
        with pytest.raises(LiveExecutionHaltedError):
            await client.listen(wav(1), "audio/wav", language="en-IN")
        with pytest.raises(LiveExecutionHaltedError):
            await SarvamChatClient(s).complete([{"role": "user", "content": "hi"}], [])
    assert len(server.requests) == 1
    assert [r.ok for r in s.ledger.records] == [False]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"audios": []},
        {"audios": [None]},
        {"audios": ["not base64!"]},
        {"audios": ["é"]},
        {"audios": [""]},
        {"audios": [base64.b64encode(b"<html>").decode()]},
        [],
    ],
)
async def test_malformed_speech_is_a_clear_error_and_is_not_cached(settings, body):
    server = Server(200, body)
    async with live_session(settings, server, 1.0) as s:
        client = SarvamSpeechClient(s)
        with pytest.raises(ResponseFormatError):
            await client.speak("Done.", language="en-IN")
        assert s.committed_inr == pytest.approx(speak_cost("Done."))  # It may have been billed.
        server.reply = (200, SPOKEN)
        assert (await client.speak("Done.", language="en-IN"))[0] == MP3


@pytest.mark.parametrize("body", [{}, {"transcript": None}, {"transcript": 3}, []])
async def test_malformed_transcript_is_a_clear_error(settings, body):
    async with session(settings, Server(200, body)) as s:
        with pytest.raises(ResponseFormatError):
            await SarvamSpeechClient(s).listen(wav(1), "audio/wav", language="en-IN")
    assert s.ledger.records[0].ok is False


async def test_a_lost_reply_is_not_retried_and_stays_paid(settings):
    server = Server(0, httpx.ReadTimeout)
    async with live_session(settings, server, 1.0) as s:
        with pytest.raises(RequestTimeoutError):
            await SarvamSpeechClient(s).listen(wav(2), "audio/wav", language="en-IN")
        assert s.committed_inr == pytest.approx(listen_cost(2))
    assert len(server.requests) == 1


async def test_an_error_status_releases_the_hold(settings):
    body = {"error": {"message": "bad speaker", "code": "invalid_request_error"}}
    async with live_session(settings, Server(400, body), 1.0) as s:
        with pytest.raises(InvalidRequestError):
            await SarvamSpeechClient(s).speak("Done.", language="en-IN")
        assert s.committed_inr == 0
        assert s.halted_by is None
