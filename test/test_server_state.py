from pathlib import Path
from unittest.mock import patch

from backend.models import UNKNOWN_VERSION, ServerListing, Version
from backend.models.server_state import ServerState
from backend.utils.persistence import atomic_write


def test_version_is_not_configuration() -> None:
    listing = ServerListing.model_validate(
        {"enabled": True, "version": {"name": "old", "protocol": 1}}
    )
    assert "version" not in ServerListing.model_fields
    assert "version" not in listing.model_dump()


def test_state_round_trip(tmp_path: Path) -> None:
    state = ServerState.load(tmp_path)
    assert state.version == UNKNOWN_VERSION
    assert not (tmp_path / "silkjam-state.json").exists()
    state.version = Version(name="new", protocol=2)
    state.save(tmp_path)
    assert ServerState.load(tmp_path).version == state.version


def test_missing_and_corrupt_state_are_tolerated(tmp_path: Path) -> None:
    assert ServerState.load(tmp_path).version == UNKNOWN_VERSION
    (tmp_path / "silkjam-state.json").write_text("broken")
    assert ServerState.load(tmp_path).version == UNKNOWN_VERSION


def test_state_write_failure_is_nonfatal(tmp_path: Path) -> None:
    with patch("backend.models.server_state.atomic_write", side_effect=OSError("disk full")):
        ServerState().save(tmp_path)


def test_failed_replacement_preserves_file(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_text("original")
    with patch.object(Path, "replace", side_effect=OSError("failed")):
        try:
            atomic_write(path, "replacement")
        except OSError:
            pass
    assert path.read_text() == "original"
    assert list(tmp_path.iterdir()) == [path]
