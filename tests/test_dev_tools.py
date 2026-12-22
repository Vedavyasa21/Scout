"""Git tools: read-only, workspace-confined and honest about missing git."""

from __future__ import annotations

import subprocess
from pathlib import Path

from scout.tools import ToolContext
from scout.tools.dev import git_diff, git_log, git_status


def _ctx(settings) -> ToolContext:
    return ToolContext.from_settings(settings)


def _completed(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_missing_git_is_reported(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.dev.shutil.which", lambda name: None)
    result = git_status({}, _ctx(settings))
    assert not result.ok
    assert "Git is not installed" in (result.error or "")


def test_repository_outside_workspace_is_denied(tmp_path: Path, settings) -> None:
    outside = tmp_path / "outside-repo"
    outside.mkdir()
    result = git_status({"repo": str(outside)}, _ctx(settings))
    assert not result.ok
    assert "outside the approved workspaces" in (result.error or "")


def test_git_status_returns_output(monkeypatch, workspace: Path, settings) -> None:
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return _completed(0, "## main\n M app.py")

    monkeypatch.setattr("scout.tools.dev.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr("scout.tools.dev.subprocess.run", fake_run)
    result = git_status({}, _ctx(settings))
    assert result.ok
    assert "M app.py" in result.data["output"]
    assert seen["argv"][:3] == ["C:/bin/git.exe", "-C", str(workspace)]
    assert seen["argv"][3:] == ["status", "--short", "--branch"]


def test_git_failure_without_output_is_an_error(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.dev.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr(
        "scout.tools.dev.subprocess.run",
        lambda *a, **k: _completed(128, "", "fatal: not a git repository"),
    )
    result = git_status({}, _ctx(settings))
    assert not result.ok
    assert "not a git repository" in (result.error or "")


def test_git_diff_rejects_paths_outside_the_repo(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.dev.shutil.which", lambda name: "C:/bin/git.exe")
    result = git_diff({"path": "../secret.txt"}, _ctx(settings))
    assert not result.ok
    assert "outside the repository" in (result.error or "")


def test_git_log_passes_limit_and_path(monkeypatch, workspace: Path, settings) -> None:
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return _completed(0, "abc123 2026-11-16 Ada  Initial commit")

    monkeypatch.setattr("scout.tools.dev.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr("scout.tools.dev.subprocess.run", fake_run)
    result = git_log({"limit": 3, "path": "src/app.py"}, _ctx(settings))
    assert result.ok
    argv = seen["argv"]
    assert "-n3" in argv
    assert argv[-2:] == ["--", "src/app.py"]
