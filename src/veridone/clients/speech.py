"""Sarvam speech adapters: Saaras (POST /speech-to-text) and Bulbul (POST /text-to-speech).

Contracts, read 2026-12-25:
https://docs.sarvam.ai/api-reference/speech-to-text/transcribe
https://docs.sarvam.ai/api-reference/text-to-speech/convert
A transcript is the user's own words only once the user has seen and confirmed it.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import math
import os
import struct
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from weakref import WeakValueDictionary

from pydantic import BaseModel, Field, ValidationError

from veridone.clients.session import RawResponse, SarvamSession
from veridone.clients.usage import Mode, UsageLedger, UsageRecord
from veridone.errors import InvalidRequestError, ResponseFormatError, SarvamError

LISTEN_MODEL = "saaras:v4"
SPEAK_MODEL = "bulbul:v4-flash"  # Must be sent: the API falls back to bulbul:v3.

# https://docs.sarvam.ai/api/getting-started/pricing, pay-as-you-go, INR, excluding GST.
SPEECH_PRICES_AS_OF = "2026-12-25"
LISTEN_PRICE_PER_MINUTE = 0.49  # "billed per second"; the page does not say which way it rounds.
SPEAK_PRICE_PER_1000_CHARS = 2.00  # "rounded to the nearest character"

SARVAM_MAX_LISTEN_S = 30.0  # Sarvam answers 400 above this.
MAX_LISTEN_S = 25.0  # Ours.
MAX_LISTEN_BYTES = 5 * 1024 * 1024  # Ours. Holds 25 s of 48 kHz stereo WAV.
MAX_SPEAK_CHARS = 2500  # Sarvam's REST limit.
CACHE_TTL_S = 24 * 3600.0  # Spoken summaries hold notice text, so they go when the runs do.

# Documented bulbul:v4-flash personas.
VOICES = {
    "hi-IN": "aparna_hi_customer",
    "en-IN": "simran_en_customer",
    "ta-IN": "nila_ta_customer",
    "te-IN": "bindu_te_customer",
}
# Accepted here, but not to be offered on the page until a full live run in them works.
# English, Hindi and Tamil ran live on 2026-12-26, with spoken test clips rather than people.
UNPROVEN_LANGUAGES = frozenset({"te-IN"})

# Declared type -> container. Sarvam documents all four. Browsers' MediaRecorder gives
# webm/opus on Chrome and Edge, ogg/opus or webm on Firefox, and mp4 on Safari.
_CONTAINERS = {
    "audio/webm": "webm",
    "video/webm": "webm",
    "audio/mp4": "mp4",
    "audio/x-m4a": "mp4",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}


def listen_cost(seconds: float) -> float:
    """List price in INR. A part second counts as a whole one, so this never estimates low."""
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("seconds must be a finite number, 0 or more")
    return math.ceil(round(seconds, 3)) * LISTEN_PRICE_PER_MINUTE / 60


def speak_cost(text: str) -> float:
    """List price in INR, counting Unicode code points as characters."""
    return len(text) * SPEAK_PRICE_PER_1000_CHARS / 1000


class _Transcript(BaseModel):
    request_id: str | None = None
    transcript: str


class _Speech(BaseModel):
    request_id: str | None = None
    audios: list[str] = Field(min_length=1)


class SarvamSpeechClient:
    def __init__(
        self,
        session: SarvamSession,
        *,
        ledger: UsageLedger | None = None,
        cache: Path | None = None,
    ) -> None:
        self._session = session
        self._ledger = ledger or session.ledger
        self._cache = _SpeechCache(cache)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @property
    def mode(self) -> Mode:
        return self._session.mode

    async def listen(self, audio: bytes, content_type: str, *, language: str) -> str:
        """Transcribe a short recording. Silence can give an empty string.

        A refused recording raises InvalidRequestError with code `too_long` or `bad_file`.
        """
        _check_language(language)
        container = _checked_container(audio, content_type)
        seconds = await asyncio.to_thread(
            audio_seconds, audio
        )  # A crafted file can be slow to walk.
        if seconds is not None and seconds > MAX_LISTEN_S:
            raise InvalidRequestError(
                f"the recording is {seconds:.1f} seconds long; the limit is {MAX_LISTEN_S:.0f}",
                code="too_long",
            )
        reserved = self._session.reserve(
            listen_cost(SARVAM_MAX_LISTEN_S if seconds is None else seconds)
        )
        try:
            raw = await self._session.request_json(
                "POST",
                "/speech-to-text",
                data={"model": LISTEN_MODEL, "mode": "transcribe", "language_code": language},
                files={"file": (f"speech.{container}", audio, f"audio/{container}")},
                retry_read_timeout=False,
            )
            try:
                parsed = _Transcript.model_validate(raw.body)
            except ValidationError as exc:
                raise _malformed("speech-to-text", raw) from exc
        except SarvamError as exc:
            self._record_failure(LISTEN_MODEL, exc, reserved)
            raise
        self._record_success(
            LISTEN_MODEL, raw, parsed.request_id, reserved, upper_bound=seconds is None
        )
        return parsed.transcript.strip()

    async def speak(self, text: str, *, language: str) -> tuple[bytes, str]:
        """Return (audio, content type). The same text and language is paid for only once."""
        _check_language(language)
        text = text.strip()
        if not text:
            raise InvalidRequestError("there is no text to speak")
        if len(text) > MAX_SPEAK_CHARS:
            raise InvalidRequestError(
                f"text is over the {MAX_SPEAK_CHARS}-character limit", code="too_long"
            )
        voice = VOICES[language]
        # The mode is part of the key so that mock audio is never replayed as real speech.
        parts = [self.mode, SPEAK_MODEL, voice, language, text]
        key = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
        # Two requests at once for the same speech must not both be paid for.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            audio = self._cache.get(key)
            if audio is None:
                audio = await self._synthesize(text, language, voice)
                self._cache.put(key, audio)
        return audio, _audio_type(audio) or "audio/mpeg"

    def prune_cache(self) -> None:
        """Delete speech older than 24 hours. `speak` also does this whenever it stores audio."""
        self._cache.prune()

    async def _synthesize(self, text: str, language: str, voice: str) -> bytes:
        reserved = self._session.reserve(speak_cost(text))
        try:
            raw = await self._session.request_json(
                "POST",
                "/text-to-speech",
                json={
                    "text": text,
                    "language_code": language,
                    "speaker": voice,
                    "model": SPEAK_MODEL,
                    "output_audio_codec": "mp3",  # Plays in every browser; the default is WAV.
                },
                retry_read_timeout=False,
            )
            try:
                parsed = _Speech.model_validate(raw.body)
                audio = b"".join(base64.b64decode(part, validate=True) for part in parsed.audios)
            except (ValidationError, binascii.Error, ValueError) as exc:
                raise _malformed("text-to-speech", raw) from exc
            if _audio_type(audio) is None:
                raise ResponseFormatError(
                    "text-to-speech returned no playable audio", attempts=raw.attempts
                )
        except SarvamError as exc:
            self._record_failure(SPEAK_MODEL, exc, reserved)
            raise
        self._record_success(SPEAK_MODEL, raw, parsed.request_id, reserved, upper_bound=False)
        return audio

    def _record_success(
        self,
        model: str,
        raw: RawResponse,
        request_id: str | None,
        cost: float,
        *,
        upper_bound: bool,
    ) -> None:
        # Neither reply reports what was billed, so the held list price stays committed.
        self._session.settle(cost, cost)
        self._ledger.add(
            UsageRecord(
                product="speech",
                model=model,
                mode=self.mode,
                correlation_id=raw.correlation_id,
                request_id=request_id,
                latency_ms=raw.latency_ms,
                attempts=raw.attempts,
                ok=True,
                cost_inr=cost,
                cost_is_upper_bound=upper_bound and cost > 0,
            )
        )

    def _record_failure(self, model: str, exc: SarvamError, reserved: float) -> None:
        # An error status is not billed; a lost or unreadable response might be.
        cost = 0.0 if exc.status is not None else reserved
        self._session.settle(reserved, cost)
        self._ledger.add(
            UsageRecord(
                product="speech",
                model=model,
                mode=self.mode,
                correlation_id="",
                request_id=exc.request_id,
                latency_ms=0.0,
                attempts=exc.attempts,
                ok=False,
                cost_inr=cost,
                cost_is_upper_bound=cost > 0,
            )
        )


class _SpeechCache:
    """Audio by key, in a folder, or in memory when there is none or it cannot be written."""

    def __init__(self, folder: Path | None, *, keep_in_memory: int = 32) -> None:
        self._folder = folder
        self._keep = keep_in_memory
        self._memory: dict[str, tuple[float, bytes]] = {}

    def get(self, key: str) -> bytes | None:
        oldest = time.time() - CACHE_TTL_S
        if key in self._memory:
            stored, audio = self._memory[key]
            return audio if stored >= oldest else None
        if self._folder is None:
            return None
        path = self._folder / f"{key}.audio"
        try:
            return (path.read_bytes() or None) if path.stat().st_mtime >= oldest else None
        except OSError:
            return None

    def put(self, key: str, audio: bytes) -> None:
        self.prune()
        if self._folder is not None:
            part = self._folder / f"{key}.{uuid.uuid4().hex}.part"
            try:
                self._folder.mkdir(parents=True, exist_ok=True)
                part.write_bytes(audio)
                os.replace(part, self._folder / f"{key}.audio")
                return
            except OSError:
                pass  # The audio is paid for, so a full or read-only disk must not lose it.
        while len(self._memory) >= self._keep:
            del self._memory[next(iter(self._memory))]
        self._memory[key] = (time.time(), audio)

    def prune(self) -> None:
        oldest = time.time() - CACHE_TTL_S
        self._memory = {k: v for k, v in self._memory.items() if v[0] >= oldest}
        if self._folder is None:
            return
        for pattern in ("*.audio", "*.part"):
            for path in self._folder.glob(pattern):
                try:
                    if path.stat().st_mtime < oldest:
                        path.unlink()
                except OSError:
                    continue


def _check_language(language: str) -> None:
    if language not in VOICES:
        raise InvalidRequestError(f"speech is not available in {language!r}")


def _checked_container(audio: bytes, content_type: str) -> str:
    declared = _CONTAINERS.get(content_type.split(";")[0].strip().lower())
    if declared is None:
        raise InvalidRequestError("the recording must be WebM, MP4, Ogg or WAV", code="bad_file")
    if not audio:
        raise InvalidRequestError("the recording is empty", code="bad_file")
    if len(audio) > MAX_LISTEN_BYTES:
        raise InvalidRequestError("the recording is over 5 MB", code="bad_file")
    if _container(audio) != declared:
        raise InvalidRequestError("the recording does not match its file type", code="bad_file")
    return declared


def _malformed(endpoint: str, raw: RawResponse) -> ResponseFormatError:
    return ResponseFormatError(f"unexpected {endpoint} response", attempts=raw.attempts)


def _audio_type(audio: bytes) -> str | None:
    if audio[:3] == b"ID3" or (len(audio) > 1 and audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    return "audio/wav" if _container(audio) == "wav" else None


# --- Recording length ---------------------------------------------------------------------
# Browsers record as a stream, so the length is usually missing from the file header and has
# to be read from the packets. Anything odd gives None, never a guess.


def _container(audio: bytes) -> str | None:
    if audio[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if audio[4:8] == b"ftyp":
        return "mp4"
    if audio[:4] == b"OggS":
        return "ogg"
    if audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
        return "wav"
    return None


def audio_seconds(audio: bytes) -> float | None:
    """Length of a WebM, MP4, Ogg Opus or WAV recording, or None if it cannot be told."""
    readers = {
        "webm": _webm_seconds,
        "mp4": _mp4_seconds,
        "ogg": _ogg_seconds,
        "wav": _wav_seconds,
    }
    reader = readers.get(_container(audio) or "")
    if reader is None:
        return None
    try:
        seconds = reader(audio)
    except (struct.error, IndexError, ValueError, ZeroDivisionError, OverflowError):
        return None
    return seconds if seconds is not None and math.isfinite(seconds) and seconds > 0 else None


_WEBM_PARENTS = frozenset({0x18538067, 0x1549A966, 0x1F43B675, 0xA0})  # Segment Info Cluster Group
_WEBM_LAST_PACKET_S = 0.06  # A packet's own length is not stored; Chrome records 60 ms packets.


def _webm_seconds(b: bytes) -> float | None:
    scale, header, cluster = 1_000_000, 0.0, 0
    last: int | None = None
    at = 0
    while at < len(b):
        width = 9 - b[at].bit_length()
        if width > 4:
            raise ValueError("bad element ID")
        element = int.from_bytes(b[at : at + width], "big")
        at += width
        width = 9 - b[at].bit_length()
        if width > 8:
            raise ValueError("bad element size")
        size = int.from_bytes(b[at : at + width], "big") & ((1 << (7 * width)) - 1)
        at += width
        if element in _WEBM_PARENTS:
            continue  # Step inside. Recorders leave these sizes unknown.
        body = b[at : at + size]
        if len(body) != size:
            raise ValueError("truncated element")
        at += size
        if element == 0x2AD7B1:  # TimestampScale, in nanoseconds
            scale = int.from_bytes(body, "big")
        elif element == 0x4489:  # Duration
            header = struct.unpack(">f" if size == 4 else ">d", body)[0]
        elif element == 0xE7:  # Cluster timestamp
            cluster = int.from_bytes(body, "big")
        elif element in (0xA3, 0xA1):  # SimpleBlock, Block
            track = 9 - body[0].bit_length()
            last = max(last or 0, cluster + struct.unpack_from(">h", body, track)[0])
    packets = 0.0 if last is None else last * scale / 1e9 + _WEBM_LAST_PACKET_S
    return max(header * scale / 1e9, packets)


def _boxes(b: bytes) -> Iterator[tuple[bytes, bytes]]:
    at = 0
    while at < len(b):
        size, name = struct.unpack_from(">I4s", b, at)
        start = 8
        if size == 1:
            size, start = struct.unpack_from(">Q", b, at + 8)[0], 16
        elif size == 0:
            size = len(b) - at
        if size < start or at + size > len(b):
            raise ValueError("bad box size")
        yield name, b[at + start : at + size]
        at += size


def _mp4_header(body: bytes) -> tuple[int, int]:
    """(timescale, duration) from an mvhd or mdhd box."""
    if body[0] == 1:
        scale, duration = struct.unpack_from(">IQ", body, 20)
        return scale, 0 if duration == 2**64 - 1 else duration
    scale, duration = struct.unpack_from(">II", body, 12)
    return scale, 0 if duration == 2**32 - 1 else duration


def _mp4_seconds(b: bytes) -> float | None:
    whole = 0.0
    track_scales: list[int] = []
    default = ticks = 0
    for name, body in _boxes(b):
        if name == b"moov":
            for inner, data in _boxes(body):
                if inner == b"mvhd":
                    scale, duration = _mp4_header(data)
                    whole = duration / scale
                elif inner == b"trak":
                    media = dict(_boxes(dict(_boxes(data))[b"mdia"])) if b"mdia" in data else {}
                    if b"mdhd" in media:
                        track_scales.append(_mp4_header(media[b"mdhd"])[0])
                elif inner == b"mvex":
                    for part, extends in _boxes(data):
                        if part == b"trex":
                            default = struct.unpack_from(">I", extends, 12)[0]
        elif name == b"moof":
            for inner, data in _boxes(body):
                if inner == b"traf":
                    ticks += _fragment_ticks(data, default)
    if ticks:
        if len(track_scales) != 1:
            return None
        return max(whole, ticks / track_scales[0])
    return whole


def _fragment_ticks(traf: bytes, default: int) -> int:
    ticks = 0
    for name, body in _boxes(traf):
        if name not in (b"tfhd", b"trun"):
            continue
        flags = int.from_bytes(body[1:4], "big")
        if name == b"tfhd":
            if flags & 0x8:
                before = (8 if flags & 0x1 else 0) + (4 if flags & 0x2 else 0)
                default = struct.unpack_from(">I", body, 8 + before)[0]
            continue
        count = struct.unpack_from(">I", body, 4)[0]
        if not flags & 0x100:
            ticks += count * default
            continue
        at = 8 + (4 if flags & 0x1 else 0) + (4 if flags & 0x4 else 0)
        step = 4 * sum(bool(flags & bit) for bit in (0x100, 0x200, 0x400, 0x800))
        if at + count * step > len(body):
            raise ValueError("truncated fragment")
        ticks += sum(struct.unpack_from(">I", body, at + i * step)[0] for i in range(count))
    return ticks


def _ogg_seconds(b: bytes) -> float | None:
    serial: bytes | None = None
    skip = last = at = 0
    while at < len(b):
        if b[at : at + 4] != b"OggS":
            raise ValueError("lost page")
        granule = struct.unpack_from("<q", b, at + 6)[0]
        lacing = b[at + 27 : at + 27 + b[at + 26]]
        start = at + 27 + len(lacing)
        if serial is None:
            serial = b[at + 14 : at + 18]
            if b[start : start + 8] != b"OpusHead":
                return None
            skip = struct.unpack_from("<H", b, start + 10)[0]
        elif b[at + 14 : at + 18] != serial:
            return None  # More than one stream.
        last = max(last, granule)
        at = start + sum(lacing)
    if at != len(b):
        return None
    return (last - skip) / 48_000  # Opus positions always count at 48 kHz.


def _wav_seconds(b: bytes) -> float | None:
    at, rate = 12, 0
    while at + 8 <= len(b):
        name, size = struct.unpack_from("<4sI", b, at)
        at += 8
        if name == b"fmt ":
            kind, channels, hertz, _, _, bits = struct.unpack_from("<HHIIHH", b, at)
            if kind not in (1, 0xFFFE):
                return None  # Compressed, so bytes do not give a length.
            rate = channels * hertz * bits // 8
        elif name == b"data":
            return min(size, len(b) - at) / rate  # A streamed header claims too much.
        at += size + size % 2
    return None
