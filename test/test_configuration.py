import asyncio
import json
from dataclasses import is_dataclass
from pathlib import Path
from unittest.mock import patch

import pytest
from backend.core.configuration import (
    ConfigurationConflict,
    ConfigurationCoordinator,
    ConfigurationInvalid,
)
from backend.models import Config
from backend.models.configuration_views import (
    BackendResourceStatus,
    ConfigChange,
    ResourceState,
    RuntimeStatus,
)


class Runtime:
    """Record desired state without performing resource operations."""

    def __init__(self) -> None:
        """Initialize recorded revisions and independently controlled resource health."""
        self.revisions: list[str] = []
        self.desired: Config | None = None
        self.health: ResourceState = "retiring"

    def plan_config(self, config: Config) -> list[ConfigChange]:
        """Describe candidate changes without scheduling resource operations."""
        return [ConfigChange(resource="test", action="update", details="test")]

    def set_desired_config(self, config: Config, revision: str) -> None:
        """Record desired snapshots without waiting for resource readiness."""
        self.revisions.append(revision)
        self.desired = config

    def configuration_status(self) -> RuntimeStatus:
        """Report resource state independently of configuration acceptance."""
        revision = self.revisions[-1] if self.revisions else ""
        return RuntimeStatus(
            revision=revision,
            backends={"test": BackendResourceStatus(state=self.health, desired_revision=revision)},
        )


def test_status_reports_live_pending_changes(tmp_path: Path) -> None:
    """Drop completed changes but retain in-flight work and next-start settings."""
    async def scenario() -> None:
        """Simulate convergence independently from the historical acceptance response."""
        runtime = Runtime()
        async with ConfigurationCoordinator(tmp_path / "config.json", runtime) as coordinator:
            assert coordinator.status().pending_changes
            revision = coordinator.revision
            snapshot = RuntimeStatus(
                revision=revision,
                backends={
                    "test": BackendResourceStatus(
                        state="reconciling",
                        desired_revision=revision,
                        operation_revision=revision,
                    )
                },
            )
            with (
                patch.object(runtime, "plan_config", return_value=[]),
                patch.object(runtime, "configuration_status", return_value=snapshot),
            ):
                assert coordinator.status().pending_changes[0].action == "update"
                backend = snapshot.backends["test"]
                backend.operation_revision = None
                backend.state = "ready"
                backend.pending_restart = True
                assert coordinator.status().pending_changes[0].action == "restart"
                backend.pending_restart = False
                assert coordinator.status().pending_changes == []
                assert coordinator.acceptance is not None
                assert coordinator.acceptance.changes

    asyncio.run(scenario())


def test_reload_and_preview_never_rewrite(tmp_path: Path) -> None:
    """Preserve disk bytes during initial loading, previews, and invalid reloads."""

    async def scenario() -> None:
        """Exercise read-only configuration paths within one event loop."""
        path = tmp_path / "config.json"
        original = b'{"proxy_listing": {}, "server_listing": {}}\n'
        path.write_bytes(original)
        runtime = Runtime()
        coordinator = ConfigurationCoordinator(path, runtime)
        coordinator.preview()
        assert not runtime.revisions
        async with coordinator:
            assert path.read_bytes() == original
            assert coordinator.config.model_dump() == {"proxy_listing": {}, "server_listing": {}}
            revision = coordinator.revision
            path.write_text("invalid")
            with pytest.raises(ValueError):
                await coordinator.reload()
            assert coordinator.revision == revision
            assert coordinator.status().unapplied_file_changes is True
            assert path.read_text() == "invalid"

    asyncio.run(scenario())


def test_conflicts_and_failed_writes(tmp_path: Path) -> None:
    """Reject stale edits and preserve accepted state when persistence fails."""

    async def scenario() -> None:
        """Exercise conflicts and failed writes within one event loop."""
        runtime = Runtime()
        async with ConfigurationCoordinator(tmp_path / "config.json", runtime) as coordinator:
            revision = coordinator.revision
            contents = coordinator.path.read_bytes()
            with pytest.raises(ConfigurationConflict, match="stale"):
                await coordinator.submit(contents, "stale")
            coordinator.path.write_bytes(contents + b"\n")
            with pytest.raises(ConfigurationConflict, match="unapplied"):
                await coordinator.submit(contents, revision)
            await coordinator.reload()
            revision = coordinator.revision
            with patch("backend.core.configuration.atomic_write", side_effect=OSError("disk full")):
                with pytest.raises(OSError):
                    await coordinator.submit(contents, revision)
            assert coordinator.revision == revision
            assert coordinator.path.read_bytes() == contents + b"\n"
            assert runtime.revisions == [runtime.revisions[0], revision]

    asyncio.run(scenario())


def test_acceptance_does_not_wait_for_or_retry_resource_health(tmp_path: Path) -> None:
    """Accept desired state independently of unhealthy or retiring resources."""

    async def scenario() -> None:
        """Publish revisions while independently changing fake resource health."""
        runtime = Runtime()
        async with ConfigurationCoordinator(tmp_path / "config.json", runtime) as coordinator:
            contents = coordinator.path.read_bytes()
            first = coordinator.revision
            accepted = await coordinator.submit(contents, first)
            assert accepted.state == "accepted"
            assert accepted.revision == first
            assert runtime.health == "retiring"
            runtime.health = "failed"
            latest = await coordinator.reload()
            await asyncio.sleep(0)
            assert latest.state == "accepted"
            assert len(runtime.revisions) == 3
            assert coordinator.status().runtime.backends["test"].state == "failed"
            snapshot = coordinator.status()
            assert is_dataclass(snapshot)
            assert is_dataclass(snapshot.runtime)
            snapshot.pending_changes.clear()
            assert coordinator.status().pending_changes
            assert coordinator.acceptance is not None
            assert coordinator.acceptance.changes
            assert runtime.desired is not None
            runtime.desired.proxy_listing.clear()
            assert coordinator.config.proxy_listing
        with pytest.raises(ConfigurationConflict, match="shutting down"):
            await coordinator.reload()

    asyncio.run(scenario())


def test_concurrent_stale_submissions_are_serialized(tmp_path: Path) -> None:
    """Prevent concurrent clients from overwriting changed desired state."""

    async def scenario() -> None:
        """Submit different candidates against the same initial revision."""
        async with ConfigurationCoordinator(tmp_path / "config.json", Runtime()) as coordinator:
            revision = coordinator.revision
            contents = coordinator.path.read_bytes()
            results = await asyncio.gather(
                coordinator.submit(b'{"proxy_listing":{},"server_listing":{}}', revision),
                coordinator.submit(contents, revision),
                return_exceptions=True,
            )
            assert sum(isinstance(result, ConfigurationConflict) for result in results) == 1

    asyncio.run(scenario())


def test_revision_tracks_normalized_content_not_acceptance_or_file_bytes(tmp_path: Path) -> None:
    """Equivalent JSON and explicit defaults share a revision across restarts."""

    async def scenario() -> None:
        """Compare canonical revisions with independent raw-file fingerprints."""
        path = tmp_path / "config.json"
        path.write_text('{"proxy_listing":{},"server_listing":{"test":{"enabled":false}}}')
        async with ConfigurationCoordinator(path, Runtime()) as coordinator:
            revision = coordinator.revision
            raw_fingerprint = coordinator.accepted_fingerprint
            normalized = coordinator.config.model_dump(mode="json", by_alias=True)
            path.write_text(json.dumps(dict(reversed(list(normalized.items()))), indent=2))
            assert coordinator.status().unapplied_file_changes is True
            await coordinator.reload()
            assert coordinator.revision == revision
            assert coordinator.accepted_fingerprint != raw_fingerprint
            identical = await asyncio.gather(
                coordinator.submit(path.read_bytes(), revision),
                coordinator.submit(path.read_bytes(), revision),
            )
            assert all(result.revision == revision for result in identical)
            async with ConfigurationCoordinator(path, Runtime()) as restarted:
                assert restarted.revision == revision
            changed = b'{"proxy_listing":{},"server_listing":{"test":{"enabled":true}}}'
            accepted = await coordinator.submit(changed, revision)
            assert accepted.revision != revision

    asyncio.run(scenario())


def test_semantic_errors_reject_before_acceptance(tmp_path: Path) -> None:
    """Allow pure preview validation without entering a publishing lifecycle."""
    coordinator = ConfigurationCoordinator(tmp_path / "config.json", Runtime())
    invalid = (
        b'{"proxy_listing":{"p":{"port":25565,"enabled":true,'
        b'"subdomains":{"":"missing"}}},"server_listing":{}}'
    )
    with pytest.raises(ConfigurationInvalid, match="non-existent"):
        coordinator.preview(invalid)
    with pytest.raises(ConfigurationInvalid, match="backend name"):
        coordinator.preview(b'{"proxy_listing":{},"server_listing":{"../escape":{"enabled":true}}}')


def test_context_exit_on_error_rejects_writes_without_stopping_runtime(tmp_path: Path) -> None:
    """Propagate body errors, close mutations, and leave runtime ownership with the caller."""

    async def scenario() -> None:
        """Exercise single-use context ownership and shutdown-time mutation guards."""
        runtime = Runtime()
        coordinator = ConfigurationCoordinator(tmp_path / "config.json", runtime)
        with pytest.raises(ConfigurationConflict, match="not been entered"):
            await coordinator.reload()
        with pytest.raises(RuntimeError, match="body failed"):
            async with coordinator as entered:
                assert entered is coordinator
                with pytest.raises(RuntimeError, match="single-use"):
                    async with coordinator:
                        pytest.fail("Nested entry must not succeed")
                await coordinator.reload()
                raise RuntimeError("body failed")
        assert len(runtime.revisions) == 2
        assert runtime.desired is not None
        with pytest.raises(ConfigurationConflict, match="shutting down"):
            await coordinator.submit(b"{}", coordinator.revision)
        with pytest.raises(RuntimeError, match="single-use"):
            async with coordinator:
                pytest.fail("Closed coordinators must not be reused")

    asyncio.run(scenario())


def test_failed_context_entry_does_not_publish(tmp_path: Path) -> None:
    """Reject invalid startup input before entering the body or publishing desired state."""

    async def scenario() -> None:
        """Keep a failed entry inactive and preserve the invalid file for correction."""
        path = tmp_path / "config.json"
        path.write_text("invalid")
        runtime = Runtime()
        coordinator = ConfigurationCoordinator(path, runtime)
        with pytest.raises(ValueError):
            async with coordinator:
                pytest.fail("Invalid startup input must prevent context entry")
        assert not runtime.revisions
        assert path.read_text() == "invalid"
        with pytest.raises(ConfigurationConflict, match="shutting down"):
            await coordinator.reload()

    asyncio.run(scenario())
