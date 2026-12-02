"""Pytest configuration for video processor tests."""

import sys
from pathlib import Path

# Tests import modules by their src/-relative names, like the services do.
src_path = Path(__file__).parent.parent / "src"
sys.path.insert(0, str(src_path))
