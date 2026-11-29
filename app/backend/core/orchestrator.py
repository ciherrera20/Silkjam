import asyncio
import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from backend.core.backend import MCBackend
from backend.core.backup_manager import MCBackupManager
from backend.core.ports import PortProtocol
from backend.core.proxy import MCProxy
from backend.models import UNKNOWN_VERSION, Config
from backend.supervisor import Supervisor

logger = logging.getLogger(__name__)

MINECRAFT_PORT = os.environ.get("MINECRAFT_PORT", 25565)
SERVER_PORTS = os.environ.get("SERVER_PORTS", "40000:45000")
DOMAIN = os.environ["DOMAIN"]


class AcquirePortError(RuntimeError):
    pass


class MCOrchestrator(Supervisor):
    def __init__(self, root: str | Path):
        super().__init__()

        self.root = Path(root)

        # Proxy and server listings
        self.config: Config
        # Notify run_servers whenever the server listing changes
        self._config_changed = asyncio.Event()

        self.proxies: dict[str, MCProxy] = {}  # Proxy name -> MCProxy object
        self.backends: dict[str, MCBackend] = {}  # Server name -> MCBackend object
        self.backup_managers: dict[str, MCBackupManager] = {}

        # Create server port range and keep track of allocated ports by protocol.
        self.server_port_range = tuple(int(p) for p in SERVER_PORTS.split(":"))
        self.acquired_server_ports: dict[PortProtocol, set[int]] = {
            PortProtocol.TCP: set(),
            PortProtocol.UDP: set(),
        }

    async def _start(self) -> None:
        await super()._start()

        # Open and read config file
        self.config = Config.load(self.root / "config.json")
        self.config.dump(self.root / "config.json")
        logger.info("Loaded configuration from %s", self.root / "config.json")
        self._config_changed.set()

    def _reserved_proxy_ports(self, protocol: PortProtocol) -> set[int]:
        """Return configured and active proxy ports for a transport protocol."""

        if protocol is PortProtocol.TCP:
            configured_ports = {
                listing.port
                for listing in self.config.proxy_listing.values()
                if listing.enabled and listing.valid
            }
            active_ports = {proxy.port for proxy in self.proxies.values()}
        else:
            configured_ports = {
                listing.voice_port
                for listing in self.config.proxy_listing.values()
                if listing.enabled and listing.valid and listing.voice_port is not None
            }
            active_ports = {
                proxy.voice_port for proxy in self.proxies.values() if proxy.voice_port is not None
            }
        return configured_ports | active_ports

    @contextmanager
    def acquire_port(self, protocol: PortProtocol) -> Generator[int]:
        # Find available port
        port = None
        lo, hi = self.server_port_range
        unavailable_ports = self.acquired_server_ports[protocol] | self._reserved_proxy_ports(
            protocol
        )
        for p in range(lo, hi + 1):
            if p not in unavailable_ports:
                port = p
                break

        # Allocate it
        if port is None:
            raise AcquirePortError(f"Could not acquire {protocol} port in range {lo}:{hi}")

        logger.debug("Acquiring %s port %s", protocol, port)
        self.acquired_server_ports[protocol].add(port)

        # Yield port and deallocate after its done being used
        try:
            yield port
        finally:
            logger.debug("Releasing %s port %s", protocol, port)
            self.acquired_server_ports[protocol].discard(port)

    def update_config(self) -> None:
        # Dump updated config and flag change
        self.config.dump(self.root / "config.json")
        self.config.validate_semantics()
        logger.info("Saved configuration changes")
        self._config_changed.set()

    def get_voice_host(self, backend_name: str) -> str | None:
        """Return the sole public voice endpoint that routes to a backend."""

        voice_ports = {
            listing.voice_port
            for listing in self.config.proxy_listing.values()
            if (
                listing.enabled
                and listing.valid
                and listing.voice_port is not None
                and backend_name in listing.subdomains.values()
            )
        }
        if len(voice_ports) != 1:
            if voice_ports:
                logger.warning(
                    "Backend %s is routed through multiple voice endpoints; not setting voice_host",
                    backend_name,
                )
            return None

        return f"{DOMAIN}:{voice_ports.pop()}"

    def reload_config(self) -> None:
        logger.info("Applying configuration changes")
        # Start proxies in the listing that are not currently running
        proxy_listing_names = set()
        for proxy_name, proxy_listing in self.config.proxy_listing.items():
            proxy_listing_names.add(proxy_name)
            if proxy_name not in self.proxies:
                logger.info("Found proxy listing entry %s", proxy_name)
                if not proxy_listing.valid:
                    logger.error(
                        "Skipping invalid proxy listing entry %s with the following error(s):",
                        proxy_name,
                    )
                    for msg in proxy_listing.errors:
                        logger.error(msg)
                elif not proxy_listing.enabled:
                    logger.info("Skipping disabled proxy listing entry %s", proxy_name)
                else:
                    proxy = MCProxy(proxy_name, self.backends, proxy_listing)
                    self.proxies[proxy_name] = proxy
                    self.add_unit(proxy)

        # Cleanup any proxies in the listing that no longer exist
        removed_proxy_names = set()
        for proxy_name, proxy in self.proxies.items():
            if proxy_name not in proxy_listing_names:
                self.remove_unit_nowait(proxy)
                removed_proxy_names.add(proxy_name)
        for proxy_name in removed_proxy_names:
            del self.proxies[proxy_name]

        # Start servers in the listing that are not currently running
        backend_names = set()
        for backend_name, server_listing in self.config.server_listing.items():
            backend_names.add(backend_name)
            if backend_name not in self.backends:
                logger.info("Found server listing entry %s", backend_name)
                if not server_listing.valid:
                    logger.error(
                        "Skipping invalid server listing entry %s with the following error(s):",
                        backend_name,
                    )
                    for msg in server_listing.errors:
                        logger.error(msg)
                elif not server_listing.enabled:
                    logger.info("Skipping disabled server listing entry %s", backend_name)
                else:
                    backend = MCBackend(
                        backend_name,
                        self.root / "servers" / backend_name,
                        self.acquire_port,
                        server_listing,
                        self,
                        self.get_voice_host(backend_name),
                    )
                    backend.on_listing_change(self.update_config)
                    self.backends[backend_name] = backend
                    self.backup_managers[backend_name] = backend.backup_manager
                    self.add_unit(
                        backend,
                        restart=False,
                        stopped=server_listing.sleep_properties.timeout is not None
                        and server_listing.version != UNKNOWN_VERSION,
                    )
                    self.add_unit(backend.backup_manager)

        # Cleanup any servers in the listing that no longer exist
        removed_backend_names = set()
        for backend_name, backend in self.backends.items():
            if backend_name not in backend_names:
                self.remove_unit_nowait(backend)
                removed_backend_names.add(backend_name)
        for backend_name in removed_backend_names:
            backup_manager = self.backup_managers.pop(backend_name)
            self.remove_unit_nowait(backup_manager)
            del self.backends[backend_name]

    async def run(self) -> None:
        while True:
            # Wait until the config changes or a proxy or server task is canceled or errors out
            (done_events, done_units), (_, _) = await self.supervise_until(
                [self._config_changed], return_when=Supervisor.FIRST_EVENT_OR_UNIT
            )
            if self._config_changed in done_events:
                logger.debug("Config change requested")
                self.reload_config()
                self._config_changed.clear()
            for unit in done_units:
                if isinstance(unit, MCBackend):
                    result = done_units[unit]
                    if isinstance(result, AcquirePortError):
                        logger.error("Stopping %s: could not acquire backend port", unit.name)
                        self.stop_unit_nowait(unit)

    async def _stop(self, *args: Any) -> None:
        # Write server listing file
        await super()._stop(*args)
