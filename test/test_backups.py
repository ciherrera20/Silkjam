import asyncio
import logging
import tarfile
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

import pytest
from backend.core.backup_manager import Backup, MCBackupManager
from backend.models import BackupClock, BackupProperties, RestartBackupProperties
from backend.utils.backup_strategies import (
    format_backups,
    get_fixed_stale_backups,
    get_stale_backups,
)
from mctools import AsyncRCONClient

logger = logging.getLogger(__name__)


def unused_rcon_client_factory() -> AbstractAsyncContextManager[AsyncRCONClient]:
    raise AssertionError("RCON should not be used by this test")


async def unused_restart(_: RestartBackupProperties) -> None:
    raise AssertionError("Restart should not be used by this test")


def make_backup_manager(root: Path, properties: BackupProperties) -> MCBackupManager:
    return MCBackupManager(
        "test",
        root,
        properties,
        unused_rcon_client_factory,
        lambda: False,
        unused_restart,
    )


def update_backups(
    backups: list[int],
    t: int,
    n: int,
    d: int = 1,
    base: int = 2,
    key: Callable[[int], int] = lambda x: x,
) -> list[int]:
    stale_backups = get_stale_backups(backups, t, n, d, base, key=key)
    return [backup for backup in backups if backup not in stale_backups] + [t]


def test_fixed_retention_reserves_slot_for_new_backup() -> None:
    assert get_fixed_stale_backups([1], max_backups=1) == {1}
    assert get_fixed_stale_backups([1, 2, 3], max_backups=2) == {1, 2}


def test_backup_when_running_defaults_to_disabled() -> None:
    properties = BackupProperties(interval=60, max_backups=1, enabled=True)

    assert properties.backup_when_running == "disabled"


def test_restart_announcement_schedule_requires_descending_unique_values() -> None:
    with pytest.raises(ValueError, match="descending"):
        RestartBackupProperties(announce_at=[30, 60])
    with pytest.raises(ValueError, match="unique"):
        RestartBackupProperties(announce_at=[30, 30])


def test_missing_backup_is_due_without_an_interval(tmp_path: Path) -> None:
    backup_manager = make_backup_manager(
        tmp_path,
        BackupProperties(interval=None, max_backups=1, enabled=True),
    )

    assert backup_manager.backup_due([], game_ticks=0)


def test_gameplay_clock_uses_world_ticks(tmp_path: Path) -> None:
    backup_manager = make_backup_manager(
        tmp_path,
        BackupProperties(interval=1, max_backups=1, enabled=True),
    )
    backup = Backup(tmp_path / "world_1_100.tar.gz", created_at_ns=1, game_ticks=100)

    assert not backup_manager.backup_due([backup], game_ticks=1299)
    assert backup_manager.backup_due([backup], game_ticks=1300)


def test_realtime_clock_uses_archive_creation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backup_manager = make_backup_manager(
        tmp_path,
        BackupProperties(
            interval=1,
            max_backups=1,
            enabled=True,
            clock=BackupClock.REALTIME,
        ),
    )
    backup = Backup(tmp_path / "world_1_100.tar.gz", created_at_ns=1, game_ticks=100)
    monkeypatch.setattr("backend.core.backup_manager.time.time_ns", lambda: 60_000_000_001)

    assert backup_manager.backup_due([backup], game_ticks=100)


def test_archive_is_published_only_after_verification(tmp_path: Path) -> None:
    async def scenario() -> None:
        world = tmp_path / "world"
        world.mkdir()
        (world / "data.txt").write_text("world data")
        manager = make_backup_manager(
            tmp_path, BackupProperties(interval=60, max_backups=1, enabled=True)
        )
        manager.backup_root.mkdir()
        backup = await manager._create_world_archive(100)
        with tarfile.open(backup.path) as archive:
            assert "./data.txt" in archive.getnames()
        assert list(manager.backup_root.iterdir()) == [backup.path]

    asyncio.run(scenario())


def test_archive_retry_keeps_the_supplied_file_open(tmp_path: Path) -> None:
    async def scenario() -> None:
        manager = make_backup_manager(
            tmp_path, BackupProperties(interval=60, max_backups=1, enabled=True)
        )
        manager.backup_root.mkdir()
        manager.TAR_RETRY_INTERVAL = 0
        inodes: list[int] = []

        async def run_process(*args: str | Path, **kwargs: object) -> tuple[int, bytes, bytes]:
            temporary = Path(args[2])
            if args[1] == "-czf":
                inodes.append(temporary.stat().st_ino)
                temporary.write_bytes(b"archive")
                if len(inodes) == 1:
                    return 1, b"", b"file changed as we read it"
            else:
                assert not list(manager.backup_root.glob("*.tar.gz"))
            return 0, b"", b""

        manager._run_process = run_process
        backup = await manager._create_world_archive(100)
        assert len(inodes) == 2
        assert inodes[0] == inodes[1] == backup.path.stat().st_ino
        assert backup.path.read_bytes() == b"archive"

    asyncio.run(scenario())


if __name__ == "__main__":
    backups: list[int] = []
    n = 5
    d = 24
    print("       :", format_backups(backups, 0, n, d))
    for t in range(0, d * 50, d):
        backups = update_backups(backups, t, n, d)
        print(f"t={t:05d}:", format_backups(backups, t, n, d))
