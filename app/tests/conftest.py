"""Pytest fixtures for pure-ICM local FileCaseStore & CLI testing (zero Django, zero DB)."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def isolated_cases_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "cases"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODA_CASES_ROOT", str(root))
    return root
