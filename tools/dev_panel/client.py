"""Typed HTTP/SSE client used by the isolated development control panel."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Self
from urllib.parse import quote

import httpx
from backend.models.configuration_views import (
    ConfigurationAcceptance,
    ConfigurationPreview,
    ConfigurationSnapshot,
    ConfigurationStatus,
)
from backend.models.management import (
    BackupListing,
    ManagementOperation,
    RconResult,
    ResourceCommand,
    StreamEvent,
)
from httpx_sse import aconnect_sse
from pydantic import TypeAdapter

STATUS = TypeAdapter(ConfigurationStatus)
SNAPSHOT = TypeAdapter(ConfigurationSnapshot)
PREVIEW = TypeAdapter(ConfigurationPreview)
OPERATION: TypeAdapter[ManagementOperation] = TypeAdapter(ManagementOperation)
EVENT: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)
BACKUPS = TypeAdapter(list[BackupListing])


class ApiError(Exception):
    """Preserve an HTTP failure code and user-facing detail without discarding editor drafts."""

    def __init__(self, status_code: int, detail: str) -> None:
        """Record the API response separately from connectivity failures."""
        super().__init__(detail)
        self.status_code = status_code


def validate_api_url(value: str) -> str:
    """Accept a fixed HTTP(S) API origin, not credentials, fragments, or arbitrary URL paths."""
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as error:
        raise ValueError("Invalid API URL") from error
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or url.path not in {"", "/"}
    ):
        raise ValueError("API URL must be an HTTP(S) origin without credentials or a path")
    return str(url).rstrip("/")


def newer_than(cursor: str, watermark: str) -> bool:
    """Compare cursors only within one stream instance; other instances require a refresh."""
    try:
        instance, sequence = cursor.split(":", 1)
        reference, number = watermark.split(":", 1)
        return instance != reference or int(sequence) > int(number)
    except ValueError:
        return True


class PanelClient:
    """Own HTTP connections within an async context; all calls target one configured service."""

    def __init__(self, base_url: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """Configure a fixed target with bounded timeouts and no redirect following."""
        self.http = httpx.AsyncClient(
            base_url=validate_api_url(base_url),
            transport=transport,
            timeout=httpx.Timeout(15, read=45),
            follow_redirects=False,
        )

    async def __aenter__(self) -> Self:
        """Open the connection pool without starting any Silkjam resources."""
        await self.http.__aenter__()
        return self

    async def __aexit__(self, *_: object) -> None:
        """Close HTTP connections when a page disconnects or a download finishes."""
        await self.http.aclose()

    @staticmethod
    async def check(response: httpx.Response) -> None:
        """Convert rejected requests into bounded, readable errors, including revision conflicts."""
        if 200 <= response.status_code < 300:
            return
        if response.is_stream_consumed:
            detail = response.content[:2048]
        else:
            collected = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=2048):
                collected.extend(chunk[: 2048 - len(collected)])
                if len(collected) >= 2048:
                    break
            detail = bytes(collected)
        raise ApiError(
            response.status_code,
            detail.decode("utf-8", errors="replace") or response.reason_phrase,
        )

    async def status(self) -> ConfigurationStatus:
        """Read authoritative resource state and its management-event watermark."""
        response = await self.http.get("/api/v1/config/status")
        await self.check(response)
        return STATUS.validate_json(response.content)

    async def configuration(self) -> ConfigurationSnapshot:
        """Read normalized accepted configuration, not unapplied disk contents."""
        response = await self.http.get("/api/v1/config")
        await self.check(response)
        return SNAPSHOT.validate_json(response.content)

    async def preview(self, draft: str | None = None) -> ConfigurationPreview:
        """Preview a draft or the current disk file without persisting changes."""
        response = await self.http.post(
            "/api/v1/config/preview",
            content=draft,
            headers={"Content-Type": "application/json"} if draft is not None else {},
        )
        await self.check(response)
        return PREVIEW.validate_json(response.content)

    async def save(self, draft: str, revision: str) -> ConfigurationAcceptance:
        """Submit exactly the reviewed draft under its original revision precondition."""
        response = await self.http.put(
            "/api/v1/config",
            content=draft,
            headers={"Content-Type": "application/json", "If-Match": revision},
        )
        await self.check(response)
        return ConfigurationAcceptance.model_validate_json(response.content)

    async def reload(self, revision: str) -> ConfigurationAcceptance:
        """Accept disk edits explicitly while protecting against a stale UI revision."""
        response = await self.http.post("/api/v1/config/reload", headers={"If-Match": revision})
        await self.check(response)
        return ConfigurationAcceptance.model_validate_json(response.content)

    async def action(self, command: ResourceCommand) -> ManagementOperation:
        """Accept a one-shot command without treating HTTP 202 as completed work."""
        path = "backends" if command.kind == "backend" else "proxies"
        response = await self.http.post(
            f"/api/v1/{path}/{quote(command.name, safe='')}/{command.action}",
        )
        await self.check(response)
        return OPERATION.validate_json(response.content)

    async def execute_command(self, name: str, command: str) -> RconResult:
        """Send a one-shot command without retrying potentially mutating requests."""
        response = await self.http.post(
            f"/api/v1/backends/{quote(name, safe='')}/rcon/command", json={"command": command}
        )
        await self.check(response)
        return RconResult.model_validate_json(response.content)

    async def backups(self, name: str) -> list[BackupListing]:
        """List retained archives without enabling the backend."""
        response = await self.http.get(f"/api/v1/backends/{quote(name, safe='')}/backups")
        await self.check(response)
        return BACKUPS.validate_json(response.content)

    @asynccontextmanager
    async def events(
        self,
        *,
        backend: str | None = None,
        query: str = "",
        cursor: str | None = None,
    ) -> AsyncIterator[AsyncIterator[StreamEvent]]:
        """Open one SSE subscription; context exit closes it even on task cancellation."""
        path = (
            f"/api/v1/backends/{quote(backend, safe='')}/logs"
            if backend is not None
            else "/api/v1/events"
        )
        headers = {"Last-Event-ID": cursor} if cursor else {}
        params = {"tail": "200", "q": query} if backend is not None else {}
        async with aconnect_sse(self.http, "GET", path, headers=headers, params=params) as source:
            await self.check(source.response)

            async def parsed() -> AsyncIterator[StreamEvent]:
                """Validate discriminated payloads rather than passing arbitrary dictionaries."""
                async for item in source.aiter_sse():
                    if item.data:
                        yield EVENT.validate_json(item.data)

            yield parsed()

    @asynccontextmanager
    async def download(self, name: str, filename: str) -> AsyncIterator[httpx.Response]:
        """Stream only a named backup endpoint without buffering multi-gigabyte archives."""
        path = f"/api/v1/backends/{quote(name, safe='')}/backups/{quote(filename, safe='')}"
        async with self.http.stream(
            "GET", path, headers={"Accept-Encoding": "identity"}
        ) as response:
            await self.check(response)
            yield response
