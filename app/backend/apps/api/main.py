"""Single-worker HTTP application and orchestrator lifecycle."""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, cast

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from backend.apps.api.management import management_router
from backend.core.configuration import (
    ConfigurationConflict,
    ConfigurationCoordinator,
    ConfigurationInvalid,
    fingerprint,
)
from backend.core.orchestrator import MCOrchestrator
from backend.models.configuration_views import (
    ConfigurationAcceptance,
    ConfigurationPreview,
    ConfigurationSnapshot,
    ConfigurationStatus,
)

logger = logging.getLogger(__name__)


class LogFilter(logging.Filter):
    """Keep routine static authorization checks out of Uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Hide expected static-auth results while retaining errors and other requests."""
        if isinstance(record.args, tuple) and len(record.args) >= 5:
            endpoint = record.args[2]
            if (
                isinstance(endpoint, str)
                and endpoint.split("?", 1)[0] == "/api/v1/auth/static"
                and record.args[4] in {204, 403}
            ):
                return False
        return True


def get_coordinator(request: Request) -> ConfigurationCoordinator:
    """Retrieve the coordinator owned by this application lifespan."""
    return cast(ConfigurationCoordinator, request.app.state.coordinator)


type Coordinator = Annotated[ConfigurationCoordinator, Depends(get_coordinator)]


async def read_candidate(request: Request, *, required: bool) -> bytes | None:
    """Read an optional or required JSON configuration request body."""
    body = await request.body()
    if not body and not required:
        return None
    if (
        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415, "Configuration submissions require application/json")
    return body


def create_app(
    root: Path | None = None,
    *,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> FastAPI:
    """Build the management app with configurable host and origin guards."""
    data_root = root if root is not None else Path(os.environ.get("DATA_ROOT", "/app/data"))
    hosts = (
        allowed_hosts
        if allowed_hosts is not None
        else os.environ.get("MANAGEMENT_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
    )
    origins = set(
        allowed_origins
        if allowed_origins is not None
        else os.environ.get(
            "MANAGEMENT_ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000"
        ).split(",")
    )
    origins = {origin.strip() for origin in origins if origin.strip()}

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        """Run reconciliation alongside HTTP serving and drain resources at shutdown."""
        async with MCOrchestrator(data_root) as orch:
            app.state.orchestrator = orch
            # Validate startup input before TaskGroup wraps failures in an ExceptionGroup.
            async with ConfigurationCoordinator(data_root / "config.json", orch) as coordinator:
                app.state.coordinator = coordinator
                async with asyncio.TaskGroup() as tasks:
                    runner = tasks.create_task(orch.run())
                    try:
                        yield
                    finally:
                        runner.cancel()

    app = FastAPI(
        title="Silkjam API",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
        swagger_ui_oauth2_redirect_url="/api/docs/oauth2-redirect",
    )
    # v1 router
    v1_router = APIRouter(prefix="/api/v1", tags=["v1"])
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[host.strip() for host in hosts if host.strip()],
        www_redirect=False,
    )

    @app.middleware("http")
    async def check_origin(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Reject browser mutations from origins outside the configured allowlist."""
        streaming = request.url.path == "/api/v1/events" or request.url.path.endswith("/logs")
        if streaming or request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin is not None and (origin == "null" or origin not in origins):
                return JSONResponse({"detail": "Untrusted request origin"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(ConfigurationConflict)
    async def conflict(request: Request, exc: ConfigurationConflict) -> JSONResponse:
        """Report stale revisions or unapplied disk edits without changing desired state."""
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ConfigurationInvalid)
    async def invalid(request: Request, exc: ConfigurationInvalid) -> JSONResponse:
        """Return actionable semantic configuration errors."""
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(ValidationError)
    async def invalid_model(request: Request, exc: ValidationError) -> JSONResponse:
        """Return validation details without echoing submitted configuration values."""
        errors = [
            {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
            for error in exc.errors(include_input=False, include_url=False)
        ]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(OSError)
    async def file_error(request: Request, exc: OSError) -> JSONResponse:
        """Report persistence failures without exposing filesystem details to clients."""
        logger.error("Configuration file operation failed", exc_info=exc)
        return JSONResponse(
            {"detail": "Configuration file operation failed; see service logs"}, status_code=500
        )

    @app.get("/", include_in_schema=False)
    @app.get("/api", include_in_schema=False)
    @app.get("/api/", include_in_schema=False)
    async def docs_redirect() -> RedirectResponse:
        """Redirect the management root to the API documentation."""
        return RedirectResponse("/api/docs")

    @v1_router.get("/config")
    async def get_config(coordinator: Coordinator) -> ConfigurationSnapshot:
        """Return normalized accepted configuration and its content-based revision."""
        return ConfigurationSnapshot(revision=coordinator.revision, config=coordinator.config)

    @v1_router.get("/config/file", response_class=PlainTextResponse)
    async def get_file(coordinator: Coordinator) -> Response:
        """Return exact disk contents with a fingerprint, even when the file is invalid."""
        contents = coordinator.path.read_bytes()
        return Response(
            contents,
            media_type="text/plain",
            headers={"ETag": f'"{fingerprint(contents)}"', "Cache-Control": "no-store"},
        )

    @v1_router.get("/config/status")
    async def get_status(coordinator: Coordinator) -> ConfigurationStatus:
        """Report acceptance, unapplied edits, and independent resource health."""
        return coordinator.status()

    @v1_router.post("/config/preview")
    async def preview(request: Request, coordinator: Coordinator) -> ConfigurationPreview:
        """Plan a candidate or the disk configuration without side effects."""
        changes = coordinator.preview(await read_candidate(request, required=False))
        return ConfigurationPreview(revision=coordinator.revision, changes=changes)

    @v1_router.post("/config/reload", status_code=202)
    async def reload_config(
        coordinator: Coordinator,
        if_match: Annotated[str | None, Header()] = None,
    ) -> ConfigurationAcceptance:
        """Accept disk configuration without rewriting it or waiting for resources."""
        return await coordinator.reload(if_match.strip('"') if if_match is not None else None)

    @v1_router.put("/config", status_code=202)
    async def put_config(
        request: Request,
        coordinator: Coordinator,
        if_match: Annotated[str, Header()],
    ) -> ConfigurationAcceptance:
        """Persist and accept configuration subject to its revision precondition."""
        contents = await read_candidate(request, required=True)
        assert contents is not None
        return await coordinator.submit(contents, if_match.strip('"'))

    @v1_router.get("/auth/static", status_code=204)
    async def auth_static_path(
        coordinator: Coordinator,
        x_filepath: Annotated[str, Header()],
    ) -> None:
        """Authorize enabled-server Dynmap reads after resolving traversal and symlinks."""
        # Make sure resolved paths cannot leave the server root.
        servers = (data_root / "servers").resolve()
        path = (data_root / x_filepath.lstrip("/")).resolve()
        if path.is_relative_to(servers):
            parts = path.relative_to(servers).parts
            if len(parts) >= 4:
                name = parts[0]
                # Check server exists and is enabled
                listing = coordinator.config.server_listing.get(name)
                if listing is not None and listing.enabled:
                    # Check that request is for dynmap file
                    web = (servers / name / "dynmap" / "web").resolve()
                    if web.is_relative_to(servers / name) and path.is_relative_to(web):
                        return
        logger.debug("Forbidding path %s (%s)", path, x_filepath)
        raise HTTPException(403)

    app.include_router(v1_router)
    app.include_router(management_router(data_root))
    return app


logging.basicConfig(
    level=logging.DEBUG if os.environ.get("DEBUG", "").lower() == "true" else logging.INFO,
    format="%(levelname)s [%(asctime)s] %(name)s: %(message)s",
)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.getLogger("backend.supervisor").setLevel(logging.WARNING)
logging.getLogger("uvicorn.access").addFilter(LogFilter())
logger.info("Logging level is %s", logging.getLogger().getEffectiveLevel())
app = create_app()
