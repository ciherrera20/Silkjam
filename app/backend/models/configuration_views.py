"""Typed configuration acknowledgements and detached runtime snapshots."""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from backend.models.config import Config
from backend.models.management import CompletedOperation, InProgressOperation
from backend.models.proxy_listing import ProxyListing
from backend.models.resource_state import ResourceState as ResourceState
from backend.models.server_listing import ServerListing, Version


class ConfigChange(BaseModel):
    """Describe one advisory resource change returned by configuration previews."""

    resource: str
    action: str
    details: str


class ConfigurationAcceptance(BaseModel):
    """Acknowledge desired state without claiming its resources are ready."""

    revision: str
    state: Literal["accepted"] = "accepted"
    changes: list[ConfigChange]


@dataclass(kw_only=True)
class ResourceStatus:
    """Pass common resource health and revision observations between components."""

    state: ResourceState
    desired_revision: str
    reason: str | None = None
    observed_revision: str | None = None
    operation_revision: str | None = None
    failure_revision: str | None = None
    retry_in_seconds: float | None = None
    lifecycle: str | None = None
    retiring: bool = False


@dataclass(kw_only=True)
class BackendResourceStatus(ResourceStatus):
    """Describe a backend's current definition, observations, and next-start changes."""

    version: Version | None = None
    online_players: int | None = None
    configuration: ServerListing | None = None
    backup_manager_lifecycle: str | None = None
    pending_restart: bool = False


@dataclass(kw_only=True)
class ProxyResourceStatus(ResourceStatus):
    """Describe a proxy's health alongside the listener definition currently in use."""

    configuration: ProxyListing | None = None


@dataclass(kw_only=True)
class RuntimeStatus:
    """Group backend and proxy observations for one desired configuration revision."""

    revision: str
    backends: dict[str, BackendResourceStatus] = field(default_factory=dict)
    proxies: dict[str, ProxyResourceStatus] = field(default_factory=dict)
    active_operations: list[InProgressOperation] = field(default_factory=list)
    recent_operations: list[CompletedOperation] = field(default_factory=list)
    event_watermark: str = ""


@dataclass(kw_only=True)
class ConfigurationStatus:
    """Report outstanding configuration work, disk divergence, and resource health."""

    revision: str
    pending_changes: list[ConfigChange]
    unapplied_file_changes: bool
    file_read_failed: bool
    runtime: RuntimeStatus


@dataclass(kw_only=True)
class ConfigurationSnapshot:
    """Return accepted normalized configuration together with its revision."""

    revision: str
    config: Config


@dataclass(kw_only=True)
class ConfigurationPreview:
    """Return an advisory change plan based on the current desired revision."""

    revision: str
    changes: list[ConfigChange]
