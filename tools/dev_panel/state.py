"""Per-page draft ownership and bounded reconnection loops independent of NiceGUI widgets."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from backend.models.configuration_views import ConfigurationSnapshot, ConfigurationStatus
from backend.models.management import LogEvent, StreamEvent

from .client import PanelClient, newer_than


@dataclass
class ConfigDraft:
    """Keep editor text and its original revision isolated from background status refreshes."""

    text: str = ""
    revision: str = ""
    reviewed_text: str | None = None

    def load(self, snapshot: ConfigurationSnapshot) -> None:
        """Replace the draft only on an explicit load or initial page setup."""
        self.text = snapshot.config.model_dump_json(indent=2, by_alias=True)
        self.revision = snapshot.revision
        self.reviewed_text = None

    def edit(self, text: str) -> None:
        """Invalidate preview approval whenever the actual draft changes."""
        if text != self.text:
            self.reviewed_text = None
        self.text = text

    @property
    def can_save(self) -> bool:
        """Allow saving only the exact nonempty revision-backed draft that was previewed."""
        return bool(self.revision) and self.reviewed_text == self.text


@dataclass(frozen=True)
class StreamFailure:
    """Pass producer failures through the same bounded queue as management events."""

    error: Exception


class ReplayGap(Exception):
    """Require a fresh management subscription and authoritative snapshot."""


async def queue_events(
    frames: AsyncIterator[StreamEvent],
    queue: asyncio.Queue[StreamEvent | StreamFailure | None],
) -> None:
    """Bound per-page buffering during snapshots while preserving stream order."""
    try:
        async for event in frames:
            await queue.put(event)
    except Exception as error:
        await queue.put(StreamFailure(error))
    else:
        await queue.put(None)


async def follow_status(
    api: PanelClient,
    on_status: Callable[[ConfigurationStatus], None],
    on_connection: Callable[[str], None],
    *,
    retry_delay: float = 1,
) -> None:
    """Subscribe before snapshots, resume cursors, and debounce status refreshes on events."""
    cursor: str | None = None
    delay = retry_delay
    while True:
        try:
            on_connection("Connecting…")
            async with api.events(cursor=cursor) as frames, asyncio.TaskGroup() as tasks:
                queue: asyncio.Queue[StreamEvent | StreamFailure | None] = asyncio.Queue(128)
                pump = tasks.create_task(queue_events(frames, queue))
                try:
                    snapshot = await api.status()
                    watermark = snapshot.runtime.event_watermark
                    cursor = watermark
                    on_status(snapshot)
                    on_connection("Connected")
                    delay = retry_delay
                    while True:
                        item = await queue.get()
                        if isinstance(item, StreamFailure):
                            raise item.error
                        if item is None or item.event == "closed":
                            raise ConnectionError("Management stream closed")
                        if item.event == "gap":
                            cursor = None
                            raise ReplayGap("Management history gap")
                        if not newer_than(item.id, watermark):
                            continue
                        # Bound refresh rate while the pump buffers at most 128 entries.
                        await asyncio.sleep(0.15)
                        snapshot = await api.status()
                        watermark = snapshot.runtime.event_watermark
                        cursor = watermark
                        on_status(snapshot)
                finally:
                    pump.cancel()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # TaskGroup may wrap errors; either way a fresh snapshot re-establishes state.
            on_connection(f"Disconnected / stale; reconnecting ({type(error).__name__})")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)


async def follow_logs(
    api: PanelClient,
    name: str,
    query: str,
    on_line: Callable[[LogEvent], None],
    on_notice: Callable[[str], None],
    *,
    retry_delay: float = 1,
) -> None:
    """Reconnect one selected console, preserving its unfiltered cursor until filters change."""
    cursor: str | None = None
    delay = retry_delay
    while True:
        try:
            async with api.events(backend=name, query=query, cursor=cursor) as frames:
                on_notice("Console connected")
                delay = retry_delay
                async for event in frames:
                    if event.event == "gap":
                        cursor = None
                        on_notice("History gap: older console lines are no longer available")
                    elif event.event == "closed":
                        on_notice("Console closed: backend removed or service stopped")
                        return
                    elif event.event == "log":
                        cursor = event.id
                        on_line(event)
                raise ConnectionError("Console stream ended")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            on_notice(f"Console disconnected; reconnecting ({type(error).__name__})")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 15)
