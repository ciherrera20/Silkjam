"""Small atomic writes for configuration and cached metadata."""

import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)


class OutputFile(Protocol):
    @property
    def name(self) -> str: ...

    def fileno(self) -> int: ...

    def flush(self) -> None: ...

    def close(self) -> None: ...


def _sync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError:
        logger.warning(
            "File replacement succeeded, but directory sync failed for %s; "
            "crash durability is uncertain",
            path,
            exc_info=True,
        )


@contextmanager
def atomic_output[T: OutputFile](stream: T, destination: Path) -> Iterator[T]:
    """Own, close, and publish a caller-created temporary file.

    The temporary path must be distinct from the destination and in the same
    directory. External writers must finish before leaving the block and must
    not unlink/replace the temporary file. Never use the handle after exit.
    Only post-replacement directory-sync errors are suppressed (with a warning).
    """
    temporary = Path(stream.name)
    cleanup = False
    try:
        if temporary.resolve() == destination.resolve():
            raise ValueError("Temporary file must differ from destination")
        if temporary.parent.resolve() != destination.parent.resolve():
            raise ValueError("Temporary file must be beside destination")
        cleanup = True
        if destination.exists():
            os.fchmod(stream.fileno(), destination.stat().st_mode & 0o777)
        yield stream
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        temporary.replace(destination)
        _sync_directory(destination.parent)
    finally:
        try:
            stream.close()
        finally:
            if cleanup:
                temporary.unlink(missing_ok=True)


def atomic_write(path: Path, contents: str) -> None:
    """Replace a file only after its complete replacement has been written."""
    with atomic_output(
        tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ),
        path,
    ) as stream:
        stream.write(contents)
