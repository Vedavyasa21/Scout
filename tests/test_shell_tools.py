"""run_command: allowlist, argv-only execution and honest exit reporting."""

from __future__ import annotations

import subprocess
from pathlib import Path

from scout.tools import AllowAllApprover, ToolContext
from scout.tools.shell import _clean_env, run_command


def _ctx(settings) -> ToolContext:
    return ToolContext.from_settings(settings, AllowAllApprover())


def _completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_program_outside_allowlist_is_refused(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: f"C:/bin/{name}.exe")
    settings.shell_allowed_commands = ["git"]
    result = run_command({"command": "curl"}, _ctx(settings))
    assert not result.ok
    assert "SCOUT_SHELL_ALLOWED_COMMANDS" in (result.error or "")


def test_paths_are_not_accepted_as_program_names(workspace: Path, settings) -> None:
    result = run_command({"command": "C:/Windows/System32/cmd.exe"}, _ctx(settings))
    assert not result.ok
    assert "not a file path" in (result.error or "")


def test_wildcard_allows_any_installed_program(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: f"C:/bin/{name}.exe")
    monkeypatch.setattr("scout.tools.shell.subprocess.run", lambda *a, **k: _completed())
    settings.shell_allowed_commands = ["*"]
    assert run_command({"command": "anything"}, _ctx(settings)).ok


def test_runs_and_reports_exit_code(monkeypatch, workspace: Path, settings) -> None:
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["shell"] = kwargs.get("shell")
        seen["cwd"] = kwargs.get("cwd")
        return _completed(0, "main\n", "")

    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr("scout.tools.shell.subprocess.run", fake_run)
    result = run_command({"command": "git", "args": ["status", "--short"]}, _ctx(settings))
    assert result.ok
    assert result.data["success"] is True
    assert result.data["exit_code"] == 0
    assert result.data["stdout"] == "main\n"
    assert seen["argv"] == ["C:/bin/git.exe", "status", "--short"]
    assert seen["shell"] is False
    assert Path(seen["cwd"]) == workspace


def test_failed_command_is_still_reported(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr(
        "scout.tools.shell.subprocess.run", lambda *a, **k: _completed(2, "", "boom")
    )
    result = run_command({"command": "git", "args": ["nope"]}, _ctx(settings))
    assert result.ok  # the program ran; its exit status is data
    assert result.data["success"] is False
    assert result.data["exit_code"] == 2
    assert result.data["stderr"] == "boom"


def test_timeout_is_reported(monkeypatch, workspace: Path, settings) -> None:
    def slow(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=1)

    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr("scout.tools.shell.subprocess.run", slow)
    result = run_command({"command": "git"}, _ctx(settings))
    assert not result.ok
    assert "timed out" in (result.error or "")


def test_output_is_capped(monkeypatch, workspace: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: "C:/bin/git.exe")
    monkeypatch.setattr(
        "scout.tools.shell.subprocess.run", lambda *a, **k: _completed(0, "x" * 25_000, "")
    )
    result = run_command({"command": "git"}, _ctx(settings))
    assert result.ok
    assert result.data["truncated"] is True
    assert len(result.data["stdout"]) < 25_000


def test_working_directory_is_confined(
    monkeypatch, tmp_path: Path, workspace: Path, settings
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr("scout.tools.shell.shutil.which", lambda name: "C:/bin/git.exe")
    result = run_command({"command": "git", "cwd": str(outside)}, _ctx(settings))
    assert not result.ok
    assert "outside the approved workspaces" in (result.error or "")


def test_environment_drops_secrets(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("SCOUT_API_KEY", "scout-secret")
    monkeypatch.setenv("HARMLESS_SETTING", "ok")
    env = _clean_env()
    assert "OPENAI_API_KEY" not in env
    assert "SCOUT_API_KEY" not in env
    assert env["HARMLESS_SETTING"] == "ok"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
