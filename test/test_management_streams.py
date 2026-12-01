"""Replay, filtering, subscriber bounds, and console response cleanup."""

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from backend.apps.api.streams import EventResponse, encode_event
from backend.core.events import EventBuffer, SubscriberLimitError
from backend.models.management import (
    CompletedOperation,
    InProgressOperation,
    LogEvent,
    ManagementOperation,
    OperationEvent,
    PendingOperation,
    ResourceEvent,
    StreamEvent,
)
from pydantic import TypeAdapter, ValidationError


def test_stream_event_union_requires_variant_fields() -> None:
    """Validate by discriminator and reject missing or unrelated variant fields."""
    adapter = TypeAdapter(StreamEvent)
    payload = entry("hello").model_dump(mode="json")
    assert isinstance(adapter.validate_python(payload), LogEvent)
    assert adapter.json_schema()["discriminator"]["propertyName"] == "event"
    with pytest.raises(ValidationError):
        adapter.validate_python({**payload, "event": "operation"})
    with pytest.raises(ValidationError):
        adapter.validate_python({**payload, "operation": None})
    with pytest.raises(ValidationError):
        adapter.validate_python({**payload, "event": "unknown"})


def test_events_and_nested_operations_are_immutable_and_shared() -> None:
    """Published events need only a shallow cursor replacement, not recursive copies."""
    operation = PendingOperation(
        id=uuid4(),
        resource="backend/test",
        action="restart",
        created_at=datetime.now(UTC),
    )
    original = OperationEvent(
        timestamp=datetime.now(UTC),
        resource=operation.resource,
        operation=operation,
    )
    buffer = EventBuffer()
    with buffer.subscribe() as subscription:
        buffer.publish(original)
        published = buffer.history[0][0]
        assert isinstance(published, OperationEvent)
        assert published is subscription.queue.get_nowait()
        assert published.operation is operation
        assert original.id == ""
        assert published.id == buffer.watermark
        with pytest.raises(ValidationError, match="frozen"):
            published.resource = "changed"
        with pytest.raises(ValidationError, match="frozen"):
            published.operation.state = "succeeded"
        updated = operation.running().succeed()
        assert updated.state == "succeeded"
        assert published.operation.state == "pending"


def test_operation_states_require_consistent_payloads() -> None:
    """Require completion metadata only on terminal states and enforce transition shapes."""
    pending = PendingOperation(
        id=uuid4(),
        resource="backend/test",
        action="restart",
        created_at=datetime.now(UTC),
    )
    adapter = TypeAdapter(ManagementOperation)
    payload = pending.model_dump(mode="json")
    for state in ("succeeded", "failed"):
        with pytest.raises(ValidationError):
            adapter.validate_python({**payload, "state": state})
    with pytest.raises(ValidationError):
        adapter.validate_python({**payload, "finished_at": datetime.now(UTC)})
    with pytest.raises(ValidationError):
        adapter.validate_python({**payload, "reason": "Not running yet"})
    succeeded = pending.running().succeed()
    failed = pending.fail("Shutdown interrupted")
    assert succeeded.finished_at >= pending.created_at
    assert failed.reason == "Shutdown interrupted"
    with pytest.raises(ValidationError):
        TypeAdapter(InProgressOperation).validate_python(succeeded.model_dump())
    with pytest.raises(ValidationError):
        TypeAdapter(CompletedOperation).validate_python(payload)


def test_resource_events_reject_unknown_health_states() -> None:
    """Catch misspelled state names rather than silently publishing arbitrary strings."""
    with pytest.raises(ValidationError):
        ResourceEvent(
            timestamp=datetime.now(UTC), resource="backend/test", revision="revision", state="reday"
        )


def entry(message: str, resource: str = "backend/test") -> LogEvent:
    """Make a console event without assigning its buffer-owned cursor."""
    return LogEvent(
        timestamp=datetime.now(UTC),
        event="log",
        resource=resource,
        source="stdout",
        message=message,
    )


def test_replay_and_live_filter_use_underlying_cursors() -> None:
    """Filter literal text consistently without dropping events at the replay/live boundary."""
    buffer = EventBuffer()
    buffer.publish(entry("Error [a]."))
    first = buffer.watermark
    buffer.publish(entry("not an error pattern"))
    with buffer.subscribe(tail=200, query="[A].") as subscription:
        assert [item.message for item in subscription.history] == ["Error [a]."]
        buffer.publish(entry("later [a]."))
        assert subscription.queue.get_nowait().message == "later [a]."
    with buffer.subscribe(cursor=first, query="[a].") as replay:
        assert [item.message for item in replay.history if replay.matches(item)] == ["later [a]."]


def test_expired_future_and_foreign_cursors_report_gaps() -> None:
    """Never silently imply complete replay when history is no longer available."""
    buffer = EventBuffer(max_entries=1)
    buffer.publish(entry("one"))
    old = f"{buffer.instance}:0"
    buffer.publish(entry("two"))
    for cursor in (old, "bad", "other:1", f"{buffer.instance}:999"):
        with buffer.subscribe(cursor=cursor) as subscription:
            assert subscription.history[0].event == "gap"


def test_replay_and_live_recheck_resource_permissions() -> None:
    """Maintain an explicit authorization seam for future resource RBAC."""
    buffer = EventBuffer()
    buffer.publish(entry("allowed", "backend/a"))
    buffer.publish(entry("hidden", "backend/b"))
    allowed = {"backend/a"}
    with buffer.subscribe(
        tail=100, permitted=lambda event: event.resource in allowed
    ) as subscription:
        assert [event.message for event in subscription.history] == ["allowed"]
        allowed.clear()
        assert not subscription.matches(subscription.history[0])
        buffer.publish(entry("also hidden", "backend/a"))
        assert subscription.queue.empty()


def test_slow_subscribers_and_byte_history_are_bounded() -> None:
    """Drop slow consumers rather than blocking producers or retaining unbounded data."""
    buffer = EventBuffer(max_bytes=800, queue_limit=1, subscriber_limit=1)
    with buffer.subscribe() as subscription:
        with pytest.raises(SubscriberLimitError):
            with buffer.subscribe():
                pass
        buffer.publish(entry("x" * 400))
        buffer.publish(entry("y" * 400))
        assert buffer.bytes <= 800
        assert len(buffer.history) <= 1
        assert subscription.disconnected
        assert subscription.queue.get_nowait() is None
        assert not buffer.subscribers


def test_sse_encoding_heartbeat_and_terminal_event() -> None:
    """Encode multiline text safely and release consumers after terminal delivery."""

    async def scenario() -> None:
        """Exercise a live stream without requiring a browser or network socket."""
        buffer = EventBuffer()
        with buffer.subscribe() as subscription:
            response = EventResponse(buffer.subscribe())
            response.HEARTBEAT = 0.001
            stream = response.entries(subscription)
            assert await anext(stream) == ": heartbeat\n\n"
            buffer.publish(entry("line one\nline two"))
            encoded = await anext(stream)
            assert "line one\\nline two" in encoded
            assert encoded.count("data:") == 1
            buffer.close()
            assert "event: closed" in await anext(stream)
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
        assert not buffer.subscribers

    asyncio.run(scenario())
    assert "event: log" in encode_event(entry("hello"))


def test_response_cancellation_releases_subscription() -> None:
    """A browser disappearing before log delivery must not consume a subscriber slot."""

    async def scenario() -> None:
        """Cancel an ASGI response while it is waiting for its first event."""
        buffer = EventBuffer()
        response = EventResponse(buffer.subscribe())

        async def receive():
            """Simulate an idle connected browser."""
            await asyncio.Event().wait()

        async def send(message):
            """Accept response headers without buffering an unbounded response body."""
            return None

        task = asyncio.create_task(
            response(
                {"type": "http", "asgi": {"spec_version": "2.4"}},
                receive,
                send,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not buffer.subscribers

    asyncio.run(scenario())
