"""Structured errors for remote calls."""

from __future__ import annotations


class SarvamError(Exception):
    """A failed Sarvam request."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        request_id: str | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.request_id = request_id
        self.attempts = attempts


class HaltError(SarvamError):
    """Stops all further live execution for the shared session."""


class AuthenticationError(HaltError):
    pass


class PermissionDeniedError(HaltError):
    pass


class InsufficientCreditsError(HaltError):
    pass


class LiveAccessDisabledError(HaltError):
    pass


class BudgetExceededError(HaltError):
    pass


class LiveExecutionHaltedError(HaltError):
    """An earlier halt error is still in force."""


class RateLimitError(SarvamError):
    pass


class RequestTimeoutError(SarvamError):
    pass


class TransportError(SarvamError):
    pass


class InvalidRequestError(SarvamError):
    pass


class ServerError(SarvamError):
    pass


class ResponseFormatError(SarvamError):
    """The service answered with a body that does not match its contract."""
