"""What a visitor is told when something is not possible."""

from __future__ import annotations

from veridone.errors import InvalidRequestError, SarvamError


class WebError(Exception):
    """`message` is shown to the visitor as it is, so keep it plain."""

    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


SAMPLES = "The samples still work."


def not_found() -> WebError:
    return WebError(
        "not_found",
        "This is not here. Notices are deleted after 24 hours; please start again.",
        404,
    )


def offline() -> WebError:
    return WebError(
        "offline", "This site can only show its samples right now. Please try one of them.", 503
    )


def unavailable() -> WebError:
    return WebError(
        "sarvam_unavailable",
        f"The reading service is not answering. Please try again in a few minutes. {SAMPLES}",
        503,
    )


def too_long(length: int, limit: int) -> WebError:
    return WebError(
        "too_long",
        f"This notice has {length:,} letters. I can read up to {limit:,}. "
        "Please send only the part that matters.",
    )


def speech_error(exc: SarvamError) -> WebError:
    if isinstance(exc, InvalidRequestError) and exc.code == "too_long":
        return WebError("too_long", "Please keep the recording under 25 seconds.")
    if isinstance(exc, InvalidRequestError) and exc.code == "bad_file":
        return WebError("bad_file", "I could not use that recording. Please try again.")
    return unavailable()
