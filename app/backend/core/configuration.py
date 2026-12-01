"""Accept desired revisions independently of asynchronous runtime application."""

import asyncio
import hashlib
import json
import logging
import re
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from types import TracebackType
from typing import Literal, Protocol, Self

from backend.models import Config
from backend.models.configuration_views import (
    ConfigChange,
    ConfigurationAcceptance,
    ConfigurationStatus,
    RuntimeStatus,
)
from backend.utils.persistence import atomic_write

logger = logging.getLogger(__name__)


class ConfigurationConflict(Exception):
    """The submitted revision or disk contents are no longer current."""


class ConfigurationInvalid(ValueError):
    """A candidate fails cross-resource validation."""


class ConfigurationRuntime(Protocol):
    """Let the coordinator preview, publish, and inspect an independent runtime."""

    def plan_config(self, config: Config) -> list[ConfigChange]:
        """Describe candidate changes without scheduling resource operations."""
        ...

    def set_desired_config(self, config: Config, revision: str) -> None:
        """Publish a snapshot and wake reconciliation, without resource operations."""
        ...

    def configuration_status(self) -> RuntimeStatus:
        """Report observed resource state independently of configuration acceptance."""
        ...


def fingerprint(contents: bytes) -> str:
    """Hash exact file bytes, including whitespace and field ordering."""
    return hashlib.sha256(contents).hexdigest()


def config_revision(config: Config) -> str:
    """Hash normalized desired configuration independently of JSON formatting."""
    canonical = json.dumps(
        config.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return fingerprint(canonical.encode("utf-8"))


def validate_config(contents: bytes) -> Config:
    """Parse configuration and reject invalid names or cross-resource references."""
    config = Config.model_validate_json(contents)
    errors = [
        f"proxy {name}: {error}"
        for name, listing in config.proxy_listing.items()
        for error in listing.errors
    ]
    for name in config.server_listing:
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", name):
            errors.append(f"Invalid backend name: {name!r}")
    if errors:
        raise ConfigurationInvalid("; ".join(errors))
    return config


class ConfigurationCoordinator(AbstractAsyncContextManager["ConfigurationCoordinator"]):
    """Validate, persist, and publish desired configuration without waiting for resources.

    Use async with ConfigurationCoordinator(path, runtime) to load initial state,
    then preview(), reload(), and submit() for edits within that context.
    Submissions carry the content-based revision returned by config/status reads;
    raw-file fingerprints separately protect unapplied manual edits. The runtime
    owns resource reconciliation and health reporting. Context exit rejects further
    mutations without shutting down the runtime. Each coordinator is single-use.
    """

    def __init__(self, path: Path, runtime: ConfigurationRuntime):
        """Track accepted desired state and its corresponding disk fingerprint."""
        self.path = path
        self.runtime = runtime
        self._config: Config
        self.revision = ""
        self.accepted_fingerprint = ""
        self.acceptance: ConfigurationAcceptance | None = None
        self._lock = asyncio.Lock()
        self._entered = False
        self._closing = False

    @property
    def config(self) -> Config:
        """Return a detached snapshot so callers cannot mutate accepted state."""
        return self._config.model_copy(deep=True)

    async def __aenter__(self) -> Self:
        """Load initial desired state, creating defaults only for a missing file."""
        if self._entered or self._closing:
            raise RuntimeError("ConfigurationCoordinator contexts are single-use")
        self._entered = True
        try:
            if not self.path.exists():
                self.path.parent.mkdir(parents=True, exist_ok=True)
                Config.default().dump(self.path)
            await self.reload()
        except BaseException:
            self._closing = True
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]:
        """Reject further mutations without suppressing errors or stopping the runtime."""
        self._closing = True
        return False

    def _check_available(self, revision: str | None = None) -> None:
        """Reject shutdown-time writes and stale revision preconditions."""
        if self._closing:
            raise ConfigurationConflict("Service is shutting down")
        if not self._entered:
            raise ConfigurationConflict("ConfigurationCoordinator has not been entered")
        if revision is not None and revision != self.revision:
            raise ConfigurationConflict("Configuration revision is stale; read it again")

    def preview(self, contents: bytes | None = None) -> list[ConfigChange]:
        """Validate and plan a candidate without persisting or publishing it."""
        candidate = validate_config(self.path.read_bytes() if contents is None else contents)
        return self.runtime.plan_config(candidate)

    async def reload(self, revision: str | None = None) -> ConfigurationAcceptance:
        """Accept the current file without rewriting its contents."""
        async with self._lock:
            self._check_available(revision)
            contents = self.path.read_bytes()
            candidate = validate_config(contents)
            accepted = self._accept(candidate, fingerprint(contents))
            logger.info("Loaded configuration from %s", self.path)
            return accepted

    async def submit(self, contents: bytes, revision: str) -> ConfigurationAcceptance:
        """Persist and accept a candidate unless its revision or disk state is stale."""
        async with self._lock:
            self._check_available(revision)
            candidate = validate_config(contents)
            if fingerprint(self.path.read_bytes()) != self.accepted_fingerprint:
                raise ConfigurationConflict(
                    "Configuration file has unapplied edits; reload it first"
                )
            # Compute the plan before persistence so planning errors cannot leave a new file.
            changes = self.runtime.plan_config(candidate)
            normalized = candidate.model_dump_json(indent=4, by_alias=True)
            atomic_write(self.path, normalized)
            logger.info("Saved configuration changes")
            return self._accept(candidate, fingerprint(normalized.encode()), changes)

    def _accept(
        self, candidate: Config, file_fingerprint: str, changes: list[ConfigChange] | None = None
    ) -> ConfigurationAcceptance:
        """Publish desired state with a content-based revision and wake reconciliation."""
        if changes is None:
            changes = self.runtime.plan_config(candidate)
        revision = config_revision(candidate)
        self._config = candidate.model_copy(deep=True)
        self.accepted_fingerprint = file_fingerprint
        self.revision = revision
        status = ConfigurationAcceptance(revision=self.revision, changes=changes)
        self.acceptance = status
        self.runtime.set_desired_config(candidate.model_copy(deep=True), self.revision)
        logger.info("Accepted configuration revision %s (%s changes)", self.revision, len(changes))
        return status.model_copy(deep=True)

    def status(self) -> ConfigurationStatus:
        """Report live pending changes, disk divergence, and independent resource health."""
        try:
            changed = fingerprint(self.path.read_bytes()) != self.accepted_fingerprint
            file_error = False
        except OSError:
            changed = True
            file_error = True
        runtime = self.runtime.configuration_status()
        pending = [
            change.model_copy(deep=True)
            for change in self.runtime.plan_config(self._config.model_copy(deep=True))
        ]
        resources = {change.resource for change in pending}
        for kind, statuses in (("backend", runtime.backends), ("proxy", runtime.proxies)):
            for name, status in statuses.items():
                resource = f"{kind}/{name}"
                if status.operation_revision is not None and resource not in resources:
                    pending.append(
                        ConfigChange(
                            resource=resource,
                            action="remove" if status.retiring else "update",
                            details="Wait for in-progress configuration work to finish",
                        )
                    )
        for name, backend in runtime.backends.items():
            if backend.pending_restart and not backend.retiring:
                pending.append(
                    ConfigChange(
                        resource=f"backend/{name}",
                        action="restart",
                        details="JVM flags or voice host await the next server start",
                    )
                )
        return ConfigurationStatus(
            revision=self.revision,
            pending_changes=pending,
            unapplied_file_changes=changed,
            file_read_failed=file_error,
            runtime=runtime,
        )
