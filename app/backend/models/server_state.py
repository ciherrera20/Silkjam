"""Observed server metadata, never part of desired configuration."""

import logging
from pathlib import Path
from typing import Self

from pydantic import BaseModel, ValidationError

from backend.models.server_listing import UNKNOWN_VERSION, Version
from backend.utils.persistence import atomic_write

logger = logging.getLogger(__name__)


class ServerState(BaseModel):
    version: Version = UNKNOWN_VERSION

    @classmethod
    def load(cls, root: Path) -> Self:
        path = root / "silkjam-state.json"
        try:
            return cls.model_validate_json(path.read_text())
        except FileNotFoundError:
            pass
        except OSError, ValidationError, ValueError:
            logger.warning("Could not read cached server state for %s", root.name, exc_info=True)
        return cls()

    def save(self, root: Path) -> None:
        try:
            atomic_write(root / "silkjam-state.json", self.model_dump_json(indent=2))
        except OSError:
            logger.warning("Could not persist server state for %s", root.name, exc_info=True)
