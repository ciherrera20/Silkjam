import logging
from collections.abc import Callable

import pytest
from backend.models import BackupProperties, RestartBackupProperties
from backend.utils.backup_strategies import (
    format_backups,
    get_fixed_stale_backups,
    get_stale_backups,
)

logger = logging.getLogger(__name__)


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


if __name__ == "__main__":
    backups: list[int] = []
    n = 5
    d = 24
    print("       :", format_backups(backups, 0, n, d))
    for t in range(0, d * 50, d):
        backups = update_backups(backups, t, n, d)
        print(f"t={t:05d}:", format_backups(backups, t, n, d))
