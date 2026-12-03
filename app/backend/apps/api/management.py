"""Management routes for one-shot controls, separate SSE streams, and read-only backups."""

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from backend.apps.api.streams import EventResponse
from backend.core.backup_access import OpenedArchive, download_archive, list_archives
from backend.core.orchestrator import ManagementConflict, MCOrchestrator
from backend.models.management import (
    Action,
    BackendCommand,
    BackupListing,
    ManagementOperation,
    ProxyRestart,
    RconRequest,
    RconResult,
)

logger = logging.getLogger(__name__)


def get_orchestrator(request: Request) -> MCOrchestrator:
    """Retrieve the runtime owning processes, operations, and event buffers."""
    return cast(MCOrchestrator, request.app.state.orchestrator)


type Runtime = Annotated[MCOrchestrator, Depends(get_orchestrator)]


class ArchiveResponse(StreamingResponse):
    """Own an already validated file descriptor for the whole transfer, including disconnects."""

    def __init__(self, archive: OpenedArchive) -> None:
        """Stream a validated ASCII basename as an attachment without reopening its path."""
        self.archive = archive
        super().__init__(
            self.chunks(),
            media_type="application/gzip",
            headers={
                "Content-Disposition": f'attachment; filename="{archive.filename}"',
                "Cache-Control": "no-store",
                "Content-Length": str(archive.size_bytes),
            },
        )

    async def chunks(self) -> AsyncIterator[bytes]:
        """Offload bounded disk reads without blocking the application event loop."""
        while data := await run_in_threadpool(self.archive.file.read, 64 * 1024):
            yield data

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Release the descriptor even if streaming fails before the first read."""
        with self.archive:
            await super().__call__(scope, receive, send)


def require_backend(runtime: MCOrchestrator, name: str) -> None:
    """Limit backup reads to declared backends, including disabled ones."""
    if name not in runtime.config.server_listing:
        raise HTTPException(404, "Unknown backend")


def management_router(root: Path) -> APIRouter:
    """Build routes sharing existing management access safeguards and runtime ownership."""
    router = APIRouter(prefix="/api/v1", tags=["management"])

    @router.post("/backends/{name}/rcon/command")
    async def execute_command(name: str, body: RconRequest, runtime: Runtime) -> RconResult:
        """Execute one command on an already-running backend without waking it."""
        require_backend(runtime, name)
        backend = runtime.backends.get(name)
        if (
            not runtime.config.server_listing[name].enabled
            or backend is None
            or backend.retiring
            or not backend.mcproc_running()
        ):
            raise HTTPException(409, "Backend is not running")
        command = body.command.strip().removeprefix("/").strip()
        if not command:
            raise HTTPException(422, "Command must not be blank")
        try:
            async with asyncio.timeout(10), backend.arcon_client_factory() as client:
                output = await client.command(command)
        except TimeoutError as error:
            raise HTTPException(504, "RCON timed out; the command may have executed") from error
        except Exception as error:
            logger.warning("RCON request failed for backend %s (%s)", name, type(error).__name__)
            raise HTTPException(
                502, "RCON request failed; the command may have executed"
            ) from error
        return RconResult(output=output)

    @router.post("/backends/{name}/{action}", status_code=202)
    async def backend_action(name: str, action: Action, runtime: Runtime) -> ManagementOperation:
        """Accept a one-shot backend start/stop/restart without editing configuration."""
        try:
            return runtime.request_action(BackendCommand(name, action))
        except KeyError as error:
            raise HTTPException(404, "Unknown backend") from error
        except ManagementConflict as error:
            raise HTTPException(409, str(error)) from error

    @router.post("/proxies/{name}/restart", status_code=202)
    async def proxy_restart(name: str, runtime: Runtime) -> ManagementOperation:
        """Restart an enabled proxy without introducing a durable stopped state."""
        try:
            return runtime.request_action(ProxyRestart(name))
        except KeyError as error:
            raise HTTPException(404, "Unknown proxy") from error
        except ManagementConflict as error:
            raise HTTPException(409, str(error)) from error

    @router.get(
        "/events",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def events(
        runtime: Runtime,
        last_event_id: Annotated[str | None, Header(max_length=128)] = None,
    ) -> EventResponse:
        """Subscribe to management progress separately from high-volume console logs."""
        return EventResponse(runtime.events.subscribe(cursor=last_event_id))

    @router.get(
        "/backends/{name}/logs",
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def logs(
        name: str,
        runtime: Runtime,
        tail: Annotated[int, Query(ge=0, le=1000)] = 200,
        q: Annotated[str, Query(max_length=256)] = "",
        last_event_id: Annotated[str | None, Header(max_length=128)] = None,
    ) -> EventResponse:
        """Replay and follow literal case-insensitive matching console lines."""
        backend = runtime.backends.get(name)
        if backend is None:
            raise HTTPException(404, "Backend is not registered")
        return EventResponse(
            backend.console.subscribe(
                cursor=last_event_id,
                tail=tail,
                query=q,
            )
        )

    @router.get("/backends/{name}/backups")
    async def backups(name: str, runtime: Runtime) -> list[BackupListing]:
        """List completed backups without creating directories or deleting partials."""
        require_backend(runtime, name)
        return await run_in_threadpool(list_archives, root, name)

    @router.get("/backends/{name}/backups/{filename}", response_class=StreamingResponse)
    async def download(name: str, filename: str, runtime: Runtime) -> StreamingResponse:
        """Stream an opened archive safely across concurrent retention deletion."""
        require_backend(runtime, name)
        try:
            archive = await run_in_threadpool(download_archive, root, name, filename)
        except OSError as error:
            raise HTTPException(404, "Archive unavailable") from error
        return ArchiveResponse(archive)

    return router
