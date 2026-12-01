"""SSE response lifecycle and bounded heartbeats without coupling producers to HTTP."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, ExitStack

from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from backend.core.events import SubscriberLimitError, Subscription
from backend.models.management import StreamEvent


def encode_event(event: StreamEvent) -> str:
    """Encode JSON as a single SSE data line, escaping embedded newlines safely."""
    identifier = f"id: {event.id}\n" if event.id else ""
    return f"{identifier}event: {event.event}\ndata: {event.model_dump_json()}\n\n"


class EventResponse(StreamingResponse):
    """Own a subscription through the ASGI response, including early cancellation."""

    HEARTBEAT = 15.0

    def __init__(self, subscription: AbstractContextManager[Subscription]) -> None:
        """Prepare replay/live streaming with caching and intermediary buffering disabled."""
        self.subscription_context = subscription
        super().__init__(
            iter(()),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    async def entries(self, subscription: Subscription) -> AsyncIterator[str]:
        """Deliver authorized replay then live entries, with periodic heartbeat comments."""
        for event in subscription.history:
            if subscription.disconnected:
                return
            if subscription.matches(event):
                yield encode_event(event)
                if event.event == "closed":
                    return
        subscription.history.clear()
        while not subscription.disconnected:
            try:
                next_event = await asyncio.wait_for(subscription.queue.get(), self.HEARTBEAT)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            if next_event is None:
                return
            if subscription.matches(next_event):
                yield encode_event(next_event)
                if next_event.event == "closed":
                    return

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Always release subscribers, even when disconnected before iteration starts."""
        with ExitStack() as stack:
            try:
                subscription = stack.enter_context(self.subscription_context)
            except SubscriberLimitError as error:
                await JSONResponse({"detail": str(error)}, status_code=429)(scope, receive, send)
                return
            self.body_iterator = self.entries(subscription)
            await super().__call__(scope, receive, send)
