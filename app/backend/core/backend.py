import asyncio
import base64
import logging
import re
import signal
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractContextManager, asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mctools import AsyncPINGClient, AsyncRCONClient

from backend.core.backup_manager import MCBackupManager
from backend.core.events import EventBuffer
from backend.core.ports import PortProtocol
from backend.core.status_checker import MCStatusChecker
from backend.models import (
    RestartBackupProperties,
    ServerListing,
    ServerProperties,
    Version,
    VoiceChatServerProperties,
)
from backend.models.management import LogEvent
from backend.models.server_state import ServerState
from backend.supervisor import Supervisor, Timer
from backend.utils.logger_adapters import PrefixLoggerAdapter

logger = logging.getLogger(__name__)

type PortCMFactory = Callable[[PortProtocol], AbstractContextManager[int]]
type BackendConfiguration = tuple[ServerListing, str | None]


def format_duration(seconds: int) -> str:
    """Return a short English duration for player-facing restart messages."""

    minutes, seconds = divmod(seconds, 60)
    parts: list[str] = []
    if minutes:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    if seconds or not parts:
        parts.append(f"{seconds} second{'s' if seconds != 1 else ''}")
    return " ".join(parts)


class MCBackend(Supervisor):
    STARTING_SERVER_REGEX = re.compile(rb"^.*:(\d{5}).*$")
    DONE_REGEX = re.compile(rb"^.*Done \(.*$")

    # Minecraft writes its normal console log to stdout. Keep it visible in the
    # Silkjam container log so it remains useful without enabling DEBUG.
    STDOUT_LOG_LEVEL = logging.INFO
    STDERR_LOG_LEVEL = logging.WARNING

    def __init__(
        self,
        name: str,
        root: Path,
        port_factory: PortCMFactory,
        listing: ServerListing,
        supervisor: Supervisor,
        voice_host: str | None = None,
        stop_timeout: int = 90,
        sigint_timeout: int = 90,
        sigterm_timeout: int = 90,
    ):
        super().__init__()
        self.name = name
        self.root: Path = root
        self.port_factory: PortCMFactory = port_factory
        self.listing: ServerListing = listing
        self.state = ServerState.load(self.root)
        self.retiring = False
        self.active_jvm_flags: list[str] | None = None
        self.active_voice_host: str | None = None
        self.supervisor: Supervisor = supervisor
        self.voice_host: str | None = voice_host
        self.stop_timeout: int = stop_timeout
        self.sigint_timeout: int = sigint_timeout
        self.sigterm_timeout: int = sigterm_timeout
        self.log = PrefixLoggerAdapter(logger, {"server": self.name})
        self.console = EventBuffer()
        self.control_in_progress = False
        self.on_status_change: Callable[[], None] = lambda: None

        self.properties = ServerProperties.load(self.root / "server.properties")
        self.voicechat_properties: VoiceChatServerProperties | None = None
        self.icon: str | None = None

        self.server_proc: asyncio.subprocess.Process

        # Create sleep timer unit to stop server process
        self.sleep_timer: Timer = Timer(listing.sleep_properties.timeout)
        self.add_unit(self.sleep_timer, restart=False, stopped=True)

        # Create status checker to check server status
        self.status_checker: MCStatusChecker = MCStatusChecker(
            self.name,
            self.aping_client_factory,
        )
        self.status_checker.on_server_list_ping(self.update_stats)
        self.add_unit(self.status_checker, restart=False, stopped=True)

        self.backup_manager = MCBackupManager(
            self.name,
            self.root,
            self.listing.backup_properties,
            self.arcon_client_factory,
            self.backup_process_active,
            self.restart_for_backup,
        )

        self._online_players = 0  # Keep track of number of players connected to server
        self._online_player_change: asyncio.Event = asyncio.Event()
        self._online_player_change.set()

    @property
    def version(self) -> Version:
        return self.state.version

    @property
    def server_port(self) -> int | None:
        return self.properties.server_port

    @property
    def rcon_port(self) -> int | None:
        return self.properties.rcon_port

    @property
    def voice_port(self) -> int | None:
        if self.voicechat_properties is None:
            return None
        return self.voicechat_properties.port

    @property
    def motd(self) -> str:
        if self.mcproc_running():
            return self.properties.motd
        else:
            return self.listing.sleep_properties.motd or f"§e{self.properties.motd}"

    @property
    def online_players(self) -> int:
        if self.mcproc_running():
            return self._online_players
        else:
            return 0

    @online_players.setter
    def online_players(self, value: int) -> None:
        changed = self._online_players != value
        self._online_players = value
        self._online_player_change.set()
        if changed:
            self.on_status_change()

    @property
    def max_players(self) -> int:
        return self.properties.max_players

    @property
    def waking_kick_msg(self) -> str:
        return self.listing.sleep_properties.waking_kick_msg

    def backup_process_active(self) -> bool:
        return self.mcproc_starting() or self.mcproc_running() or self.mcproc_stopping()

    async def configure(self, get_configuration: Callable[[], BackendConfiguration | None]) -> None:
        """Wait for a safe policy boundary, then install the latest enabled declaration."""
        async with self.backup_manager.configuration_update():
            configuration = get_configuration()
            if configuration is None or self.retiring:
                return
            self.apply_configuration(configuration)

    def apply_configuration(self, configuration: BackendConfiguration) -> None:
        """Install settings synchronously while the caller owns the backup policy boundary."""
        listing, voice_host = configuration
        self.backup_manager.properties = listing.backup_properties.model_copy(deep=True)
        old_timeout = self.listing.sleep_properties.timeout
        self.listing = listing.model_copy(deep=True)
        self.voice_host = voice_host
        self.log.info("Accepted backend configuration update")
        if old_timeout != listing.sleep_properties.timeout:
            self.sleep_timer.timeout = (
                None if self.online_players else listing.sleep_properties.timeout
            )
            if self.sleep_timer.started:
                self.sleep_timer.reset()
            elif self.mcproc_running():
                self.start_unit_nowait(self.sleep_timer)
            self._online_player_change.set()
            if listing.sleep_properties.timeout is None:
                self.start_mcproc()

    def update_stats(self, stats: dict[str, Any]) -> None:
        self.online_players = stats["players"]["online"]
        version = Version(**stats["version"])
        if self.state.version != version:
            self.log.info(
                "Detected Minecraft version %s (protocol %s)", version.name, version.protocol
            )
            self.state.version = version
            self.state.save(self.root)
            self.on_status_change()

    async def _start(self) -> None:
        if hasattr(self, "server_proc") and self.server_proc.returncode is None:
            raise RuntimeError("Cannot start Minecraft while its previous process is still running")
        await super()._start()

        await self.backup_manager.check_now(offline=True)

        # Open and read icon if it exists
        icon_path = self.root / "world" / "icon.png"
        if icon_path.exists():
            self.log.debug("Reading server icon properties")
            with icon_path.open("rb") as f:
                data = f.read()
            self.icon = f"data:image/png;base64,{base64.b64encode(data).decode('utf-8')}"
        else:
            self.icon = None

        # Allocate ports and write server properties
        server_port = self.stack.enter_context(self.port_factory(PortProtocol.TCP))
        rcon_port = self.stack.enter_context(self.port_factory(PortProtocol.TCP))
        self.properties = ServerProperties.load(self.root / "server.properties")
        self.properties.server_port = server_port
        self.properties.rcon_port = rcon_port
        self.properties.enable_rcon = True
        self.properties.rcon_password = (
            "admin" if not self.properties.rcon_password else self.properties.rcon_password
        )
        self.properties.dump(self.root / "server.properties")

        voicechat_properties_path = (
            self.root / "config" / "voicechat" / "voicechat-server.properties"
        )
        self.voicechat_properties = None
        if voicechat_properties_path.exists():
            voice_port = self.stack.enter_context(self.port_factory(PortProtocol.UDP))
            self.voicechat_properties = VoiceChatServerProperties.load(voicechat_properties_path)
            self.voicechat_properties.port = voice_port
            if self.voice_host is not None:
                self.voicechat_properties.voice_host = self.voice_host
            self.voicechat_properties.dump(voicechat_properties_path)
            if self.voice_host is None:
                self.log.warning(
                    "Assigned voice chat UDP port %s without a public voice host", voice_port
                )
            else:
                self.log.info(
                    "Configured voice chat with UDP port %s and public host %s",
                    voice_port,
                    self.voice_host,
                )

        # Start upstream server subprocess
        server_jar_file = self.root / "server.jar"
        self.active_jvm_flags = list(self.listing.jvm_flags)
        self.active_voice_host = self.voice_host
        self.server_proc = await asyncio.create_subprocess_exec(
            "java",
            *self.listing.jvm_flags,
            "-jar",
            server_jar_file,
            "nogui",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.root,
        )
        self.log.info("Starting minecraft server process with pid %s", self.server_proc.pid)

        # Wait until server is done initializing
        async with asyncio.TaskGroup() as tg:
            assert self.server_proc.stderr is not None  # We create it with a pipe
            log_stderr_task = tg.create_task(
                self.log_pipe(self.server_proc.stderr, self.STDERR_LOG_LEVEL, source="stderr")
            )
            wait_until_done_initializing_task = tg.create_task(self.wait_until_done_initializing())
            done, pending = await asyncio.wait(
                [wait_until_done_initializing_task, log_stderr_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if log_stderr_task in done:
                self.log.error("Server process closed stderr while starting")
            if wait_until_done_initializing_task in pending:
                self.log.error("Did not finish initializing server")
            else:
                self.log.info("Minecraft server ready to accept players")
            for task in pending:
                task.cancel()

        # Start process-bound units
        self.start_unit_nowait(self.sleep_timer)
        self.start_unit_nowait(self.status_checker)
        self.on_status_change()

    async def _stop(self, *args: Any) -> None:
        # Stop process-bound tasks, but retain allocated ports until Java exits.
        for unit in self._units:
            self.stop_unit_nowait(unit, force=True)
        if self._running_unit_tasks or not self._command_queue.empty():
            # Teardown has cleared BaseUnit.started; the public wrapper would
            # call start() and re-enter startup while Java is still running.
            await self._supervise_until(return_when=Supervisor.ALL_UNITS)

        # Startup may fail before a Java process has been created.
        if not hasattr(self, "server_proc"):
            await super()._stop(*args)
            return

        # We always create the process with pipes
        assert self.server_proc.stdin is not None
        assert self.server_proc.stdout is not None
        assert self.server_proc.stderr is not None

        log_stdout_task = asyncio.create_task(
            self.log_pipe(self.server_proc.stdout, self.STDOUT_LOG_LEVEL)
        )
        log_stderr_task = asyncio.create_task(
            self.log_pipe(self.server_proc.stderr, self.STDERR_LOG_LEVEL, source="stderr")
        )

        try:
            self.log.info("Closing minecraft server process")
            shutdown = self.server_proc.returncode is not None
            graceful_shutdown = False
            if shutdown:
                self.log.debug("Minecraft server process has already exited")

            if not shutdown:
                # Send stop command and wait before progressing to SIGINT.
                self.log.debug(
                    "Sending stop command to minecraft server process %s", self.server_proc.pid
                )
                self.server_proc.stdin.write(b"stop\n")
                await self.server_proc.stdin.drain()
                try:
                    await asyncio.wait_for(self.server_proc.wait(), self.stop_timeout)
                except TimeoutError:
                    self.log.warning(
                        "Minecraft server did not stop within %s seconds; sending SIGINT",
                        self.stop_timeout,
                    )
                else:
                    shutdown = True
                    graceful_shutdown = True
                    self.log.debug("Minecraft server process exited after stop command")

            if not shutdown:
                # Send SIGINT and wait before progressing to SIGTERM.
                self.log.debug(
                    "Sending SIGINT to minecraft server process %s", self.server_proc.pid
                )
                self.server_proc.send_signal(signal.SIGINT)
                try:
                    await asyncio.wait_for(self.server_proc.wait(), self.sigint_timeout)
                except TimeoutError:
                    self.log.warning(
                        "Minecraft server did not stop within %s seconds after SIGINT; "
                        "sending SIGTERM",
                        self.sigint_timeout,
                    )
                else:
                    shutdown = True
                    self.log.debug("Minecraft server process exited after SIGINT")

            if not shutdown:
                # Send SIGTERM and wait before progressing to SIGKILL.
                self.log.debug(
                    "Sending SIGTERM to minecraft server process %s", self.server_proc.pid
                )
                self.server_proc.send_signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(self.server_proc.wait(), self.sigterm_timeout)
                except TimeoutError:
                    self.log.warning(
                        "Minecraft server did not stop within %s seconds after SIGTERM; "
                        "sending SIGKILL",
                        self.sigterm_timeout,
                    )
                else:
                    shutdown = True
                    self.log.debug("Minecraft server process exited after SIGTERM")
        finally:
            with suppress(Exception):
                shutdown = self.server_proc.returncode is not None
                if not shutdown:
                    # Send SIGKILL
                    self.log.debug(
                        "Sending SIGKILL to minecraft server process %s", self.server_proc.pid
                    )
                    self.server_proc.send_signal(signal.SIGKILL)
                    self.log.warning("Sent SIGKILL to minecraft server process")
            # Never release a backend's identity while Java can still be alive.
            await self.server_proc.wait()

        # Log return code
        if self.server_proc.returncode == 0:
            self.log.info("Minecraft server exited successfully")
        else:
            self.log.warning(
                "Minecraft server exited with nonzero exit code: %s", self.server_proc.returncode
            )

        if graceful_shutdown and self.server_proc.returncode == 0:
            await self.backup_manager.check_now(offline=True)

        await asyncio.gather(log_stdout_task, log_stderr_task)
        await super()._stop(*args)

    async def read_stdout_until_done_initializing(self) -> None:
        assert self.server_proc.stdout is not None  # We always create the server process with pipes
        async for msg in self.console_lines(self.server_proc.stdout):
            self.record_console(msg, "stdout", self.STDOUT_LOG_LEVEL)
            if m := self.STARTING_SERVER_REGEX.match(msg):
                if m.group(1) == str(self.properties.server_port).encode("utf-8"):
                    self.log.debug("Read server starting msg")
                    break

        async for msg in self.console_lines(self.server_proc.stdout):
            self.record_console(msg, "stdout", self.STDOUT_LOG_LEVEL)
            if self.DONE_REGEX.match(msg):
                self.log.debug("Read done msg")
                break

    async def ping_server_until_done_initializing(self, ping_interval: float = 5) -> None:
        while True:
            self.log.debug("Sending ping...")
            assert (
                self.properties.server_port is not None
            )  # We always write a server port to server properties before starting
            async with AsyncPINGClient("0.0.0.0", self.properties.server_port) as client:
                with suppress(Exception):
                    await client.ping()
                    break
            await asyncio.sleep(ping_interval)
        self.log.debug("Received ping response")

    async def wait_until_done_initializing(
        self, stdout_timeout: float = 300, ping_timeout: float = 60, ping_interval: float = 5
    ) -> None:
        try:
            await asyncio.wait_for(self.read_stdout_until_done_initializing(), stdout_timeout)
        except TimeoutError:
            self.log.error("Did not receive server started log")
            raise

        try:
            await asyncio.wait_for(
                self.ping_server_until_done_initializing(ping_interval), ping_timeout
            )
        except TimeoutError:
            self.log.error("Could not ping server")
            raise
        self.log.debug("Server finished initializing")

    def record_console(
        self,
        data: bytes,
        source: Literal["stdout", "stderr"],
        level: int,
    ) -> None:
        """Publish Java output directly, then independently mirror it to container logging."""
        message = data.decode("utf-8", errors="replace").removesuffix("\n").removesuffix("\r")
        bounded = message[:8000] + " [truncated]" if len(message) > 8000 else message
        self.console.publish(
            LogEvent(
                timestamp=datetime.now(UTC),
                resource=f"backend/{self.name}",
                source=source,
                message=bounded,
            )
        )
        self.log.log(level, message)

    async def log_pipe(
        self,
        pipe: asyncio.StreamReader,
        level: int = logging.DEBUG,
        *,
        source: Literal["stdout", "stderr"] = "stdout",
    ) -> None:
        """Drain Java output once into independent console and container-log destinations."""
        async for msg in self.console_lines(pipe):
            self.record_console(msg, source, level)

    async def request_status_continuously(
        self, interval: float = 60, retry_interval: float = 10, max_retries: int = 3
    ) -> None:
        retry_count = 0
        while True:
            try:
                assert (
                    self.properties.server_port is not None
                )  # We always write a server port to server properties before starting
                async with AsyncPINGClient("0.0.0.0", self.properties.server_port) as client:
                    stats = await client.get_stats()
            except Exception:
                retry_count += 1
                if retry_count > max_retries:
                    self.log.error("Server process not responding to status requests")
                    raise
                else:
                    self.log.warning(
                        "Server process did not respond to status request, trying again"
                    )
                await asyncio.sleep(retry_interval)
            else:
                self.log.debug("Server process responded to status request")
                retry_count = 0
                self.update_stats(stats)
                await asyncio.sleep(interval)

    async def console_lines(self, pipe: asyncio.StreamReader) -> AsyncGenerator[bytes]:
        """Drain oversized console lines without failing StreamReader's line limit."""
        while True:
            try:
                line = await pipe.readuntil(b"\n")
            except asyncio.LimitOverrunError as error:
                line = await pipe.readexactly(min(error.consumed, 8192))
                line += b" [truncated chunk]\n"
            except asyncio.IncompleteReadError as error:
                line = error.partial
            if not line:
                return
            yield line

    @asynccontextmanager
    async def aping_client_factory(self) -> AsyncGenerator[AsyncPINGClient]:
        assert (
            self.properties.server_port is not None
        )  # We always write a server port to server properties before starting
        async with AsyncPINGClient("0.0.0.0", self.properties.server_port) as client:
            yield client

    @asynccontextmanager
    async def arcon_client_factory(self) -> AsyncGenerator[AsyncRCONClient]:
        assert (
            self.properties.rcon_port is not None
        )  # We always write an RCON port to server properties before starting
        assert (
            self.properties.rcon_password is not None
        )  # We always write an RCON password to server properties before starting
        async with AsyncRCONClient("0.0.0.0", self.properties.rcon_port) as client:
            await client.login(self.properties.rcon_password)
            yield client

    async def restart_for_backup(self, properties: RestartBackupProperties) -> None:
        """Announce a scheduled backup restart, stop, archive, then restart."""

        delay = properties.announce_at[0] if properties.announce_at else 0
        deadline = asyncio.get_running_loop().time() + delay
        for seconds in properties.announce_at:
            await asyncio.sleep(max(0, deadline - seconds - asyncio.get_running_loop().time()))
            try:
                async with self.arcon_client_factory() as client:
                    await asyncio.wait_for(
                        client.command(
                            "say "
                            + properties.announcement.format(
                                remaining=format_duration(seconds),
                                minutes=seconds // 60,
                                seconds=seconds,
                            )
                        ),
                        MCBackupManager.RCON_TIMEOUT,
                    )
            except Exception as err:
                self.log.warning("Could not announce backup restart: %s", err)
        await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
        self.log.info("Restarting server to create an offline backup")
        if not await self.mcproc_done_stopping():
            raise RuntimeError("Could not stop Minecraft server for offline backup")
        if self.server_proc.returncode is None:
            raise RuntimeError(
                "Minecraft server is still running after shutdown; refusing to restart"
            )
        self.start_mcproc()

    async def supervise(self) -> None:
        while True:
            # Wait until the config changes or a proxy or server task is canceled or errors out
            (done_events, done_units), (_, _) = await self.supervise_until(
                [self._online_player_change]
            )
            if self._online_player_change in done_events:
                if self.online_players == 0:
                    if self.is_stopped(self.sleep_timer):
                        # The timer expired and the status check found no players connected.
                        self.log.info(
                            "No players connected for %ss, stopping server",
                            self.listing.sleep_properties.timeout,
                        )
                        self.supervisor.stop_unit_nowait(self)
                    elif self.sleep_timer.timeout is None:
                        # Reset sleep timer if it is suspended
                        self.log.debug(
                            "Setting sleep timer for %ss", self.listing.sleep_properties.timeout
                        )
                        self.sleep_timer.timeout = self.listing.sleep_properties.timeout
                        self.sleep_timer.reset()
                else:
                    if self.is_stopped(self.sleep_timer):
                        # The timer expired and the status check found players online.
                        self.start_unit_nowait(self.sleep_timer)
                    if self.sleep_timer.timeout is not None:
                        self.log.debug("Suspending sleep timer")
                        self.sleep_timer.timeout = None
                self._online_player_change.clear()
            if self.sleep_timer in done_units:
                # Trigger a status check to determine the number of players online
                self.status_checker.check_nowait()
            if self.status_checker in done_units:
                err = done_units[self.status_checker]
                raise RuntimeError("Server stopped responding") from err

    async def run(self) -> None:
        self.log.debug("Starting server process monitor task for pid %s", self.server_proc.pid)
        async with asyncio.TaskGroup() as tg:
            supervise_task = tg.create_task(self.supervise())
            async with asyncio.TaskGroup() as proc_tg:
                # We always create the server process with pipes
                assert self.server_proc.stdout is not None
                assert self.server_proc.stderr is not None
                proc_tg.create_task(self.log_pipe(self.server_proc.stdout, self.STDOUT_LOG_LEVEL))
                proc_tg.create_task(
                    self.log_pipe(
                        self.server_proc.stderr,
                        self.STDERR_LOG_LEVEL,
                        source="stderr",
                    )
                )
            self.log.debug("Server process (pid %s) stopped communication", self.server_proc.pid)
            supervise_task.cancel()

    def mcproc_starting(self) -> bool:
        starting = self.supervisor.is_starting(self)
        # Self is always set as a unit on the supervisor on construction
        assert starting is not None
        return starting

    def mcproc_running(self) -> bool:
        running = self.supervisor.is_running(self)
        # Self is always set as a unit on the supervisor on construction
        assert running is not None
        return running

    def mcproc_stopping(self) -> bool:
        stopping = self.supervisor.is_stopping(self)
        # Self is always set as a unit on the supervisor on construction
        assert stopping is not None
        return stopping

    async def mcproc_done_starting(self) -> bool:
        if self.retiring or self.control_in_progress:
            return False
        await self.supervisor.done_stopping(self)
        if self.retiring or self.control_in_progress or not self.supervisor.start_unit_nowait(self):
            return False
        return await self.supervisor.done_starting(self)

    async def mcproc_done_stopping(self) -> bool:
        """Request shutdown and report cleanup success, not normal run cancellation."""
        self.supervisor.stop_unit_nowait(self)
        await self.supervisor.done_stopping(self)
        return self.supervisor.is_stopped(self) is True and self.supervisor.stop_error(self) is None

    def start_mcproc(self) -> None:
        if not self.retiring and not self.control_in_progress:
            self.supervisor.start_unit_nowait(self)

    def stop_mcproc(self) -> None:
        self.supervisor.stop_unit_nowait(self)

    def incr_online_players(self) -> None:
        self.online_players += 1

    def decr_online_players(self) -> None:
        self.online_players -= 1

    def __repr__(self) -> str:
        return f"MCBackend('{self.name}')"
