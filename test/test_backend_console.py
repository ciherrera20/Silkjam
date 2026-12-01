"""Raw Java console capture independently of Silkjam operational logging."""

import asyncio
import logging
from contextlib import nullcontext
from pathlib import Path

from backend.core.backend import MCBackend
from backend.models import ServerListing
from backend.models.management import LogEvent
from backend.supervisor import Supervisor


def test_console_records_raw_java_output_only(tmp_path: Path) -> None:
    """Capture pipe text independently of Python logging, without Silkjam lifecycle messages."""
    backend = MCBackend(
        "test", tmp_path, lambda _: nullcontext(40000), ServerListing(enabled=True), Supervisor()
    )
    backend.log.info("Silkjam lifecycle message")
    assert not backend.console.history
    backend.record_console(b"  original Java text\r\n", "stdout", logging.DEBUG)
    first = backend.console.history[0][0]
    assert isinstance(first, LogEvent)
    assert first.message == "  original Java text"
    assert first.source == "stdout"
    backend.record_console(b"x" * 20_000, "stderr", logging.DEBUG)
    captured = backend.console.history[-1][0]
    assert isinstance(captured, LogEvent)
    assert captured.source == "stderr"
    assert captured.message.endswith("[truncated]")
    assert len(captured.message) < 9000


def test_long_console_lines_keep_draining(tmp_path: Path) -> None:
    """Oversized Java output must not terminate the pipe reader or prevent subsequent logs."""

    async def scenario() -> None:
        """Read a deliberately small-limit pipe through the actual console capture path."""
        backend = MCBackend(
            "test",
            tmp_path,
            lambda _: nullcontext(40000),
            ServerListing(enabled=True),
            Supervisor(),
        )
        pipe = asyncio.StreamReader(limit=32)
        pipe.feed_data(b"x" * 100 + b"\nnext line\n")
        pipe.feed_eof()
        await backend.log_pipe(pipe, logging.DEBUG, source="stderr")
        entries = [event for event, _ in backend.console.history]
        assert all(isinstance(event, LogEvent) and event.source == "stderr" for event in entries)
        assert entries[-1].message == "next line"
        assert "[truncated chunk]" in entries[0].message

    asyncio.run(scenario())
