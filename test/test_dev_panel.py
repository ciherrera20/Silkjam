"""Development client HTTP contracts, replay recovery, draft isolation, and relay guards."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from backend.models import Config
from backend.models.configuration_views import ConfigurationAcceptance, ConfigurationSnapshot
from backend.models.management import LogEvent, ResourceEvent
from fastapi import HTTPException

pytest.importorskip("nicegui")
pytest.importorskip("httpx_sse")

from tools.dev_panel.client import ApiError, PanelClient, newer_than, validate_api_url
from tools.dev_panel.state import ConfigDraft, follow_logs, follow_status
from tools.dev_panel.web import BackupRelayResponse, LocalPanelGuard, validate_download

EMPTY_CONFIG = {"proxy_listing": {}, "server_listing": {}}


def status_payload(watermark: str = "stream:0") -> dict:
    """Create an empty authoritative snapshot for client-side state tests."""
    return {
        "revision": "r1",
        "pending_changes": [],
        "unapplied_file_changes": False,
        "file_read_failed": False,
        "runtime": {
            "revision": "r1",
            "backends": {},
            "proxies": {},
            "active_operations": [],
            "recent_operations": [],
            "event_watermark": watermark,
        },
    }


def test_draft_revision_and_preview_are_independent_of_status() -> None:
    """Only an explicit load changes the base revision, and edits invalidate approval."""
    draft = ConfigDraft()
    draft.load(ConfigurationSnapshot(revision="old", config=Config(**EMPTY_CONFIG)))
    draft.reviewed_text = draft.text
    assert draft.can_save
    draft.edit('{"edited": true}')
    assert not draft.can_save
    assert draft.revision == "old"
    assert newer_than("a:2", "a:1")
    assert not newer_than("a:1", "a:2")
    assert newer_than("b:1", "a:2")


@pytest.mark.parametrize(
    "url", ["file:///secret", "http://user:pass@localhost", "http://x/a", "http://x?url=y"]
)
def test_api_target_is_an_origin(url: str) -> None:
    """Do not accept file URLs, credentials, or embedded arbitrary proxy paths."""
    with pytest.raises(ValueError):
        validate_api_url(url)


def test_client_preserves_revision_conflicts_and_filter_headers() -> None:
    """Send exact request bodies and resume the underlying log cursor despite filtering."""

    async def scenario() -> None:
        """Use HTTPX's transport seam instead of starting a live Minecraft service."""
        observed: list[httpx.Request] = []
        event = LogEvent(
            timestamp=datetime.now(UTC),
            id="logs:3",
            resource="backend/test",
            source="stderr",
            message="Java text",
        )

        async def handler(request: httpx.Request) -> httpx.Response:
            """Return a conflict for saves and an SSE entry for the selected console."""
            observed.append(request)
            if request.method == "PUT":
                return httpx.Response(409, json={"detail": "stale revision"})
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"event: log\ndata: {event.model_dump_json()}\n\n",
            )

        draft = ConfigDraft(text="original draft", revision="old", reviewed_text="original draft")
        async with PanelClient("http://localhost:8500", httpx.MockTransport(handler)) as api:
            with pytest.raises(ApiError) as conflict:
                await api.save(draft.text, draft.revision)
            assert conflict.value.status_code == 409
            assert draft.text == "original draft" and draft.revision == "old"
            async with api.events(backend="test", query="needle", cursor="logs:2") as frames:
                assert (await anext(frames)).id == "logs:3"
        assert observed[0].headers["if-match"] == "old"
        assert observed[0].content == b"original draft"
        assert observed[1].headers["last-event-id"] == "logs:2"
        assert observed[1].url.params["q"] == "needle"

    asyncio.run(scenario())


def test_management_eof_reconnects_after_subscribe_snapshot_handoff() -> None:
    """Reconnect after EOF and ignore replay entries already covered by a fresh snapshot."""

    async def scenario() -> None:
        """Observe subscription ordering and bounded pump shutdown with an in-memory service."""
        requests: list[httpx.Request] = []
        snapshots = 0
        done = asyncio.Event()
        event = ResourceEvent(
            timestamp=datetime.now(UTC),
            id="stream:1",
            resource="backend/test",
            revision="r1",
            state="ready",
        )

        async def handler(request: httpx.Request) -> httpx.Response:
            """Publish one event per connection and reflect it in subsequent snapshots."""
            nonlocal snapshots
            requests.append(request)
            if request.url.path.endswith("/events"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=f"data: {event.model_dump_json()}\n\n",
                )
            snapshots += 1
            return httpx.Response(
                200, json=status_payload("stream:0" if snapshots == 1 else "stream:1")
            )

        def receive(snapshot) -> None:
            """Finish once the first reconnect's snapshot has arrived."""
            if snapshots >= 3:
                done.set()

        async with PanelClient("http://localhost", httpx.MockTransport(handler)) as api:
            runner = asyncio.create_task(
                follow_status(api, receive, lambda _: None, retry_delay=0.001)
            )
            async with asyncio.timeout(2):
                await done.wait()
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        assert requests[0].url.path.endswith("/events")
        assert requests[1].url.path.endswith("/status")
        streams = [request for request in requests if request.url.path.endswith("/events")]
        assert streams[1].headers["last-event-id"] == "stream:1"

    asyncio.run(scenario())


def test_live_console_eof_reconnects_and_cancellation_closes_it() -> None:
    """Console reconnection retains its own cursor and does not alter the filter."""

    async def scenario() -> None:
        """Cancel the owner after two finite stream connections."""
        requests: list[httpx.Request] = []
        done = asyncio.Event()
        received = 0
        event = LogEvent(
            timestamp=datetime.now(UTC),
            id="logs:1",
            resource="backend/test",
            source="stdout",
            message="hello",
        )

        async def handler(request: httpx.Request) -> httpx.Response:
            """End each stream normally to exercise reconnect rather than exception handling."""
            requests.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {event.model_dump_json()}\n\n",
            )

        def line(event: LogEvent) -> None:
            """Stop the test after the reconnect delivers a console line."""
            nonlocal received
            received += 1
            if received == 2:
                done.set()

        async with PanelClient("http://localhost", httpx.MockTransport(handler)) as api:
            runner = asyncio.create_task(
                follow_logs(api, "test", "hello", line, lambda _: None, retry_delay=0.001)
            )
            async with asyncio.timeout(2):
                await done.wait()
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        assert requests[1].headers["last-event-id"] == "logs:1"
        assert requests[1].url.params["q"] == "hello"

    asyncio.run(scenario())


def test_management_gap_discards_cursor_and_resubscribes() -> None:
    """An expired stream cursor must not cause an endless gap/reconnect cycle."""
    from backend.models.management import GapEvent

    async def scenario() -> None:
        """Observe an ordinary reconnect followed by a history gap and fresh subscription."""
        streams: list[str | None] = []
        status_count = 0
        done = asyncio.Event()
        normal = ResourceEvent(
            timestamp=datetime.now(UTC),
            id="stream:1",
            resource="backend/test",
            revision="r1",
            state="ready",
        )
        gap = GapEvent(timestamp=datetime.now(UTC), message="History unavailable")

        async def handler(request: httpx.Request) -> httpx.Response:
            """Rotate history on the second connection and inspect the third cursor."""
            nonlocal status_count
            if request.url.path.endswith("/events"):
                streams.append(request.headers.get("last-event-id"))
                if len(streams) >= 3:
                    done.set()
                event = normal if len(streams) == 1 else gap
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=f"data: {event.model_dump_json()}\n\n",
                )
            status_count += 1
            return httpx.Response(
                200, json=status_payload("stream:0" if status_count == 1 else "stream:1")
            )

        async with PanelClient("http://localhost", httpx.MockTransport(handler)) as api:
            runner = asyncio.create_task(
                follow_status(api, lambda _: None, lambda _: None, retry_delay=0.001)
            )
            async with asyncio.timeout(2):
                await done.wait()
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        assert streams[:3] == [None, "stream:1", None]

    asyncio.run(scenario())


def test_nicegui_page_smoke_with_mock_service() -> None:
    """Build and connect a real NiceGUI page without starting Silkjam or Minecraft."""
    from nicegui.testing import user_simulation

    from tools.dev_panel.view import PanelView

    async def scenario() -> None:
        """Simulate one browser and assert basic management controls are visible."""
        views: list[PanelView] = []

        class HoldingStream(httpx.AsyncByteStream):
            """Keep the management subscription idle until the test disconnects."""

            async def __aiter__(self):
                """Yield a heartbeat and wait without buffering events."""
                yield b": heartbeat\n\n"
                await asyncio.Event().wait()

        async def handler(request: httpx.Request) -> httpx.Response:
            """Expose only the read endpoints used during initial page connection."""
            if request.url.path.endswith("/events"):
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"}, stream=HoldingStream()
                )
            if request.url.path.endswith("/status"):
                return httpx.Response(200, json=status_payload())
            return httpx.Response(200, json={"revision": "r1", "config": EMPTY_CONFIG})

        def page() -> None:
            """Create a separate page-owned session as the real entry point does."""
            views.append(PanelView("http://localhost"))

        transport = httpx.MockTransport(handler)
        with patch(
            "tools.dev_panel.view.PanelClient", side_effect=lambda url: PanelClient(url, transport)
        ):
            async with user_simulation(page) as user:
                try:
                    await user.open("/")
                    await user.should_see("Silkjam · development panel")
                    await user.should_see("Backends")
                    await user.should_see("Connected")
                    view = views[0]
                    original_console = view.console
                    view.toggle_console_size()
                    assert view.console_expanded
                    assert view.console is original_console
                    assert "dev-panel-console-expanded" in view.console_frame._classes
                    assert "height" not in view.console_frame._style
                    assert view.console._style["height"] == "100%"
                    view.push_line(
                        LogEvent(
                            timestamp=datetime.now(UTC),
                            resource="backend/test",
                            source="stdout",
                            message="New output must not reset container sizing",
                        )
                    )
                    assert "dev-panel-console-expanded" in view.console_frame._classes
                    assert "height" not in view.console_frame._style
                    view.toggle_console_size()
                    assert not view.console_expanded
                    assert "dev-panel-console-expanded" not in view.console_frame._classes
                finally:
                    for view in views:
                        await view.disconnect()
            assert all(view.api is None and view.runner is None for view in views)

    asyncio.run(scenario())


def test_preview_and_save_keep_exact_inflight_drafts() -> None:
    """Edits during requests must not inherit preview approval or a newer base revision."""
    from tools.dev_panel.view import PanelView

    async def scenario() -> None:
        """Exercise callbacks without requiring a graphical browser."""
        entered, release = asyncio.Event(), asyncio.Event()
        view = object.__new__(PanelView)
        view.draft = ConfigDraft(text="sent", revision="old")
        view.save_button = SimpleNamespace(disable=lambda: None, set_enabled=lambda _: None)
        view.saving = False
        seen: list[tuple[str, str]] = []

        async def preview(text: str):
            """Hold the result while the user edits the text."""
            entered.set()
            await release.wait()
            return SimpleNamespace(changes=[])

        async def save(text: str, revision: str):
            """Record the submitted text/revision and hold the acceptance response."""
            seen.append((text, revision))
            entered.set()
            await release.wait()
            return ConfigurationAcceptance(revision="new", changes=[])

        api = SimpleNamespace(preview=preview, save=save)
        with (
            patch.object(PanelView, "require_api", return_value=api),
            patch.object(PanelView, "show_preview"),
            patch("tools.dev_panel.view.ui.notify"),
        ):
            pending = asyncio.create_task(view.preview_draft())
            await entered.wait()
            view.draft.edit("edited during preview")
            release.set()
            await pending
            assert not view.draft.can_save
            entered.clear()
            release.clear()
            view.draft.reviewed_text = view.draft.text
            pending = asyncio.create_task(view.save_draft())
            await entered.wait()
            view.draft.edit("edited during save")
            release.set()
            await pending
            assert seen == [("edited during preview", "old")]
            assert view.draft.text == "edited during save"
            assert view.draft.revision == "old"

    asyncio.run(scenario())


def test_relay_validates_names_and_closes_on_early_disconnect() -> None:
    """A canceled browser cannot leak upstream connections or request arbitrary URLs."""
    for name, filename in (("../x", "world_1_1.tar.gz"), ("test", "../secret")):
        with pytest.raises(HTTPException):
            validate_download(name, filename)

    async def scenario() -> None:
        """Cancel after upstream headers but before any archive is buffered."""
        closed = asyncio.Event()

        @asynccontextmanager
        async def download(*_):
            """Simulate a streaming upstream descriptor with guaranteed context cleanup."""
            try:
                yield SimpleNamespace(headers={}, aiter_raw=chunks)
            finally:
                closed.set()

        async def chunks(**_):
            """Wait forever rather than allocating the archive content."""
            await asyncio.Event().wait()
            yield b"unreachable"

        class Api:
            """Minimal owned API pool for testing relay cancellation."""

            async def __aenter__(self):
                """Enter the fake HTTP pool."""
                return SimpleNamespace(download=download)

            async def __aexit__(self, *_):
                """Release the fake HTTP pool."""
                return None

        async def receive():
            """Keep the browser connected until explicit cancellation."""
            await asyncio.Event().wait()

        async def send(_):
            """Accept headers without collecting response bytes."""
            return None

        with patch("tools.dev_panel.web.PanelClient", return_value=Api()):
            response = BackupRelayResponse("http://localhost:8500", "test", "world_1_1.tar.gz")
            task = asyncio.create_task(
                response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
            )
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert closed.is_set()

    asyncio.run(scenario())


def test_guard_covers_http_and_websocket_origins() -> None:
    """NiceGUI's permissive Socket.IO defaults must not bypass the local panel guard."""

    async def scenario() -> None:
        """Send hostile origins directly through the outer ASGI middleware."""
        reached = False
        messages: list[dict] = []

        async def app(*_):
            """Record whether an untrusted request reaches NiceGUI."""
            nonlocal reached
            reached = True

        async def receive():
            """Provide a harmless ASGI request if needed."""
            return {"type": "http.request"}

        async def send(message):
            """Collect only small guard responses."""
            messages.append(message)

        guard = LocalPanelGuard(app, port=8080)
        for protocol in ("http", "websocket"):
            await guard(
                {"type": protocol, "headers": [(b"origin", b"http://evil.test")]}, receive, send
            )
        assert not reached
        assert messages[0]["status"] == 403
        assert messages[-1]["type"] == "websocket.close"

    asyncio.run(scenario())
