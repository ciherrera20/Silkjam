"""Bounded event-loop-owned replay buffers shared by management and console streams."""

import asyncio
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

from backend.models.management import ClosedEvent, GapEvent, StreamEvent


class SubscriberLimitError(Exception):
    """Indicate that a stream cannot accept another bounded subscriber."""


class Subscription:
    """Hold an atomic history/live subscription; close it when the consumer disconnects."""

    def __init__(
        self,
        buffer: EventBuffer,
        history: list[StreamEvent],
        permitted: Callable[[StreamEvent], bool],
        query: str,
    ) -> None:
        """Capture replay and a live queue without yielding to event publication."""
        self.buffer = buffer
        self.history = history
        self.permitted = permitted
        self.query = query.casefold()
        self.queue: asyncio.Queue[StreamEvent | None] = asyncio.Queue(buffer.queue_limit)
        self.disconnected = False

    def matches(self, event: StreamEvent) -> bool:
        """Recheck permission on delivery and apply literal filtering only to log entries."""
        if event.event in {"gap", "closed"}:
            return True
        return self.permitted(event) and (
            event.event != "log" or self.query in (event.message or "").casefold()
        )


class EventBuffer:
    """Publish on one event loop without blocking producers; retain bounded replay history."""

    def __init__(
        self,
        *,
        max_entries: int = 1000,
        max_bytes: int = 2_000_000,
        queue_limit: int = 128,
        subscriber_limit: int = 16,
    ) -> None:
        """Set entry/byte limits; each subscriber's memory is also bounded by entry size."""
        self.instance = uuid4().hex
        self.sequence = 0
        self.history: deque[tuple[StreamEvent, int]] = deque()
        self.bytes = 0
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.queue_limit = queue_limit
        self.subscriber_limit = subscriber_limit
        self.subscribers: set[Subscription] = set()
        self.closed = False

    @property
    def watermark(self) -> str:
        """Return the cursor corresponding to all publications so far."""
        return f"{self.instance}:{self.sequence}"

    def publish(self, event: StreamEvent) -> None:
        """Stamp an immutable event and share it across history and subscriber queues."""
        if self.closed:
            return
        self.sequence += 1
        event = event.model_copy(update={"id": self.watermark})
        size = len(event.model_dump_json().encode())
        # All producers use bounded entries; fail closed if a future producer does not.
        if size > 64_000:
            raise ValueError("Stream event exceeds entry limit")
        self.history.append((event, size))
        self.bytes += size
        while len(self.history) > self.max_entries or self.bytes > self.max_bytes:
            _, removed = self.history.popleft()
            self.bytes -= removed
        for subscriber in tuple(self.subscribers):
            if not subscriber.matches(event):
                continue
            try:
                subscriber.queue.put_nowait(event)
            except asyncio.QueueFull:
                self._discard(subscriber)

    def _discard(self, subscriber: Subscription) -> None:
        """Remove a consumer and wake delivery without affecting producers or other clients."""
        self.subscribers.discard(subscriber)
        subscriber.disconnected = True
        while not subscriber.queue.empty():
            subscriber.queue.get_nowait()
        subscriber.queue.put_nowait(None)

    @contextmanager
    def subscribe(
        self,
        *,
        cursor: str | None = None,
        tail: int = 0,
        query: str = "",
        permitted: Callable[[StreamEvent], bool] = lambda _: True,
    ) -> Iterator[Subscription]:
        """Atomically register replay/live delivery; cursors track the unfiltered stream."""
        if self.closed:
            raise SubscriberLimitError("Stream is closed")
        if len(self.subscribers) >= self.subscriber_limit:
            raise SubscriberLimitError("Too many stream subscribers")
        history = [event for event, _ in self.history]
        if cursor is not None:
            try:
                instance, raw_sequence = cursor.split(":", 1)
                sequence = int(raw_sequence)
                oldest = int(history[0].id.split(":")[1]) if history else self.sequence + 1
                valid = instance == self.instance and oldest - 1 <= sequence <= self.sequence
            except ValueError:
                valid, sequence = False, -1
            if valid:
                history = [event for event in history if int(event.id.split(":")[1]) > sequence]
            else:
                history.insert(
                    0,
                    GapEvent(
                        timestamp=datetime.now(UTC),
                        event="gap",
                        message="Replay history unavailable",
                    ),
                )
        else:
            # Tail counts matching entries, not unrelated filtered messages.
            history = [
                event
                for event in history
                if permitted(event)
                and (event.event != "log" or query.casefold() in (event.message or "").casefold())
            ]
            history = history[-tail:] if tail else []
        subscription = Subscription(self, history, permitted, query)
        self.subscribers.add(subscription)
        try:
            yield subscription
        finally:
            self._discard(subscription)

    def close(self) -> None:
        """Publish a terminal event and wake subscribers when the owning resource retires."""
        if self.closed:
            return
        self.publish(ClosedEvent(timestamp=datetime.now(UTC)))
        self.closed = True
