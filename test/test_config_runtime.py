import asyncio
import logging
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from backend.core.backend import MCBackend
from backend.core.backup_manager import MCBackupManager
from backend.core.configuration import ConfigurationCoordinator
from backend.core.orchestrator import MCOrchestrator
from backend.core.ports import PortProtocol
from backend.core.proxy import MCProxy
from backend.models import Config, ServerListing, Version
from backend.models.proxy_listing import ProxyListing
from backend.models.server_state import ServerState
from backend.supervisor import Supervisor


def prepare_server(root: Path, name: str) -> ServerListing:
    """Create a sleeping test backend with a known cached version."""
    directory = root / "servers" / name
    directory.mkdir(parents=True)
    ServerState(version=Version(name="test", protocol=1)).save(directory)
    return ServerListing(enabled=True, sleep_properties={"timeout": 300})


def config_for(**servers: ServerListing) -> Config:
    """Build desired configuration containing only the supplied backends."""
    return Config(proxy_listing={}, server_listing=servers)


async def wait_for(predicate: Callable[[], bool]) -> None:
    """Yield until a test predicate succeeds, with a bounded timeout."""
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


@asynccontextmanager
async def running_orchestrator(root: Path) -> AsyncIterator[MCOrchestrator]:
    """Run supervision and guarantee cleanup after the test."""
    async with MCOrchestrator(root) as orch:
        runner = asyncio.create_task(orch.run())
        try:
            yield orch
        finally:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)


def test_registration_does_not_wait_for_world_loading(tmp_path: Path) -> None:
    """Verify that registration does not wait for world loading."""

    async def scenario() -> None:
        """Exercise registration does not wait for world loading within one event loop."""
        listing = prepare_server(tmp_path, "test")
        listing.sleep_properties.timeout = None
        entered = asyncio.Event()
        release = asyncio.Event()

        async def start(backend: MCBackend) -> None:
            """Simulate a backend entering its startup lifecycle."""
            await Supervisor._start(backend)
            entered.set()
            await release.wait()

        async def run(backend: MCBackend) -> None:
            """Keep the fake backend running until it is stopped."""
            await asyncio.Event().wait()

        async def stop(backend: MCBackend, *args: object) -> None:
            """Simulate shutdown and release the fake backend resources."""
            await Supervisor._stop(backend, *args)

        with (
            patch.object(MCBackend, "_start", start),
            patch.object(MCBackend, "run", run),
            patch.object(MCBackend, "_stop", stop),
        ):
            async with running_orchestrator(tmp_path) as orch:
                orch.set_desired_config(config_for(test=listing), "first")
                await entered.wait()
                await wait_for(lambda: orch._observed.get("backend/test") == "first")
                assert orch.is_starting(orch.backends["test"])
                orch.set_desired_config(config_for(test=listing), "second")
                await wait_for(lambda: orch._observed.get("backend/test") == "second")
                release.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("latest_enabled", [True, False])
def test_reenable_during_shutdown_respects_latest_desired_state(
    tmp_path: Path, latest_enabled: bool
) -> None:
    """Verify that reenable during shutdown respects latest desired state."""

    async def scenario() -> None:
        """Exercise reenable during shutdown respects latest desired state within one event loop."""
        listing = prepare_server(tmp_path, "test")
        unrelated = prepare_server(tmp_path, "other")
        entered = asyncio.Event()
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def start(backend: MCBackend) -> None:
            """Simulate a backend entering its startup lifecycle."""
            await Supervisor._start(backend)
            backend.server_proc = SimpleNamespace(returncode=None)
            entered.set()

        async def run(backend: MCBackend) -> None:
            """Keep the fake backend running until it is stopped."""
            await asyncio.Event().wait()

        async def stop(backend: MCBackend, *args: object) -> None:
            """Simulate shutdown and release the fake backend resources."""
            stopping.set()
            await release.wait()
            backend.server_proc.returncode = 0
            await Supervisor._stop(backend, *args)

        with (
            patch.object(MCBackend, "_start", start),
            patch.object(MCBackend, "run", run),
            patch.object(MCBackend, "_stop", stop),
        ):
            async with running_orchestrator(tmp_path) as orch, AsyncExitStack() as contexts:
                coordinator = ConfigurationCoordinator(tmp_path / "config.json", orch)
                config_for(test=listing).dump(coordinator.path)
                await contexts.enter_async_context(coordinator)
                await wait_for(lambda: "test" in orch.backends)
                original = orch.backends["test"]
                original.start_mcproc()
                await entered.wait()
                await coordinator.submit(
                    config_for().model_dump_json().encode(), coordinator.revision
                )
                await stopping.wait()
                assert original.server_proc.returncode is None
                accepted = await coordinator.submit(
                    config_for(test=listing, other=unrelated).model_dump_json().encode(),
                    coordinator.revision,
                )
                assert accepted.state == "accepted"
                await wait_for(lambda: "other" in orch.backends)
                assert orch.backends["test"] is original
                assert original.retiring
                if not latest_enabled:
                    await coordinator.submit(
                        config_for(other=unrelated).model_dump_json().encode(), coordinator.revision
                    )
                release.set()
                await wait_for(lambda: orch.backends.get("test") is not original)
                if latest_enabled:
                    await wait_for(lambda: "test" in orch.backends)
                    assert orch.backends["test"] is not original
                else:
                    assert "test" not in orch.backends
                assert original.server_proc.returncode == 0
                assert (tmp_path / "servers" / "test").is_dir()

    asyncio.run(scenario())


def test_cleanup_failure_retains_identity_without_blocking_other_resources(tmp_path: Path) -> None:
    """Verify that cleanup failure retains identity without blocking other resources."""

    async def scenario() -> None:
        """Exercise cleanup failure retains identity without blocking other resources within one
        event loop.
        """
        listing = prepare_server(tmp_path, "test")
        other = prepare_server(tmp_path, "other")
        async with running_orchestrator(tmp_path) as orch:
            orch.set_desired_config(config_for(test=listing), "initial")
            await wait_for(lambda: "test" in orch.backends)
            original = orch.backends["test"]
            stop = orch._wait_stopped
            attempts = 0

            async def fail_cleanup(unit: object) -> None:
                """Fail cleanup for one backend while allowing other stops."""
                nonlocal attempts
                if unit is original:
                    attempts += 1
                    raise RuntimeError("cleanup failed")
                await stop(unit)

            with patch.object(orch, "_wait_stopped", fail_cleanup):
                orch.set_desired_config(config_for(), "remove")
                await wait_for(lambda: "backend/test" in orch._failures)
                orch.set_desired_config(config_for(test=listing, other=other), "reenable")
                await wait_for(lambda: "other" in orch.backends and attempts == 2)
                await wait_for(lambda: not orch._operations)
                for _ in range(5):
                    orch._changed.set()
                    await asyncio.sleep(0)
                assert attempts == 2
                assert orch.backends["test"] is original
                assert original.retiring
                assert not await original.mcproc_done_starting()

    asyncio.run(scenario())


@pytest.mark.parametrize("remove", [False, True])
def test_pending_update_is_not_duplicated_and_latest_revision_wins(
    tmp_path: Path, remove: bool
) -> None:
    """Never install a superseded always-on declaration after waiting for a backup."""

    async def scenario() -> None:
        """Supersede or remove a backend while its configuration waits on restart ownership."""
        listing = prepare_server(tmp_path, "test")
        async with running_orchestrator(tmp_path) as orch:
            orch.set_desired_config(config_for(test=listing), "initial")
            await wait_for(lambda: orch._observed.get("backend/test") == "initial")
            backend = orch.backends["test"]
            with patch.object(backend, "start_mcproc") as start:
                first = listing.model_copy(update={"jvm_flags": ["-Xmx3G"]}, deep=True)
                first.sleep_properties.timeout = None
                latest = listing.model_copy(update={"jvm_flags": ["-Xmx4G"]}, deep=True)
                async with backend.backup_manager._policy_lock:
                    orch.set_desired_config(config_for(test=first), "first")
                    await wait_for(lambda: "backend/test" in orch._operations)
                    await asyncio.sleep(0)
                    operation = orch._operations["backend/test"]
                    desired = config_for() if remove else config_for(test=latest)
                    orch.set_desired_config(desired, "latest")
                    for _ in range(5):
                        orch._changed.set()
                        await asyncio.sleep(0)
                    assert orch._operations["backend/test"] is operation
                    assert not operation.task.done()
                    assert backend.listing.jvm_flags == ["-Xmx2G"]
                    status = orch.configuration_status().backends["test"]
                    assert status.desired_revision == "latest"
                    assert status.operation_revision == "first"
                    assert status.observed_revision == "initial"
                if remove:
                    await wait_for(lambda: "test" not in orch.backends)
                    assert backend.listing.jvm_flags == ["-Xmx2G"]
                    start.assert_not_called()
                    return
                await wait_for(lambda: orch._observed.get("backend/test") == "latest")
                assert backend.listing.jvm_flags == ["-Xmx4G"]
                start.assert_not_called()
                assert orch.is_stopped(backend)
                snapshot = orch.configuration_status().backends["test"]
                assert snapshot.configuration is not None
                assert snapshot.version is not None
                snapshot.configuration.jvm_flags.append("-Xms1G")
                snapshot.version.name = "changed snapshot"
                assert backend.listing.jvm_flags == ["-Xmx4G"]
                assert backend.version.name == "test"

    asyncio.run(scenario())


def test_proxy_bind_failure_is_independent_and_retries_only_that_resource(tmp_path: Path) -> None:
    """Verify that proxy bind failure is independent and retries only that resource."""

    async def scenario() -> None:
        """Exercise proxy bind failure is independent and retries only that resource within one
        event loop.
        """
        listing = prepare_server(tmp_path, "other")
        async with running_orchestrator(tmp_path) as orch, AsyncExitStack() as contexts:
            orch.RETRY_INITIAL = 0.2
            coordinator = ConfigurationCoordinator(tmp_path / "config.json", orch)
            with socket.socket() as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen()
                config = Config(
                    proxy_listing={
                        "p": ProxyListing(
                            port=occupied.getsockname()[1], enabled=True, subdomains={}
                        )
                    },
                    server_listing={"other": listing},
                )
                config.dump(coordinator.path)
                await contexts.enter_async_context(coordinator)
                assert coordinator.acceptance.state == "accepted"
                await wait_for(lambda: "proxy/p" in orch._failures)
                assert orch._failures["proxy/p"].reason == "AddressInUse"
                await wait_for(lambda: "other" in orch.backends)
                backend = orch.backends["other"]
                # No unrelated event can bypass this resource's backoff.
                for _ in range(5):
                    orch._changed.set()
                    await asyncio.sleep(0)
                assert orch._failures["proxy/p"].attempts == 1
            await wait_for(lambda: orch.is_running(orch.proxies["p"]) is True)
            await wait_for(lambda: "proxy/p" not in orch._operations)
            assert "proxy/p" not in orch._failures
            assert orch.backends["other"] is backend

    asyncio.run(scenario())


def test_proxy_retirement_blocks_address_reuse_not_unrelated_work(tmp_path: Path) -> None:
    """Verify that proxy retirement blocks address reuse not unrelated work."""

    async def scenario() -> None:
        """Exercise proxy retirement blocks address reuse not unrelated work within one event
        loop.
        """
        other = prepare_server(tmp_path, "other")
        async with running_orchestrator(tmp_path) as orch:
            target = ProxyListing.model_construct(port=0, enabled=True, subdomains={})
            orch.set_desired_config(
                Config(proxy_listing={"old": target}, server_listing={}), "initial"
            )
            await wait_for(lambda: "old" in orch.proxies and orch.is_running(orch.proxies["old"]))
            original = orch.proxies["old"]
            target.port = original.proxy_server.sockets[0].getsockname()[1]
            original.listing.port = target.port
            release = asyncio.Event()
            entered = asyncio.Event()
            stop = orch._wait_stopped

            async def delayed(unit: object) -> None:
                """Hold one resource operation until the test releases it."""
                if unit is original:
                    entered.set()
                    await release.wait()
                await stop(unit)

            with patch.object(orch, "_wait_stopped", delayed):
                orch.set_desired_config(
                    Config(proxy_listing={"new": target}, server_listing={"other": other}), "new"
                )
                await entered.wait()
                await wait_for(lambda: "other" in orch.backends)
                assert "new" not in orch.proxies
                assert "proxy/new" in orch._blocked
                release.set()
                await wait_for(
                    lambda: "new" in orch.proxies and orch.is_running(orch.proxies["new"])
                )
                assert "old" not in orch.proxies

    asyncio.run(scenario())


def test_listener_replacement_preserves_old_on_failure() -> None:
    """Verify that listener replacement preserves old on failure."""

    async def scenario() -> None:
        """Exercise listener replacement preserves old on failure within one event loop."""
        listing = ProxyListing.model_construct(port=0, enabled=True, subdomains={})
        async with MCProxy("test", {}, listing) as proxy:
            port = proxy.proxy_server.sockets[0].getsockname()[1]
            proxy.listing.port = port
            with socket.socket() as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen()
                replacement = proxy.listing.model_copy(deep=True)
                replacement.port = occupied.getsockname()[1]
                old_server = proxy.proxy_server
                with pytest.raises(OSError):
                    await proxy.configure(replacement)
                assert proxy.proxy_server is old_server
                assert old_server.is_serving()
                assert proxy.port == port
            replacement.port = 0
            await proxy.configure(replacement)
            assert not old_server.is_serving()
            assert proxy.proxy_server.is_serving()

    asyncio.run(scenario())


def test_directory_alias_waits_for_previous_owner(tmp_path: Path) -> None:
    """Verify that directory alias waits for previous owner."""

    async def scenario() -> None:
        """Exercise directory alias waits for previous owner within one event loop."""
        listing = prepare_server(tmp_path, "original")
        (tmp_path / "servers" / "alias").symlink_to(tmp_path / "servers" / "original")
        async with running_orchestrator(tmp_path) as orch:
            orch.set_desired_config(config_for(original=listing, alias=listing), "both")
            await wait_for(lambda: "original" in orch.backends)
            assert "alias" not in orch.backends
            assert "backend/alias" in orch._blocked
            original = orch.backends["original"]
            release = asyncio.Event()
            entered = asyncio.Event()
            stop = orch._wait_stopped

            async def delayed(unit: object) -> None:
                """Hold one resource operation until the test releases it."""
                if unit is original:
                    entered.set()
                    await release.wait()
                await stop(unit)

            with patch.object(orch, "_wait_stopped", delayed):
                orch.set_desired_config(config_for(alias=listing), "alias_only")
                await entered.wait()
                assert "alias" not in orch.backends
                release.set()
                await wait_for(lambda: "alias" in orch.backends)
                assert "original" not in orch.backends

    asyncio.run(scenario())


def test_reverting_failed_listener_update_clears_stale_failure(tmp_path: Path) -> None:
    """Verify that reverting failed listener update clears stale failure."""

    async def scenario() -> None:
        """Exercise reverting failed listener update clears stale failure within one event loop."""
        async with running_orchestrator(tmp_path) as orch:
            listing = ProxyListing.model_construct(port=0, enabled=True, subdomains={})
            orch.set_desired_config(
                Config(proxy_listing={"p": listing}, server_listing={}), "initial"
            )
            await wait_for(lambda: "p" in orch.proxies and orch.is_running(orch.proxies["p"]))
            proxy = orch.proxies["p"]
            proxy.listing.port = proxy.proxy_server.sockets[0].getsockname()[1]
            original = proxy.listing.model_copy(deep=True)
            with socket.socket() as occupied:
                occupied.bind(("127.0.0.1", 0))
                occupied.listen()
                changed = original.model_copy(update={"port": occupied.getsockname()[1]})
                with patch.object(proxy, "configure", wraps=proxy.configure) as configure:
                    orch.set_desired_config(
                        Config(proxy_listing={"p": changed}, server_listing={}), "changed"
                    )
                    await wait_for(lambda: "proxy/p" in orch._failures)
                    assert proxy.listing == original
                    orch.set_desired_config(
                        Config(proxy_listing={"p": original}, server_listing={}), "reverted"
                    )
                    await wait_for(lambda: orch._observed.get("proxy/p") == "reverted")
                    assert "proxy/p" not in orch._failures
                    assert configure.await_count == 1
                    assert proxy.proxy_server.is_serving()

    asyncio.run(scenario())


def test_backup_manager_setup_failure_does_not_spin(tmp_path: Path) -> None:
    """Verify that backup manager setup failure does not spin."""

    async def scenario() -> None:
        """Exercise backup manager setup failure does not spin within one event loop."""
        listing = prepare_server(tmp_path, "test")
        async with running_orchestrator(tmp_path) as orch, AsyncExitStack() as contexts:
            coordinator = ConfigurationCoordinator(tmp_path / "config.json", orch)
            config_for(test=listing).dump(coordinator.path)
            with patch.object(
                MCBackupManager, "_start", side_effect=PermissionError("denied")
            ) as start:
                await contexts.enter_async_context(coordinator)
                revision = coordinator.revision
                await wait_for(lambda: "backend/test" in orch._failures)
                original = orch.backends["test"]
                for _ in range(5):
                    orch._changed.set()
                    await asyncio.sleep(0)
                assert start.await_count == 1
                assert orch._failures["backend/test"].reason == "PermissionError"
            accepted = await coordinator.reload()
            assert accepted.revision == revision
            await wait_for(lambda: orch._observed.get("backend/test") == revision)
            assert orch.backends["test"] is original
            assert orch.is_running(original.backup_manager)

    asyncio.run(scenario())


def test_udp_replacement_failure_preserves_working_tcp() -> None:
    """Verify that udp replacement failure preserves working tcp."""

    async def scenario() -> None:
        """Exercise udp replacement failure preserves working tcp within one event loop."""
        listing = ProxyListing.model_construct(port=0, enabled=True, subdomains={})
        async with MCProxy("test", {}, listing) as proxy:
            proxy.listing.port = proxy.proxy_server.sockets[0].getsockname()[1]
            original = proxy.proxy_server
            with socket.socket(type=socket.SOCK_DGRAM) as occupied:
                occupied.bind(("127.0.0.1", 0))
                target = proxy.listing.model_copy(update={"voice_port": occupied.getsockname()[1]})
                with pytest.raises(OSError):
                    await proxy.configure(target)
            assert proxy.proxy_server is original
            assert original.is_serving()
            assert proxy.voice_port is None

    asyncio.run(scenario())


def test_port_allocation_preserves_debug_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Log both acquisition and release even when a port borrower raises an error."""
    orch = MCOrchestrator(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="backend.core.orchestrator"):
        with pytest.raises(RuntimeError, match="borrower failed"):
            with orch.acquire_port(PortProtocol.TCP) as port:
                raise RuntimeError("borrower failed")
    assert f"Acquiring {PortProtocol.TCP} port {port}" in caplog.messages
    assert f"Releasing {PortProtocol.TCP} port {port}" in caplog.messages
    assert port not in orch.acquired_server_ports[PortProtocol.TCP]
