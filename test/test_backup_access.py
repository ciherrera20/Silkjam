"""Read-only backup discovery and descriptor-safe retention races."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from backend.core.backup_access import download_archive, list_archives, parse_backup_name

NAME = "world_1000000001_1200.tar.gz"


def directory(root: Path) -> Path:
    """Create a configured backend's backup directory for isolated archive fixtures."""
    path = root / "servers" / "test" / "backups"
    path.mkdir(parents=True)
    return path


def test_listing_is_nonmutating_sorted_and_typed(tmp_path: Path) -> None:
    """Decode timestamps/ticks and ignore unrelated, partial, and symlinked files."""
    root = directory(tmp_path)
    (root / NAME).write_bytes(b"archive")
    (root / "world_2000000000_2400.tar.gz").write_bytes(b"new")
    partial = root / "world_1_1.tar.gz.part"
    partial.write_bytes(b"partial")
    (root / "world_3_3.tar.gz").symlink_to(root / NAME)
    (root / "world_4_4.tar.gz").mkdir()
    listing = list_archives(tmp_path, "test")
    assert len(listing) == 2
    assert listing[1].created_at == datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)
    assert listing[1].gameplay_ticks == 1200
    assert listing[1].gameplay_seconds == 60
    assert listing[1].size_bytes == 7
    assert partial.exists()


def test_missing_directory_is_not_created(tmp_path: Path) -> None:
    """An empty read must not initialize runtime directories."""
    assert list_archives(tmp_path, "test") == []
    assert not (tmp_path / "servers").exists()


def test_open_archive_survives_retention_unlink(tmp_path: Path) -> None:
    """Keep the same descriptor rather than reopening a disappearing pathname."""
    root = directory(tmp_path)
    (root / NAME).write_bytes(b"payload")
    with download_archive(tmp_path, "test", NAME) as archive:
        assert archive.filename == NAME
        assert archive.size_bytes == len(b"payload")
        with pytest.raises(AttributeError):
            archive.filename = "other.tar.gz"
        (root / NAME).unlink()
        assert archive.file.read() == b"payload"
    assert archive.file.closed
    with pytest.raises(FileNotFoundError):
        download_archive(tmp_path, "test", NAME)


@pytest.mark.parametrize("name", ["../secret", "x/../../secret", "%2e%2e", "no.tar.gz"])
def test_invalid_archive_names_are_rejected(tmp_path: Path, name: str) -> None:
    """Reject arbitrary paths before opening them."""
    directory(tmp_path)
    with pytest.raises(FileNotFoundError):
        download_archive(tmp_path, "test", name)
    assert parse_backup_name(name) is None


def test_symlinks_and_special_files_are_rejected(tmp_path: Path) -> None:
    """Never follow symlinks or block opening a FIFO disguised as an archive."""
    root = directory(tmp_path)
    (tmp_path / "secret").write_bytes(b"private")
    (root / NAME).symlink_to(tmp_path / "secret")
    with pytest.raises(OSError):
        download_archive(tmp_path, "test", NAME)
    (root / NAME).unlink()
    os.mkfifo(root / NAME)
    with pytest.raises(FileNotFoundError):
        download_archive(tmp_path, "test", NAME)
    (root / NAME).unlink()
    root.rmdir()
    root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(OSError):
        download_archive(tmp_path, "test", NAME)
