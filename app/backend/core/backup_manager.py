import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import nbtlib
from mctools import AsyncRCONClient

from backend.core.backup_access import BACKUP_REGEX, parse_backup_name
from backend.models import (
    BackupClock,
    BackupProperties,
    BackupStrategy,
    RconFlushBackupProperties,
    RestartBackupProperties,
)
from backend.supervisor import BaseUnit
from backend.utils.backup_strategies import get_fixed_stale_backups, get_stale_backups
from backend.utils.logger_adapters import PrefixLoggerAdapter
from backend.utils.persistence import atomic_output

logger = logging.getLogger(__name__)

type AsyncRCONClientFactory = Callable[[], AbstractAsyncContextManager[AsyncRCONClient]]
type IsServerRunning = Callable[[], bool]
type RestartForBackup = Callable[[RestartBackupProperties], Awaitable[None]]


@dataclass(frozen=True)
class Backup:
    path: Path
    created_at_ns: int
    game_ticks: int


class MCBackupManager(BaseUnit):
    """Coordinate safe offline and best-effort live backups for one backend."""

    BACKUP_REGEX = BACKUP_REGEX
    CHECK_INTERVAL = 60
    FAILURE_BACKOFF_INITIAL = 60
    FAILURE_BACKOFF_MAX = 3600
    RCON_TIMEOUT = 30
    TAR_TIMEOUT = 900
    TAR_RETRIES = 3
    TAR_RETRY_INTERVAL = 5

    def __init__(
        self,
        server_name: str,
        root: Path,
        properties: BackupProperties,
        arcon_client_factory: AsyncRCONClientFactory,
        server_running: IsServerRunning,
        restart_for_backup: RestartForBackup,
    ):
        super().__init__()
        self.server_name = server_name
        self.root = root
        self.backup_root = root / "backups"
        self.properties = properties
        self.arcon_client_factory = arcon_client_factory
        self.server_running = server_running
        self.restart_for_backup = restart_for_backup
        self.log = PrefixLoggerAdapter(logger, {"server": server_name})

        self._lock = asyncio.Lock()
        self._policy_lock = asyncio.Lock()
        self._next_attempt = 0.0
        self._failure_backoff = self.FAILURE_BACKOFF_INITIAL
        self.failure_count = 0

    @property
    def busy(self) -> bool:
        """Report archive/restart ownership before accepting a conflicting manual action."""
        return self._policy_lock.locked() or self._lock.locked()

    @asynccontextmanager
    async def lifecycle_action(self) -> AsyncGenerator[None]:
        """Exclude policy changes/restarts while allowing shutdown's offline archive check."""
        async with self._policy_lock:
            yield

    async def _start(self) -> None:
        self.backup_root.mkdir(parents=True, exist_ok=True)

    async def _stop(self, *args: object) -> None:
        return None

    @asynccontextmanager
    async def configuration_update(self) -> AsyncGenerator[None]:
        """Wait for ongoing work before the caller installs policy and backend settings.

        Always acquire the policy lock before the archive lock. Shutdown/startup
        checks use only the archive lock so a restart can request its own backup.
        """
        async with self._policy_lock, self._lock:
            yield

    def load_world_ticks(self) -> int | None:
        level_path = self.root / "world" / "level.dat"
        if not level_path.is_file():
            return None
        nbtfile = nbtlib.load(level_path)
        return int(nbtfile["Data"]["Time"])

    def load_backups(self) -> list[Backup]:
        backups: list[Backup] = []
        self.backup_root.mkdir(parents=True, exist_ok=True)
        for path in self.backup_root.iterdir():
            if not path.is_file():
                continue
            if path.name.endswith(".part"):
                self.log.warning("Removing partial backup %s", path.name)
                path.unlink(missing_ok=True)
                continue
            if parsed := parse_backup_name(path.name):
                backups.append(
                    Backup(
                        path,
                        parsed[0],
                        parsed[1],
                    )
                )
        return backups

    def _clock_value(self, backup: Backup) -> int:
        if self.properties.clock is BackupClock.GAMEPLAY:
            return backup.game_ticks
        return backup.created_at_ns

    def _interval(self) -> int | None:
        if self.properties.interval is None:
            return None
        if self.properties.clock is BackupClock.GAMEPLAY:
            return self.properties.interval * 20 * 60
        return self.properties.interval * 60 * 1_000_000_000

    def backup_due(self, backups: list[Backup], game_ticks: int) -> bool:
        if not self.properties.enabled or self.properties.max_backups == 0:
            return False
        if not backups:
            return True
        interval = self._interval()
        if interval is None:
            return False
        current = game_ticks if self.properties.clock is BackupClock.GAMEPLAY else time.time_ns()
        return current - max(self._clock_value(backup) for backup in backups) >= interval

    def _stale_backups(self, backups: list[Backup], game_ticks: int) -> set[Backup]:
        if self.properties.strategy is BackupStrategy.FIXED:
            return get_fixed_stale_backups(backups, self.properties.max_backups)
        current = game_ticks if self.properties.clock is BackupClock.GAMEPLAY else time.time_ns()
        interval = self._interval()
        if interval is None:
            return get_fixed_stale_backups(backups, self.properties.max_backups)
        return get_stale_backups(
            backups,
            current,
            self.properties.max_backups,
            interval,
            key=self._clock_value,
        )

    async def _run_process(
        self, *args: str | Path, timeout: int, stdout: int, stderr: int
    ) -> tuple[int, bytes, bytes]:
        process = await asyncio.create_subprocess_exec(*args, stdout=stdout, stderr=stderr)
        try:
            stdout_b, stderr_b = await asyncio.wait_for(process.communicate(), timeout)
        except BaseException:
            if process.returncode is None:
                process.terminate()
                with suppress(ProcessLookupError, TimeoutError):
                    await asyncio.wait_for(process.wait(), 10)
                if process.returncode is None:
                    process.kill()
                    with suppress(ProcessLookupError):
                        await process.wait()
            raise
        assert process.returncode is not None
        return process.returncode, stdout_b or b"", stderr_b or b""

    async def _create_world_archive(self, game_ticks: int) -> Backup:
        created_at_ns = time.time_ns()
        name = f"world_{created_at_ns}_{game_ticks}.tar.gz"
        backup = self.backup_root / name
        tmp = self.backup_root / f"{name}.part"
        with atomic_output(tmp.open("w+b"), backup):
            for attempt in range(1, self.TAR_RETRIES + 1):
                returncode, _, stderr = await self._run_process(
                    "tar",
                    "-czf",
                    tmp,
                    "-C",
                    self.root / "world",
                    ".",
                    timeout=self.TAR_TIMEOUT,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stderr_text = stderr.decode("utf-8", errors="replace").strip()
                if returncode == 0:
                    verify_code, _, verify_stderr = await self._run_process(
                        "tar",
                        "-tzf",
                        tmp,
                        timeout=self.TAR_TIMEOUT,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    if verify_code == 0:
                        return Backup(backup, created_at_ns, game_ticks)
                    raise RuntimeError(
                        f"Could not validate backup {name}: "
                        f"{verify_stderr.decode('utf-8', errors='replace').strip()}"
                    )
                changed_while_reading = returncode == 1 and "file changed as we read it" in (
                    stderr_text.lower()
                )
                if changed_while_reading and attempt < self.TAR_RETRIES:
                    self.log.warning(
                        "Backup %s changed while archiving; retrying (%s/%s)",
                        name,
                        attempt,
                        self.TAR_RETRIES,
                    )
                    await asyncio.sleep(self.TAR_RETRY_INTERVAL)
                    continue
                raise RuntimeError(
                    f"Creating backup {name} failed with return code {returncode}: {stderr_text}"
                )
            raise RuntimeError(f"Creating backup {name} exhausted all retries")

    @asynccontextmanager
    async def _autosave_off(self) -> AsyncGenerator[AsyncRCONClient]:
        async with self.arcon_client_factory() as client:
            response = await asyncio.wait_for(client.command("save-off"), self.RCON_TIMEOUT)
            if "Automatic saving is now disabled" in response:
                restore_autosave = True
            elif "Saving is already turned off" in response:
                restore_autosave = False
            else:
                raise RuntimeError(f"save-off command failed with response: {response}")
            try:
                yield client
            finally:
                if restore_autosave:
                    response = await asyncio.wait_for(client.command("save-on"), self.RCON_TIMEOUT)
                    if "Automatic saving is now enabled" not in response:
                        raise RuntimeError(f"save-on command failed with response: {response}")

    async def _commit_backup(self, backups: list[Backup], game_ticks: int) -> None:
        started_at = time.monotonic()
        self.log.info("Creating backup")
        backup = await self._create_world_archive(game_ticks)
        self.log.info(
            "Created and verified backup %s (%.1f MiB) in %.1f seconds",
            backup.path.name,
            backup.path.stat().st_size / (1024 * 1024),
            time.monotonic() - started_at,
        )
        removed = 0
        for stale_backup in self._stale_backups(backups, game_ticks):
            self.log.info("Removing stale backup %s", stale_backup.path.name)
            stale_backup.path.unlink(missing_ok=True)
            removed += 1
        self.log.info(
            "Backup retention cleanup finished: removed %s stale backups; %s backups retained",
            removed,
            len(backups) + 1 - removed,
        )

    async def _create_live_backup(self, backups: list[Backup], game_ticks: int) -> None:
        mode = self.properties.backup_when_running
        assert isinstance(mode, RconFlushBackupProperties)
        async with self._autosave_off() as client:
            await asyncio.wait_for(client.command("say Backing up world"), self.RCON_TIMEOUT)
            command = "save-all flush" if mode.force_flush else "save-all"
            response = await asyncio.wait_for(client.command(command), self.RCON_TIMEOUT)
            if "Saved the game" not in response:
                raise RuntimeError(f"{command} command failed with response: {response}")
            await self._commit_backup(backups, game_ticks)
            await asyncio.wait_for(client.command("say §2Backup succeeded"), self.RCON_TIMEOUT)
        self.log.info("Live backup finished; automatic saving restored to its previous state")

    async def _reconcile(self, *, offline: bool | None) -> RestartBackupProperties | None:
        """Evaluate eligibility and serialize archive work under the current policy."""
        async with self._lock:
            if offline is None:
                offline = not self.server_running()
            if time.monotonic() < self._next_attempt:
                return None
            game_ticks = self.load_world_ticks()
            if game_ticks is None:
                self.log.debug("Skipping backup check because world data does not exist yet")
                return None
            backups = self.load_backups()
            if not self.backup_due(backups, game_ticks):
                return None
            if offline:
                await self._commit_backup(backups, game_ticks)
                self.log.info("Offline backup finished")
                self._failure_backoff = self.FAILURE_BACKOFF_INITIAL
                return None
            mode = self.properties.backup_when_running
            if mode == "disabled":
                self.log.debug("Backup is due but deferred until the server is offline")
                return None
            if isinstance(mode, RconFlushBackupProperties):
                await self._create_live_backup(backups, game_ticks)
                self._failure_backoff = self.FAILURE_BACKOFF_INITIAL
                return None
            return mode

    async def check_now(self, *, offline: bool | None = None) -> None:
        """Reconcile backups, optionally requiring an offline world."""

        try:
            if offline is True:
                # A restart's shutdown/startup can re-enter here while it owns
                # the policy lock. Never require that lock for an offline backup.
                await self._reconcile(offline=True)
            else:
                async with self._policy_lock:
                    # Re-evaluate after waiting; an earlier restart may already
                    # have created the required backup or changed server state.
                    restart_properties = await self._reconcile(offline=offline)
                    if restart_properties is not None:
                        await self.restart_for_backup(restart_properties)
        except Exception as err:
            self.failure_count += 1
            self.log.exception("Backup check failed: %s", err)
            self._next_attempt = time.monotonic() + self._failure_backoff
            self._failure_backoff = min(self._failure_backoff * 2, self.FAILURE_BACKOFF_MAX)

    async def run(self) -> None:
        while True:
            await self.check_now()
            await asyncio.sleep(self.CHECK_INTERVAL)

    def __repr__(self) -> str:
        return f"MCBackupManager('{self.server_name}')"
