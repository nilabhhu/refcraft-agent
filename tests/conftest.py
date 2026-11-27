"""Pytest isolation fixtures preventing tests from mutating real repo cache/ or outputs/."""

from __future__ import annotations

from pathlib import Path

import pytest

from refcraft.config import settings


@pytest.fixture(autouse=True)
def _isolate_cache_and_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect CACHE_DIR and OUTPUT_DIR into pytest's temporary directory for every test."""
    test_cache = tmp_path / "_pytest_cache"
    test_outputs = tmp_path / "_pytest_outputs"
    monkeypatch.setattr(settings, "CACHE_DIR", test_cache)
    monkeypatch.setattr(settings, "OUTPUT_DIR", test_outputs)
    monkeypatch.setenv("CACHE_DIR", str(test_cache))
    monkeypatch.setenv("OUTPUT_DIR", str(test_outputs))
