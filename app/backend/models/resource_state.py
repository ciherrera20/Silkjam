"""Shared resource health states for runtime snapshots and management events."""

from typing import Literal

type ResourceState = Literal[
    "pending",
    "disabled",
    "retiring",
    "reconciling",
    "blocked",
    "failed",
    "ready",
    "sleeping",
    "starting",
]
