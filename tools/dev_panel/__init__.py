"""Development-only API client; never import the production application or orchestrator."""

import sys
from pathlib import Path

# The repository's backend models are importable from app/ without installing Silkjam.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "app"))
