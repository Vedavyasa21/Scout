"""Shared fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest

from scout import config
from scout.config import Settings
from scout.providers import groq
from scout.tools import desktop


@pytest.fixture(autouse=True)
def _own_user_folders(tmp_path_factory, monkeypatch) -> None:
    """Never touch the real Scout folder: a test run once switched the user's Scout on."""
    root = tmp_path_factory.mktemp("user")
    for name in ("user_data_path", "user_log_path", "user_config_path"):
        monkeypatch.setattr(config, name, lambda *_a, _dir=root / name, **_k: _dir)
    monkeypatch.setattr(desktop, "_START_APPS_FILE", root / "start_apps.json")


@pytest.fixture(autouse=True)
def _no_remembered_rate_limits() -> None:
    groq._LIMITED_UNTIL.clear()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


@pytest.fixture
def settings(workspace: Path, tmp_path: Path) -> Settings:
    return Settings(
        api_key="test-key-not-real",
        workspaces=[workspace],
        allowed_apps=["notepad", "calc"],
        log_file=tmp_path / "scout-test.log",
        audit_file=tmp_path / "audit.jsonl",
        memory_file=tmp_path / "memory.db",
        skills_dir=tmp_path / "skills",
        max_tool_steps=4,
        full_access=False,
    )
