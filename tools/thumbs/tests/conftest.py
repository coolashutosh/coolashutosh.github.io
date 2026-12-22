"""Shared fixtures: one Takeout-shaped restic backup per test session."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fixture import build_fixture


@pytest.fixture(scope="session")
def fixture_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The built fixture; reuses ``$TAKEOUT_FIXTURE`` when it points at an existing one."""
    existing = os.environ.get("TAKEOUT_FIXTURE")
    if existing and (Path(existing) / "fixture.json").is_file():
        return Path(existing)
    out = tmp_path_factory.mktemp("fixture") / "out"
    build_fixture(out)
    return out


@pytest.fixture(scope="session")
def fixture_info(fixture_dir: Path) -> dict[str, Any]:
    info: dict[str, Any] = json.loads((fixture_dir / "fixture.json").read_text())
    return info
