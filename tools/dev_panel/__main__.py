"""Run a separate loopback-only NiceGUI panel against a local or SSH-forwarded API."""

import argparse

from nicegui import app, ui
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import StreamingResponse

from .client import validate_api_url
from .view import PanelView
from .web import BackupRelayResponse, LocalPanelGuard


def configure(api_url: str, port: int) -> None:
    """Register local UI routes without importing or starting Silkjam's production app."""
    api_url = validate_api_url(api_url)
    app.add_middleware(LocalPanelGuard, port=port)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"], www_redirect=False
    )

    @ui.page("/")
    def panel() -> None:
        """Create isolated widgets, editor state, and stream ownership for each browser page."""
        PanelView(api_url)

    @app.get("/downloads/{name}/{filename}", response_class=StreamingResponse)
    async def download(name: str, filename: str) -> BackupRelayResponse:
        """Relay only a validated stored-backup path to the fixed configured API."""
        return BackupRelayResponse(api_url, name, filename)


def main() -> None:
    """Parse development options and bind only to loopback without reload or extra workers."""
    parser = argparse.ArgumentParser(description="Local development control panel for Silkjam")
    parser.add_argument("--api-url", default="http://127.0.0.1:8500")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        configure(args.api_url, args.port)
    except ValueError as error:
        parser.error(str(error))
    ui.run(
        host="127.0.0.1",
        port=args.port,
        title="Silkjam dev panel",
        dark=True,
        reload=False,
        show=False,
        on_air=None,
    )


if __name__ == "__main__":
    main()
