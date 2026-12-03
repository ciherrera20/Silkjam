"""Typed management operations, stream entries, and stored backup metadata."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from backend.models.resource_state import ResourceState

type Action = Literal["start", "stop", "restart"]


class RconRequest(BaseModel):
    """Accept a single bounded Minecraft console command."""

    command: str = Field(min_length=1, max_length=2048, pattern=r"^[^\x00\r\n]+$")


class RconResult(BaseModel):
    """Return Minecraft's console response as plain text."""

    output: str


@dataclass(frozen=True)
class BackendCommand:
    """Request a valid one-shot action on a backend."""

    name: str
    action: Action
    kind: Literal["backend"] = field(default="backend", init=False)


@dataclass(frozen=True)
class ProxyRestart:
    """Request the only supported proxy action without accepting an action argument."""

    name: str
    action: Literal["restart"] = field(default="restart", init=False)
    kind: Literal["proxy"] = field(default="proxy", init=False)


type ResourceCommand = BackendCommand | ProxyRestart


class OperationIdentity(BaseModel):
    """Share immutable command identity across typed progress and terminal snapshots."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: UUID
    resource: str
    action: Action
    created_at: datetime


class ActiveOperation(OperationIdentity):
    """Give nonterminal operations a typed failure transition."""

    def fail(self, reason: str) -> FailedOperation:
        """Create a complete immutable failure snapshot without bypassing validation."""
        return FailedOperation(
            id=self.id,
            resource=self.resource,
            action=self.action,
            created_at=self.created_at,
            finished_at=datetime.now(UTC),
            reason=reason,
        )


class PendingOperation(ActiveOperation):
    """Represent an accepted command that has not begun executing."""

    state: Literal["pending"] = "pending"

    def running(self) -> RunningOperation:
        """Create the next state without mutating previously published events."""
        return RunningOperation(
            id=self.id,
            resource=self.resource,
            action=self.action,
            created_at=self.created_at,
        )


class RunningOperation(ActiveOperation):
    """Represent executing work that may finish successfully or fail."""

    state: Literal["running"] = "running"

    def succeed(self) -> SucceededOperation:
        """Create a success snapshot with its required completion timestamp."""
        return SucceededOperation(
            id=self.id,
            resource=self.resource,
            action=self.action,
            created_at=self.created_at,
            finished_at=datetime.now(UTC),
        )


class SucceededOperation(OperationIdentity):
    """Represent completed work; a completion timestamp is mandatory."""

    state: Literal["succeeded"] = "succeeded"
    finished_at: datetime


class FailedOperation(OperationIdentity):
    """Represent failed work with a mandatory timestamp and sanitized failure reason."""

    state: Literal["failed"] = "failed"
    finished_at: datetime
    reason: str


type InProgressOperation = Annotated[
    PendingOperation | RunningOperation,
    Field(discriminator="state"),
]
type CompletedOperation = Annotated[
    SucceededOperation | FailedOperation,
    Field(discriminator="state"),
]
type ManagementOperation = Annotated[
    PendingOperation | RunningOperation | SucceededOperation | FailedOperation,
    Field(discriminator="state"),
]


class EventEnvelope(BaseModel):
    """Share stream-assigned cursors and timestamps across concrete event payloads."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = ""
    timestamp: datetime


class OperationEvent(EventEnvelope):
    """Report progress for a command affecting exactly one resource."""

    event: Literal["operation"] = "operation"
    resource: str
    operation: ManagementOperation


class ResourceEvent(EventEnvelope):
    """Notify consumers of an observed resource state change or removal."""

    event: Literal["resource"] = "resource"
    resource: str
    revision: str
    state: ResourceState | Literal["removed"]


class ConfigurationEvent(EventEnvelope):
    """Announce desired configuration acceptance for a resource."""

    event: Literal["configuration"] = "configuration"
    resource: str
    revision: str


class LogEvent(EventEnvelope):
    """Carry one bounded console line with its source and owning backend."""

    event: Literal["log"] = "log"
    resource: str
    source: Literal["stdout", "stderr"]
    message: str = Field(max_length=9000)


class GapEvent(EventEnvelope):
    """Tell a subscriber that complete cursor replay is unavailable."""

    event: Literal["gap"] = "gap"
    message: str


class ClosedEvent(EventEnvelope):
    """Terminate a stream when its owning resource or service shuts down."""

    event: Literal["closed"] = "closed"


type StreamEvent = Annotated[
    OperationEvent | ResourceEvent | ConfigurationEvent | LogEvent | GapEvent | ClosedEvent,
    Field(discriminator="event"),
]


class BackupListing(BaseModel):
    """Return filename-derived world time and UTC creation time for an existing archive."""

    filename: str
    created_at: datetime
    gameplay_ticks: int
    gameplay_seconds: float
    size_bytes: int
