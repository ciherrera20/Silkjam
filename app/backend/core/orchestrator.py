import asyncio
import errno
import logging
import os
import time
from collections.abc import Coroutine, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from backend.core.backend import BackendConfiguration, MCBackend
from backend.core.backup_manager import MCBackupManager
from backend.core.configuration import ConfigurationRuntime
from backend.core.ports import PortProtocol
from backend.core.proxy import MCProxy
from backend.models import UNKNOWN_VERSION, Config, ServerListing
from backend.models.configuration_views import (
    BackendResourceStatus,
    ConfigChange,
    ProxyResourceStatus,
    ResourceState,
    ResourceStatus,
    RuntimeStatus,
)
from backend.models.proxy_listing import ProxyListing
from backend.supervisor import Supervisor

logger = logging.getLogger(__name__)
SERVER_PORTS = os.environ.get("SERVER_PORTS", "40000:45000")
DOMAIN = os.environ["DOMAIN"]

type Listener = tuple[PortProtocol, int]
type OperationKind = Literal["configure", "retire"]


class AcquirePortError(RuntimeError):
    pass


@dataclass
class ResourceOperation:
    """Track an in-flight task and the identities it reserves until completion."""

    task: asyncio.Task[None]
    revision: str
    kind: OperationKind
    root: Path | None = None
    listeners: frozenset[Listener] = frozenset()


@dataclass
class ResourceFailure:
    """Retain a resource failure and its optional retry deadline for reconciliation."""

    revision: str
    reason: str
    attempts: int
    retry_at: float | None


class MCOrchestrator(Supervisor, ConfigurationRuntime):
    """Reconcile resource instances toward the latest accepted desired snapshot.

    Enter as an async context and run run() alongside the API. Publish snapshots
    with set_desired_config(); inspect configuration_status() for resource health.
    """

    RETRY_INITIAL = 5.0
    RETRY_MAX = 300.0

    def __init__(self, root: str | Path):
        super().__init__()
        self.root = Path(root)

        # Proxy and server listings
        self.config = Config(proxy_listing={}, server_listing={})
        self.revision = ""
        # Notify reconciliation whenever the desired configuration changes.
        self._changed = asyncio.Event()
        self._retry_requested = False
        self._closing = False
        # Retiring objects stay here until cleanup has actually finished.
        self.proxies: dict[str, MCProxy] = {}  # Proxy name -> MCProxy object
        self.backends: dict[str, MCBackend] = {}  # Server name -> MCBackend object
        self.backup_managers: dict[str, MCBackupManager] = {}
        self._operations: dict[str, ResourceOperation] = {}
        self._failures: dict[str, ResourceFailure] = {}
        self._blocked: dict[str, str] = {}
        self._observed: dict[str, str] = {}
        self._retry_tasks: dict[str, asyncio.Task[None]] = {}

        # Create server port range and keep track of allocated ports by protocol.
        self.server_port_range = tuple(int(p) for p in SERVER_PORTS.split(":"))
        self.acquired_server_ports: dict[PortProtocol, set[int]] = {
            PortProtocol.TCP: set(),
            PortProtocol.UDP: set(),
        }

    def set_desired_config(self, config: Config, revision: str) -> None:
        """Publish intent only; lifecycle work belongs to the supervision loop."""
        self.config = config.model_copy(deep=True)
        self.revision = revision
        logger.debug("Config change requested")
        for name, listing in self.config.proxy_listing.items():
            if not listing.enabled:
                logger.info("Skipping disabled proxy listing entry %s", name)
        for name, server_listing in self.config.server_listing.items():
            if not server_listing.enabled:
                logger.info("Skipping disabled server listing entry %s", name)
        # An explicit reload can retry failed resources without changing content.
        self._retry_requested = True
        self._changed.set()

    @staticmethod
    def _listeners(listing: ProxyListing) -> frozenset[Listener]:
        """Return the TCP and optional UDP addresses owned by a proxy declaration."""
        ports = {(PortProtocol.TCP, listing.port)}
        if listing.voice_port is not None:
            ports.add((PortProtocol.UDP, listing.voice_port))
        return frozenset(ports)

    def _reserved_proxy_ports(self, protocol: PortProtocol) -> set[int]:
        """Return configured, active, and pending proxy ports for a transport protocol."""
        listeners = {
            listener
            for listing in self.config.proxy_listing.values()
            if listing.enabled
            for listener in self._listeners(listing)
        }
        for proxy in self.proxies.values():
            listeners.update(self._listeners(proxy.listing))
        for operation in self._operations.values():
            listeners.update(operation.listeners)
        return {port for transport, port in listeners if transport is protocol}

    @contextmanager
    def acquire_port(self, protocol: PortProtocol) -> Generator[int]:
        # Find available port
        lo, hi = self.server_port_range
        unavailable = self.acquired_server_ports[protocol] | self._reserved_proxy_ports(protocol)
        port = next((p for p in range(lo, hi + 1) if p not in unavailable), None)
        if port is None:
            raise AcquirePortError(f"Could not acquire {protocol} port in range {lo}:{hi}")

        # Allocate it
        logger.debug("Acquiring %s port %s", protocol, port)
        self.acquired_server_ports[protocol].add(port)

        # Yield port and deallocate after its done being used
        try:
            yield port
        finally:
            logger.debug("Releasing %s port %s", protocol, port)
            self.acquired_server_ports[protocol].discard(port)
            self._changed.set()

    @staticmethod
    def _voice_host(config: Config, name: str) -> str | None:
        """Derive a public voice endpoint when exactly one proxy routes this backend."""
        ports = {
            listing.voice_port
            for listing in config.proxy_listing.values()
            if listing.enabled
            and listing.voice_port is not None
            and name in listing.subdomains.values()
        }
        return f"{DOMAIN}:{ports.pop()}" if len(ports) == 1 else None

    def get_voice_host(self, name: str) -> str | None:
        """Return the sole public voice endpoint that routes to a backend."""
        ports = {
            listing.voice_port
            for listing in self.config.proxy_listing.values()
            if listing.enabled
            and listing.voice_port is not None
            and name in listing.subdomains.values()
        }
        if len(ports) > 1:
            logger.warning(
                "Backend %s is routed through multiple voice endpoints; not setting voice_host",
                name,
            )
        return self._voice_host(self.config, name)

    def plan_config(self, config: Config) -> list[ConfigChange]:
        """Describe candidate changes without scheduling resource operations."""
        changes: list[ConfigChange] = []
        for name, backend in self.backends.items():
            listing = config.server_listing.get(name)
            if listing is None or not listing.enabled:
                changes.append(
                    ConfigChange(
                        resource=f"backend/{name}",
                        action="remove" if listing is None else "disable",
                        details=f"Gracefully stop; {backend.online_players} players; "
                        "finish backup/cleanup",
                    )
                )
            elif backend.retiring:
                changes.append(
                    ConfigChange(
                        resource=f"backend/{name}",
                        action="enable",
                        details="Wait for previous instance retirement before registering",
                    )
                )
            elif listing != backend.listing or backend.voice_host != self._voice_host(config, name):
                changes.append(
                    ConfigChange(
                        resource=f"backend/{name}",
                        action="update",
                        details="Update policies; JVM flags and voice host apply on next start",
                    )
                )
        for name, listing in config.server_listing.items():
            if listing.enabled and name not in self.backends:
                changes.append(
                    ConfigChange(
                        resource=f"backend/{name}",
                        action="enable",
                        details="Register backend when its directory is free; do not wait for Java",
                    )
                )
        for name, proxy in self.proxies.items():
            target = config.proxy_listing.get(name)
            if target is None or not target.enabled:
                changes.append(
                    ConfigChange(
                        resource=f"proxy/{name}",
                        action="remove",
                        details="Close listeners/sessions; retain identity until cleanup finishes",
                    )
                )
            elif target != proxy.listing or proxy.retiring:
                changes.append(
                    ConfigChange(
                        resource=f"proxy/{name}",
                        action="update",
                        details="Reconcile listeners; preserve working listeners if possible",
                    )
                )
        for name, target in config.proxy_listing.items():
            if target.enabled and name not in self.proxies:
                changes.append(
                    ConfigChange(
                        resource=f"proxy/{name}",
                        action="enable",
                        details="Declare TCP/UDP listeners; report binding success separately",
                    )
                )
        return changes

    def _launch(
        self,
        key: str,
        kind: OperationKind,
        work: Coroutine[Any, Any, None],
        *,
        root: Path | None = None,
        listeners: frozenset[Listener] = frozenset(),
    ) -> None:
        """Track one lifecycle operation and wake reconciliation on completion."""
        timer = self._retry_tasks.pop(key, None)
        if timer is not None:
            timer.cancel()
        task = asyncio.create_task(work)
        self._operations[key] = ResourceOperation(task, self.revision, kind, root, listeners)
        task.add_done_callback(lambda _: self._changed.set())

    async def _retry_after(self, delay: float) -> None:
        """Wake the controller when a resource-specific retry becomes due."""
        await asyncio.sleep(delay)
        self._changed.set()

    def _collect_operations(self) -> None:
        """Collect outcomes and schedule backoff for transient setup failures."""
        for key, operation in tuple(self._operations.items()):
            if not operation.task.done():
                continue
            del self._operations[key]
            try:
                operation.task.result()
            except Exception as err:
                logger.exception(
                    "Resource %s %s failed (revision %s)", key, operation.kind, operation.revision
                )
                previous = self._failures.get(key)
                attempts = (
                    previous.attempts + 1
                    if previous and previous.revision == operation.revision
                    else 1
                )
                # Retry only transient setup errors, never replay unrelated work or
                # assume that failed retirement released its ownership.
                retry = (
                    operation.kind == "configure"
                    and isinstance(err, OSError)
                    and err.errno
                    in {
                        errno.EADDRINUSE,
                        errno.EADDRNOTAVAIL,
                        errno.EAGAIN,
                    }
                )
                delay = min(self.RETRY_INITIAL * 2 ** min(attempts - 1, 8), self.RETRY_MAX)
                reason = (
                    "AddressInUse"
                    if isinstance(err, OSError) and err.errno == errno.EADDRINUSE
                    else type(err).__name__
                )
                self._failures[key] = ResourceFailure(
                    operation.revision,
                    reason,
                    attempts,
                    time.monotonic() + delay if retry else None,
                )
                if retry:
                    self._retry_tasks[key] = asyncio.create_task(self._retry_after(delay))
            else:
                self._failures.pop(key, None)
                if operation.kind == "retire":
                    self._observed.pop(key, None)
                else:
                    self._observed[key] = operation.revision

    def _can_launch(self, key: str) -> bool:
        """Check for conflicting operations or failures that block another attempt."""
        if key in self._operations:
            return False
        failure = self._failures.get(key)
        return (
            failure is None
            or failure.revision != self.revision
            or (failure.retry_at is not None and time.monotonic() >= failure.retry_at)
        )

    def _backend_blocker(self, name: str, root: Path) -> str | None:
        """Identify existing or pending owners of a backend server directory."""
        for other_name, backend in self.backends.items():
            if other_name != name and backend.root.resolve() == root:
                return f"Server directory is still owned by backend/{other_name}"
        for key, operation in self._operations.items():
            if key != f"backend/{name}" and operation.root == root:
                return f"Server directory is reserved by {key}"
        return None

    def _proxy_blocker(self, name: str, listing: ProxyListing) -> str | None:
        """Identify allocations or proxy operations occupying desired listeners."""
        desired = self._listeners(listing)
        for transport, port in desired:
            if port in self.acquired_server_ports[transport]:
                return f"{transport} port {port} is allocated to a backend"
        for other_name, proxy in self.proxies.items():
            if other_name != name and desired & self._listeners(proxy.listing):
                return f"Listener address is still owned by proxy/{other_name}"
        for key, operation in self._operations.items():
            if key != f"proxy/{name}" and desired & operation.listeners:
                return f"Listener address is reserved by {key}"
        return None

    async def _wait_stopped(self, unit: MCBackend | MCBackupManager | MCProxy) -> None:
        """Wait for shutdown and distinguish cleanup failure from cancellation."""
        self.stop_unit_nowait(unit)
        await self.done_stopping(unit)
        if self.stop_error(unit) is not None:
            raise RuntimeError(f"Cleanup failed for {unit}") from self.stop_error(unit)

    async def _retire_backend(self, name: str, backend: MCBackend) -> None:
        """Release a backend identity only after Java, backup work, and cleanup finish."""
        await self._wait_stopped(backend.backup_manager)
        await self._wait_stopped(backend)
        if hasattr(backend, "server_proc") and backend.server_proc.returncode is None:
            raise RuntimeError(f"Java is still running for {name}")
        if not self.remove_unit_nowait(backend) or not self.remove_unit_nowait(
            backend.backup_manager
        ):
            raise RuntimeError(f"Backend {name} has not finished cleanup")
        del self.backends[name]
        del self.backup_managers[name]
        logger.info("Retired backend %s; server files retained", name)

    async def _configure_backend(
        self,
        name: str,
        listing: ServerListing,
        voice_host: str | None,
        revision: str,
    ) -> None:
        """Register or update a backend and backup manager without waiting for Java."""
        if revision != self.revision:
            return
        backend = self.backends.get(name)
        if backend is not None:
            await backend.configure(lambda: self._backend_configuration(name))
            current = self.config.server_listing.get(name)
            if backend.retiring or current is None or not current.enabled:
                return
        else:
            logger.info("Found server listing entry %s", name)
            root = self.root / "servers" / name
            if not root.resolve().is_relative_to((self.root / "servers").resolve()):
                raise RuntimeError(f"Backend {name} resolves outside the servers directory")
            if voice_host is None:
                # Preserve ambiguity warnings when applying, not on every comparison.
                self.get_voice_host(name)
            backend = MCBackend(name, root, self.acquire_port, listing, self, voice_host)
            self.backends[name] = backend
            self.backup_managers[name] = backend.backup_manager
            self.add_unit(
                backend,
                restart=False,
                stopped=listing.sleep_properties.timeout is not None
                and backend.version != UNKNOWN_VERSION,
            )
            # Setup failures are reconciled here, not an unbounded supervisor restart loop.
            self.add_unit(backend.backup_manager, restart=False)
        manager = backend.backup_manager
        if not self.is_running(manager):
            if self.is_stopping(manager):
                await self._wait_stopped(manager)
            if self.stop_error(manager) is not None:
                raise RuntimeError(f"Backup manager {name} still requires cleanup")
            self.start_unit_nowait(manager)
            if not await self.done_starting(manager):
                error = self.result(manager)
                raise (
                    error
                    if error is not None
                    else RuntimeError(f"Could not start backup manager {name}")
                )

    def _backend_configuration(self, name: str) -> BackendConfiguration | None:
        """Read the latest enabled declaration after a backend's policy wait finishes."""
        listing = self.config.server_listing.get(name)
        if listing is None or not listing.enabled:
            return None
        return listing.model_copy(deep=True), self.get_voice_host(name)

    async def _retire_proxy(self, name: str, proxy: MCProxy) -> None:
        """Finish proxy cleanup before releasing its identity and listeners."""
        await self._wait_stopped(proxy)
        if not self.remove_unit_nowait(proxy):
            raise RuntimeError(f"Proxy {name} is still stopping")
        del self.proxies[name]

    async def _configure_proxy(self, name: str, listing: ProxyListing, revision: str) -> None:
        """Start or update listeners while preserving working resources on failure."""
        if revision != self.revision:
            return
        proxy = self.proxies.get(name)
        if proxy is None:
            logger.info("Found proxy listing entry %s", name)
            proxy = MCProxy(name, self.backends, listing)
            self.proxies[name] = proxy
            self.add_unit(proxy, restart=False)
        if not self.is_running(proxy):
            if self.is_stopping(proxy):
                await self._wait_stopped(proxy)
            if self.stop_error(proxy) is not None:
                raise RuntimeError(f"Proxy {name} still requires cleanup")
            if self.is_stopped(proxy):
                proxy.listing = listing
            self.start_unit_nowait(proxy)
            if not await self.done_starting(proxy):
                error = self.result(proxy)
                raise error if error is not None else RuntimeError(f"Could not start proxy {name}")
        if proxy.listing != listing:
            await proxy.configure(listing)

    def _reconcile(self) -> None:
        """Schedule non-conflicting work toward the latest desired state without waiting."""
        backend: MCBackend | None
        proxy: MCProxy | None
        self._changed.clear()
        self._collect_operations()
        if self._retry_requested:
            self._retry_requested = False
            self._failures.clear()
            for retry_task in self._retry_tasks.values():
                retry_task.cancel()
            self._retry_tasks.clear()
        self._blocked.clear()
        # Clean up servers removed or disabled in the listing; finish existing retirements.
        for name, backend in tuple(self.backends.items()):
            target = self.config.server_listing.get(name)
            if target is None or not target.enabled or backend.retiring:
                backend.retiring = True
                key = f"backend/{name}"
                if self._can_launch(key):
                    self._launch(
                        key,
                        "retire",
                        self._retire_backend(name, backend),
                        root=backend.root.resolve(),
                    )
        # Clean up proxies removed or disabled in the listing.
        for name, proxy in tuple(self.proxies.items()):
            target_proxy = self.config.proxy_listing.get(name)
            if target_proxy is None or not target_proxy.enabled or proxy.retiring:
                proxy.retiring = True
                key = f"proxy/{name}"
                if self._can_launch(key):
                    self._launch(
                        key,
                        "retire",
                        self._retire_proxy(name, proxy),
                        listeners=self._listeners(proxy.listing),
                    )
        # Start or update servers in the listing when their resources are available.
        for name, listing in self.config.server_listing.items():
            key = f"backend/{name}"
            if not listing.enabled or not self._can_launch(key):
                continue
            backend = self.backends.get(name)
            if backend is not None and backend.retiring:
                continue
            host = self._voice_host(self.config, name)
            if (
                backend is not None
                and listing == backend.listing
                and host == backend.voice_host
                and self.is_running(backend.backup_manager)
            ):
                self._mark_observed(key)
                continue
            root = (self.root / "servers" / name).resolve()
            blocker = self._backend_blocker(name, root)
            if blocker:
                self._blocked[key] = blocker
                continue
            self._launch(
                key,
                "configure",
                self._configure_backend(name, listing.model_copy(deep=True), host, self.revision),
                root=root,
            )
        # Start or update proxies in the listing when their resources are available.
        for name, listing_proxy in self.config.proxy_listing.items():
            key = f"proxy/{name}"
            if not listing_proxy.enabled or not self._can_launch(key):
                continue
            proxy = self.proxies.get(name)
            if proxy is not None and proxy.retiring:
                continue
            if proxy is not None and self.is_running(proxy) and listing_proxy == proxy.listing:
                self._mark_observed(key)
                continue
            blocker = self._proxy_blocker(name, listing_proxy)
            if blocker:
                self._blocked[key] = blocker
                continue
            self._launch(
                key,
                "configure",
                self._configure_proxy(name, listing_proxy.model_copy(deep=True), self.revision),
                listeners=self._listeners(listing_proxy),
            )
        # Undeclared resources without an instance have nothing left to reconcile.
        desired = {
            f"backend/{name}"
            for name, listing in self.config.server_listing.items()
            if listing.enabled
        }
        desired |= {
            f"proxy/{name}"
            for name, listing in self.config.proxy_listing.items()
            if listing.enabled
        }
        instances = {f"backend/{n}" for n in self.backends} | {f"proxy/{n}" for n in self.proxies}
        for key in self._failures.keys() - desired - instances:
            del self._failures[key]
            timer = self._retry_tasks.pop(key, None)
            if timer is not None:
                timer.cancel()
        for key in self._observed.keys() - desired - instances:
            del self._observed[key]

    def _mark_observed(self, key: str) -> None:
        """Record a satisfied declaration and clear obsolete failures and retry timers."""
        self._observed[key] = self.revision
        self._failures.pop(key, None)
        timer = self._retry_tasks.pop(key, None)
        if timer is not None:
            timer.cancel()

    def _resource_status[T: ResourceStatus](
        self, key: str, enabled: bool, unit: MCBackend | MCProxy | None, status_type: type[T]
    ) -> T:
        """Describe desired, observed, and in-flight revisions alongside resource health."""
        operation = self._operations.get(key)
        failure = self._failures.get(key)
        state: ResourceState = "pending" if enabled else "disabled"
        reason: str | None = None
        if operation is not None:
            state = "retiring" if operation.kind == "retire" else "reconciling"
        elif key in self._blocked:
            state, reason = "blocked", self._blocked[key]
        elif failure is not None:
            state, reason = "failed", failure.reason
        elif unit is not None:
            error = self.result(unit)
            if error is not None and not isinstance(error, asyncio.CancelledError):
                state, reason = "failed", type(error).__name__
            elif self.is_running(unit):
                state = "ready"
            elif self.is_stopped(unit) and isinstance(unit, MCBackend):
                state = "sleeping"
            else:
                state = "starting"
        return status_type(
            state=state,
            reason=reason,
            desired_revision=self.revision,
            observed_revision=self._observed.get(key),
            operation_revision=operation.revision if operation else None,
            failure_revision=failure.revision if failure else None,
            retry_in_seconds=max(0.0, failure.retry_at - time.monotonic())
            if failure and failure.retry_at is not None
            else None,
            lifecycle=str(self.status(unit)) if unit else None,
            retiring=unit.retiring if unit else False,
        )

    def configuration_status(self) -> RuntimeStatus:
        """Report observed resource state independently of configuration acceptance."""
        backends: dict[str, BackendResourceStatus] = {}
        proxies: dict[str, ProxyResourceStatus] = {}
        for name in self.config.server_listing.keys() | self.backends.keys():
            backend = self.backends.get(name)
            listing = self.config.server_listing.get(name)
            backend_status = self._resource_status(
                f"backend/{name}", bool(listing and listing.enabled), backend, BackendResourceStatus
            )
            if backend is not None:
                backend_status.version = backend.version.model_copy(deep=True)
                backend_status.online_players = backend.online_players
                backend_status.configuration = backend.listing.model_copy(deep=True)
                backend_status.backup_manager_lifecycle = str(self.status(backend.backup_manager))
                backend_status.pending_restart = (
                    backend.active_jvm_flags is not None
                    and backend.backup_process_active()
                    and (
                        backend.active_jvm_flags != backend.listing.jvm_flags
                        or backend.active_voice_host != backend.voice_host
                    )
                )
            backends[name] = backend_status
        for name in self.config.proxy_listing.keys() | self.proxies.keys():
            proxy = self.proxies.get(name)
            target = self.config.proxy_listing.get(name)
            proxy_status = self._resource_status(
                f"proxy/{name}", bool(target and target.enabled), proxy, ProxyResourceStatus
            )
            if proxy is not None:
                proxy_status.configuration = proxy.listing.model_copy(deep=True)
            proxies[name] = proxy_status
        return RuntimeStatus(revision=self.revision, backends=backends, proxies=proxies)

    async def run(self) -> None:
        while True:
            self._reconcile()
            # Wait until the config changes or a proxy or server task is canceled or errors out.
            # Operation completions and resource retry deadlines also wake reconciliation.
            (_, done_units), (_, _) = await self.supervise_until([self._changed])
            for unit, result in done_units.items():
                if isinstance(unit, MCBackend) and isinstance(result, AcquirePortError):
                    logger.error("Backend %s stopped: could not acquire backend port", unit.name)

    async def _stop(self, *args: Any) -> None:
        self._closing = True
        for backend in self.backends.values():
            backend.retiring = True
        for proxy in self.proxies.values():
            proxy.retiring = True
        tasks = [operation.task for operation in self._operations.values()] + list(
            self._retry_tasks.values()
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._operations.clear()
        self._retry_tasks.clear()
        await super()._stop(*args)
