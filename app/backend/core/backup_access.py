"""Read-only archive discovery and descriptor-based downloads confined to server roots."""

import os
import re
import stat
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Self

from backend.models.management import BackupListing

BACKUP_REGEX = re.compile(r"world_(?P<created_at>\d{1,20})_(?P<game_ticks>\d{1,20})\.tar\.gz")


def parse_backup_name(filename: str) -> tuple[int, int] | None:
    """Parse recognized completed filenames without touching the filesystem."""
    match = BACKUP_REGEX.fullmatch(filename)
    if match is None:
        return None
    return int(match["created_at"]), int(match["game_ticks"])


@contextmanager
def backup_directory(root: Path, name: str) -> Iterator[int]:
    """Open each untrusted directory component without following symlinks on Linux."""
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
        raise FileNotFoundError("Unknown backend")
    descriptors: list[int] = []
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        descriptors.append(os.open(root / "servers", flags))
        descriptors.append(os.open(name, flags, dir_fd=descriptors[-1]))
        descriptors.append(os.open("backups", flags, dir_fd=descriptors[-1]))
        yield descriptors[-1]
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


class OpenedArchive(AbstractContextManager["OpenedArchive"]):
    """Own a validated archive descriptor and its matching attachment metadata."""

    def __init__(self, directory: int, filename: str) -> None:
        """Derive metadata only after safely opening a recognized regular archive."""
        if parse_backup_name(filename) is None:
            raise FileNotFoundError("Unknown archive")
        descriptor = os.open(
            filename,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory,
        )
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise FileNotFoundError("Not a regular archive")
            self._file = os.fdopen(descriptor, "rb")
            self._filename = filename
            self._size_bytes = metadata.st_size
        except BaseException:
            os.close(descriptor)
            raise

    @property
    def file(self) -> BinaryIO:
        """Return the validated descriptor's stream without reopening its pathname."""
        return self._file

    @property
    def filename(self) -> str:
        """Return the validated attachment basename associated with the descriptor."""
        return self._filename

    @property
    def size_bytes(self) -> int:
        """Return the file size captured from the open regular archive."""
        return self._size_bytes

    def __enter__(self) -> Self:
        """Expose the owned descriptor within a bounded transfer or metadata read."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release the descriptor on successful completion or interruption."""
        self._file.close()


def list_archives(root: Path, name: str) -> list[BackupListing]:
    """List completed backups without creating directories or removing partial files."""
    entries: list[BackupListing] = []
    try:
        with backup_directory(root, name) as directory:
            for filename in os.listdir(directory):
                parsed = parse_backup_name(filename)
                if parsed is None:
                    continue
                created_ns, ticks = parsed
                try:
                    with OpenedArchive(directory, filename) as archive:
                        size = archive.size_bytes
                    created_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
                        microseconds=created_ns // 1000,
                    )
                except OSError, OverflowError:
                    continue
                entries.append(
                    BackupListing(
                        filename=filename,
                        created_at=created_at,
                        gameplay_ticks=ticks,
                        gameplay_seconds=ticks / 20,
                        size_bytes=size,
                    )
                )
    except FileNotFoundError:
        return []
    return sorted(
        entries, key=lambda item: parse_backup_name(item.filename) or (0, 0), reverse=True
    )


def download_archive(root: Path, name: str, filename: str) -> OpenedArchive:
    """Keep the opened archive valid even if retention unlinks its pathname later."""
    with backup_directory(root, name) as directory:
        return OpenedArchive(directory, filename)
