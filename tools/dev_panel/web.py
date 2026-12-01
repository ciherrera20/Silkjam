"""Local-only panel safeguards and a narrowly scoped streaming backup relay."""

import re

import httpx
from fastapi import HTTPException
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .client import ApiError, PanelClient


class LocalPanelGuard:
    """Reject cross-origin HTTP/WebSocket requests to this unauthenticated privileged panel."""

    def __init__(self, app: ASGIApp, *, port: int) -> None:
        """Allow only the two explicitly supported loopback browser origins."""
        self.app = app
        self.origins = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Apply origin checks to Socket.IO as well as API relay routes."""
        headers = dict(scope.get("headers", []))
        origin = headers.get(b"origin")
        if scope["type"] in {"http", "websocket"} and origin is not None:
            if origin.decode("latin1") not in self.origins:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse({"detail": "Untrusted panel origin"}, 403)(
                        scope, receive, send
                    )
                return

        async def guarded_send(message: Message) -> None:
            """Prevent embedding the local control panel in an unrelated website."""
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        (b"x-frame-options", b"DENY"),
                        (b"content-security-policy", b"frame-ancestors 'none'"),
                    ],
                }
            await send(message)

        await self.app(scope, receive, guarded_send)


def validate_download(name: str, filename: str) -> None:
    """Constrain relay paths to backend names and recognized backup basenames."""
    if (
        re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name) is None
        or re.fullmatch(r"world_\d{1,20}_\d{1,20}\.tar\.gz", filename) is None
    ):
        raise HTTPException(404, "Unknown backup")


class BackupRelayResponse(StreamingResponse):
    """Own upstream HTTP contexts through ASGI response completion or browser disconnect."""

    def __init__(self, api_url: str, name: str, filename: str) -> None:
        """Store a fixed configured target; never accept arbitrary relay URLs from a browser."""
        validate_download(name, filename)
        self.api_url, self.name, self.filename = api_url, name, filename
        super().__init__(iter(()), media_type="application/gzip")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Open upstream before sending headers, and always close it after transfer/cancellation."""
        started = False

        async def relay_send(message: Message) -> None:
            """Avoid attempting a second response if an upstream read fails mid-transfer."""
            nonlocal started
            started |= message["type"] == "http.response.start"
            await send(message)

        try:
            async with PanelClient(self.api_url) as api:
                async with api.download(self.name, self.filename) as upstream:
                    self.headers["Content-Disposition"] = f'attachment; filename="{self.filename}"'
                    self.headers["Cache-Control"] = "no-store"
                    length = upstream.headers.get("content-length")
                    if length and length.isdecimal():
                        self.headers["Content-Length"] = length
                    self.body_iterator = upstream.aiter_raw(chunk_size=64 * 1024)
                    await super().__call__(scope, receive, relay_send)
        except ApiError as error:
            if started:
                raise
            await JSONResponse({"detail": "Backup unavailable"}, error.status_code)(
                scope, receive, send
            )
        except httpx.HTTPError:
            if started:
                raise
            await JSONResponse({"detail": "Silkjam connection failed"}, 502)(scope, receive, send)
