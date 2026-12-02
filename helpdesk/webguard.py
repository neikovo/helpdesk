"""Security headers and request-size limits for every response/request (security review 2026-12)."""
from __future__ import annotations

from typing import Callable

from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse

# The pages use no outside resources. Inline scripts/handlers are still used by a few templates, so
# 'unsafe-inline' stays for scripts; framing, plug-ins, foreign forms and foreign connections are blocked.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")

MB = 1024 * 1024


class WebGuard:
    """ASGI middleware. `limit_for(scope)` returns the largest request body (bytes) allowed for this request;
    it runs inside the session middleware, so scope["session"] is available to tell who is asking."""

    def __init__(self, app, limit_for: Callable[[dict], int]):
        self.app = app
        self.limit_for = limit_for

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        https = scope.get("scheme") == "https"

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                extra = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                         (b"referrer-policy", b"same-origin"), (b"content-security-policy", CSP.encode())]
                if https:
                    extra.append((b"strict-transport-security", b"max-age=31536000"))
                headers += [(k, v) for k, v in extra if k not in present]
                message = {**message, "headers": headers}
            await send(message)

        if scope["method"] in ("POST", "PUT", "PATCH"):
            limit = self.limit_for(scope)
            length = dict(scope.get("headers") or []).get(b"content-length")
            if length is not None and (not length.isdigit() or int(length) > limit):
                resp = PlainTextResponse(f"Request too large (limit {limit // MB or 1} MB)", status_code=413)
                return await resp(scope, receive, send_with_headers)
            seen = 0

            async def limited_receive():
                nonlocal seen
                message = await receive()
                if message["type"] == "http.request":
                    seen += len(message.get("body", b""))
                    if seen > limit:  # no or false Content-Length: stop reading as soon as it is too much
                        raise HTTPException(413, "Request too large")
                return message

            return await self.app(scope, limited_receive, send_with_headers)
        return await self.app(scope, receive, send_with_headers)
