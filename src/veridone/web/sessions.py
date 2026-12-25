"""The session cookie. The server keeps only a digest of it."""

from __future__ import annotations

import secrets

from fastapi import Request
from fastapi.responses import JSONResponse

from veridone.web.settings import WebSettings
from veridone.web.store import Store


class Visitors:
    def __init__(self, store: Store, site: WebSettings) -> None:
        self._store = store
        self._secure = not site.allow_http
        # Browsers accept a __Host- cookie only if it is Secure and set by this exact host.
        self.cookie = "__Host-veridone" if self._secure else "veridone"
        self._max_age = int(site.keep_hours * 3600)

    def current(self, request: Request) -> str | None:
        token = request.cookies.get(self.cookie)
        return self._store.session(token) if token else None

    def ensure(self, request: Request) -> tuple[str, str]:
        """(cookie value, owner id), extending a known session or starting a new one."""
        token = request.cookies.get(self.cookie)
        if token is None or self._store.session(token) is None:
            token = secrets.token_urlsafe(32)
        return token, self._store.open_session(token)

    def remember(self, response: JSONResponse, token: str) -> JSONResponse:
        response.set_cookie(
            self.cookie,
            token,
            max_age=self._max_age,
            path="/",
            secure=self._secure,
            httponly=True,
            samesite="lax",
        )
        return response
