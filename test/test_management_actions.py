"""One-shot actions share reconciliation ownership and never create maintenance overrides."""

import asyncio
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from backend.core.backend import MCBackend
from backend.core.orchestrator import ManagementConflict
from backend.models import Config
from backend.models.management import BackendCommand, ProxyRestart
from backend.models.proxy_listing import ProxyListing
from backend.supervisor import Supervisor
from test_config_runtime import prepare_server, running_orchestrator, wait_for


@asynccontextmanager
async def fake_backend():
    """Replace only Java-dependent lifecycle hooks, keeping real command supervision."""

    async def start(backend: MCBackend) -> None:
        """Initialize a fake Java process and its nested supervisor."""
        await Supervisor._start(backend)
        backend.server_proc = SimpleNamespace(returncode=None)

    async def run(backend: MCBackend) -> None:
        """Remain alive until supervision requests shutdown."""
        await asyncio.Event().wait()

    async def stop(backend: MCBackend, *args: object) -> None:
        """Confirm process exit before releasing resources."""
        backend.server_proc.returncode = 0
        await Supervisor._stop(backend, *args)

    with (
        patch.object(MCBackend, "_start", start),
        patch.object(MCBackend, "run", run),
        patch.object(MCBackend, "_stop", stop),
    ):
        yield


def test_backend_actions_progress_results_conflicts_and_wakeup(tmp_path: Path) -> None:
    """Start/restart/stop with resource-local tracking, then allow an ordinary wakeup."""

    async def scenario() -> None:
        """Exercise commands alongside real orchestration rather than request-owned tasks."""
        listing = prepare_server(tmp_path, "test")
        async with fake_backend(), running_orchestrator(tmp_path) as orch:
            config = Config(proxy_listing={}, server_listing={"test": listing})
            orch.set_desired_config(config, "first")
            await wait_for(lambda: "test" in orch.backends and not orch._operations)
            operation = orch.request_action(BackendCommand("test", "start"))
            assert orch.request_action(BackendCommand("test", "start")).id == operation.id
            with pytest.raises(ManagementConflict):
                orch.request_action(BackendCommand("test", "stop"))
            assert operation.state == "pending"
            await wait_for(lambda: not orch._operations)
            assert orch.recent_actions[-1].state == "succeeded"
            assert orch.is_running(orch.backends["test"])
            orch.request_action(BackendCommand("test", "restart"))
            await wait_for(lambda: not orch._operations)
            assert orch.recent_actions[-1].state == "succeeded"
            orch.request_action(BackendCommand("test", "stop"))
            await wait_for(lambda: not orch._operations)
            backend = orch.backends["test"]
            assert orch.is_stopped(backend)
            assert not backend.control_in_progress
            assert config.server_listing["test"].enabled
            backend.start_mcproc()
            await wait_for(lambda: orch.is_running(backend) is True)
            snapshot = orch.configuration_status()
            assert snapshot.event_watermark == orch.events.watermark
            assert len(snapshot.recent_operations) == 3
            assert not snapshot.active_operations
            assert any(event.event == "operation" for event, _ in orch.events.history)

    asyncio.run(scenario())


def test_backup_ownership_rejects_manual_commands(tmp_path: Path) -> None:
    """An existing backup/restart must not race a manually accepted operation."""

    async def scenario() -> None:
        """Hold backup policy ownership while a manual action is proposed."""
        listing = prepare_server(tmp_path, "test")
        async with running_orchestrator(tmp_path) as orch:
            orch.set_desired_config(Config(proxy_listing={}, server_listing={"test": listing}), "r")
            await wait_for(lambda: "test" in orch.backends and not orch._operations)
            async with orch.backends["test"].backup_manager.lifecycle_action():
                with pytest.raises(ManagementConflict, match="Backup"):
                    orch.request_action(BackendCommand("test", "restart"))

    asyncio.run(scenario())


def test_noop_and_failed_actions_remain_visible_without_revision_changes(tmp_path: Path) -> None:
    """Retain bounded terminal results even when an action has no state change or fails."""

    async def scenario() -> None:
        """Start an already stopped backend, then simulate failed Java startup."""
        listing = prepare_server(tmp_path, "test")
        async with running_orchestrator(tmp_path) as orch:
            orch.set_desired_config(Config(proxy_listing={}, server_listing={"test": listing}), "r")
            await wait_for(lambda: "test" in orch.backends and not orch._operations)
            orch.request_action(BackendCommand("test", "stop"))
            await wait_for(lambda: not orch._operations)
            assert orch.recent_actions[-1].state == "succeeded"

            async def failed_start(backend: MCBackend) -> None:
                """Fail before Java exists, as a missing executable or directory might."""
                raise OSError("sensitive local path")

            with patch.object(MCBackend, "_start", failed_start):
                orch.request_action(BackendCommand("test", "start"))
                await wait_for(lambda: not orch._operations)
            assert orch.recent_actions[-1].state == "failed"
            assert "sensitive" not in orch.recent_actions[-1].model_dump_json()
            assert orch.revision == "r"
            assert not orch.backends["test"].control_in_progress

    asyncio.run(scenario())


def test_disable_during_restart_never_starts_replacement(tmp_path: Path) -> None:
    """Configuration retirement supersedes the start phase of an accepted restart."""

    async def scenario() -> None:
        """Disable while shutdown is blocked and observe ownership-safe retirement."""
        listing = prepare_server(tmp_path, "test")
        entered, release = asyncio.Event(), asyncio.Event()
        async with fake_backend(), running_orchestrator(tmp_path) as orch:
            config = Config(proxy_listing={}, server_listing={"test": listing})
            orch.set_desired_config(config, "first")
            await wait_for(lambda: "test" in orch.backends and not orch._operations)
            orch.request_action(BackendCommand("test", "start"))
            await wait_for(lambda: not orch._operations)
            original = MCBackend._stop

            async def delayed_stop(backend: MCBackend, *args: object) -> None:
                """Hold process ownership until the simulated Java exit completes."""
                entered.set()
                await release.wait()
                await original(backend, *args)

            with patch.object(MCBackend, "_stop", delayed_stop):
                orch.request_action(BackendCommand("test", "restart"))
                await entered.wait()
                config.server_listing["test"].enabled = False
                orch.set_desired_config(config, "second")
                release.set()
                await wait_for(lambda: orch.recent_actions[-1].action == "restart")
                assert orch.recent_actions[-1].state == "failed"
                # A reload explicitly retries retirement after the interrupted action.
                orch.set_desired_config(config, "second")
                await wait_for(lambda: "test" not in orch.backends)

    asyncio.run(scenario())


def test_proxy_restart_uses_latest_listener_without_stopping_backend(tmp_path: Path) -> None:
    """Restart a live listener and report its terminal result through status/events."""

    async def scenario() -> None:
        """Use an actual local TCP listener under the normal resource supervisor."""
        async with running_orchestrator(tmp_path) as orch:
            with socket.socket() as reservation:
                reservation.bind(("127.0.0.1", 0))
                port = reservation.getsockname()[1]
            orch.set_desired_config(
                Config(
                    proxy_listing={"p": ProxyListing(port=port, enabled=True, subdomains={})},
                    server_listing={},
                ),
                "r",
            )
            await wait_for(lambda: "p" in orch.proxies and not orch._operations)
            proxy = orch.proxies["p"]
            old = proxy.proxy_server
            orch.request_action(ProxyRestart("p"))
            await wait_for(lambda: not orch._operations)
            assert orch.recent_actions[-1].state == "succeeded"
            assert orch.is_running(proxy)
            assert proxy.proxy_server is not old
            assert not old.is_serving()

    asyncio.run(scenario())
