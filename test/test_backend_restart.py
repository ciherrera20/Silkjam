"""Exercise backup restarts with a real subprocess instead of a Minecraft server."""

import asyncio
import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from backend.core.backend import MCBackend
from backend.models import RestartBackupProperties, ServerListing
from backend.supervisor import Supervisor


def test_backup_restart_stops_process_before_offline_backup(tmp_path: Path) -> None:
    """Drain child tasks without re-entering startup or archiving an active process."""

    async def scenario() -> None:
        """Run the real backend teardown and restart callback under supervision."""
        starts = 0
        backups = 0
        processes: list[asyncio.subprocess.Process] = []

        async with Supervisor() as supervisor:
            backend = MCBackend(
                "test",
                tmp_path,
                lambda _: nullcontext(40000),
                ServerListing(enabled=True),
                supervisor,
            )

            async def start() -> None:
                """Replace Java startup with a process that exits on a stop command."""
                nonlocal starts
                starts += 1
                assert all(process.returncode is not None for process in processes)
                await Supervisor._start(backend)
                backend.server_proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    "import sys; sys.stdin.readline()",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                processes.append(backend.server_proc)
                # A pending child command exercises the teardown drain path.
                backend.start_unit_nowait(backend.sleep_timer)

            async def run() -> None:
                """Wait for cancellation as the real backend monitor does."""
                await asyncio.Event().wait()

            async def check_now(*, offline: bool | None = None) -> None:
                """Verify shutdown backup runs only after the process exits."""
                nonlocal backups
                assert offline is True
                assert backend.server_proc.returncode == 0
                backups += 1

            with (
                patch.object(backend, "_start", start),
                patch.object(backend, "run", run),
                patch.object(backend.backup_manager, "check_now", check_now),
            ):
                supervisor.add_unit(backend, restart=False)
                runner = asyncio.create_task(supervisor.run())
                try:
                    async with asyncio.timeout(5):
                        await supervisor.done_starting(backend)
                        await backend.restart_for_backup(RestartBackupProperties(announce_at=[]))
                        await supervisor.done_starting(backend)
                    assert starts == 2
                    assert backups == 1
                    assert processes[0].returncode == 0
                    assert processes[1].returncode is None
                finally:
                    backend.stop_mcproc()
                    await supervisor.done_stopping(backend)
                    runner.cancel()
                    await asyncio.gather(runner, return_exceptions=True)

    asyncio.run(scenario())
