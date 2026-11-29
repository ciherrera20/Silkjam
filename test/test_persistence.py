import asyncio
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from backend.utils.persistence import atomic_output, atomic_write


def test_publish_closes_handle_first_and_preserves_permissions(tmp_path: Path) -> None:
    destination = tmp_path / "file"
    destination.write_text("old")
    destination.chmod(0o640)
    partial = tmp_path / "file.part"
    stream = partial.open("w+b")
    replace = Path.replace

    def checked_replace(source: Path, target: Path) -> Path:
        assert stream.closed
        return replace(source, target)

    with patch.object(Path, "replace", checked_replace):
        with atomic_output(stream, destination) as output:
            output.write(b"new")
            assert destination.read_text() == "old"
    assert destination.read_bytes() == b"new"
    assert destination.stat().st_mode & 0o777 == 0o640
    assert not partial.exists()


def test_failed_content_creation_closes_and_cleans_up(tmp_path: Path) -> None:
    destination = tmp_path / "file"
    destination.write_text("old")
    partial = tmp_path / "file.part"
    stream = partial.open("w+b")
    with pytest.raises(RuntimeError, match="failed"):
        with atomic_output(stream, destination):
            raise RuntimeError("failed")
    assert stream.closed
    assert not partial.exists()
    assert destination.read_text() == "old"


def test_file_sync_failure_preserves_destination(tmp_path: Path) -> None:
    destination = tmp_path / "file"
    destination.write_text("old")
    with patch("backend.utils.persistence.os.fsync", side_effect=OSError("sync failed")):
        with pytest.raises(OSError, match="sync failed"):
            atomic_write(destination, "new")
    assert destination.read_text() == "old"
    assert list(tmp_path.iterdir()) == [destination]


def test_directory_sync_failure_warns_but_keeps_published_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    destination = tmp_path / "file"
    sync = os.fsync

    def fail_directory(descriptor: int) -> None:
        import stat

        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("directory sync failed")
        sync(descriptor)

    with caplog.at_level(logging.WARNING):
        with patch("backend.utils.persistence.os.fsync", side_effect=fail_directory):
            atomic_write(destination, "new")
    assert destination.read_text() == "new"
    assert "crash durability is uncertain" in caplog.text
    assert list(tmp_path.iterdir()) == [destination]


def test_cancellation_does_not_publish_or_leave_partial(tmp_path: Path) -> None:
    async def scenario() -> None:
        destination = tmp_path / "file"
        destination.write_text("old")
        partial = tmp_path / "file.part"
        stream = partial.open("w+b")
        entered = asyncio.Event()

        async def writer() -> None:
            with atomic_output(stream, destination):
                entered.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(writer())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stream.closed
        assert not partial.exists()
        assert destination.read_text() == "old"

    asyncio.run(scenario())
