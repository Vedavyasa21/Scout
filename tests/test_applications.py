"""Application allowlisting and launch resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from scout.tools import ToolContext
from scout.tools.applications import (
    AppNotAllowedError,
    AppNotFoundError,
    is_application_installed,
    launch_application,
    list_installed_apps,
    open_file,
    resolve_application,
)


def test_non_allowlisted_app_is_rejected() -> None:
    with pytest.raises(AppNotAllowedError, match="not on the application allowlist"):
        resolve_application("evil.exe", ["notepad"])


def test_allowlist_reports_available_names() -> None:
    with pytest.raises(AppNotAllowedError) as excinfo:
        resolve_application("evil", ["notepad", "calc"])
    assert "notepad" in str(excinfo.value)


def test_absolute_path_must_be_allowlisted(tmp_path: Path) -> None:
    fake = tmp_path / "tool.exe"
    fake.write_text("")
    with pytest.raises(AppNotAllowedError):
        resolve_application(str(fake), ["notepad"])


def test_absolute_allowlisted_path_resolves(tmp_path: Path) -> None:
    fake = tmp_path / "tool.exe"
    fake.write_text("")
    assert resolve_application(str(fake), [str(fake)]) == fake


def test_missing_allowlisted_path_raises(tmp_path: Path) -> None:
    missing = tmp_path / "gone.exe"
    with pytest.raises(AppNotFoundError):
        resolve_application(str(missing), [str(missing)])


def test_launch_of_disallowed_app_is_refused(settings) -> None:
    result = launch_application({"application": "evil"}, ToolContext.from_settings(settings))
    assert not result.ok
    assert "allowlist" in (result.error or "")


def test_default_allowlist_includes_common_browsers() -> None:
    from scout.config import DEFAULT_ALLOWED_APPS

    assert {"msedge", "chrome", "firefox", "brave"} <= set(DEFAULT_ALLOWED_APPS)


def test_browser_allowlist_error_points_to_open_url(settings) -> None:
    settings.allowed_apps = ["notepad"]
    result = launch_application({"application": "msedge"}, ToolContext.from_settings(settings))
    assert not result.ok
    assert "open_url" in (result.error or "")


def test_installed_probe_for_disallowed_app(settings) -> None:
    result = is_application_installed({"application": "evil"}, ToolContext.from_settings(settings))
    assert result.ok
    assert result.data["allowlisted"] is False
    assert result.data["installed"] is None


def test_installed_probe_for_missing_allowlisted_app(settings) -> None:
    settings.allowed_apps = ["definitely-not-installed-xyz"]
    result = is_application_installed(
        {"application": "definitely-not-installed-xyz"},
        ToolContext.from_settings(settings),
    )
    assert result.ok
    assert result.data == {
        "application": "definitely-not-installed-xyz",
        "allowlisted": True,
        "installed": False,
    }


def test_open_file_opens_workspace_document(settings, workspace: Path, monkeypatch) -> None:
    doc = workspace / "notes.txt"
    doc.write_text("hello", encoding="utf-8")
    opened: list[Path] = []
    monkeypatch.setattr("scout.tools.applications._open_with_default_app", opened.append)

    result = open_file({"path": str(doc)}, ToolContext.from_settings(settings))
    assert result.ok
    assert result.data["opened"] is True
    assert opened == [doc.resolve()]


def test_open_file_refuses_executables_and_outside_workspace(
    settings, workspace: Path, tmp_path: Path
) -> None:
    script = workspace / "run.bat"
    script.write_text("@echo hi", encoding="utf-8")
    res_exec = open_file({"path": str(script)}, ToolContext.from_settings(settings))
    assert not res_exec.ok
    assert "executable" in (res_exec.error or "").lower()

    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    res_out = open_file({"path": str(outside)}, ToolContext.from_settings(settings))
    assert not res_out.ok
    assert "outside" in (res_out.error or "").lower()


def test_list_installed_apps_combines_allowlist_and_discovered(settings, monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.tools.desktop.discover_installed_apps",
        lambda query="", limit=60: [
            {"name": "Spotify", "source": "start_menu"},
            {"name": "Windows Terminal", "source": "store_or_start"},
        ],
    )
    result = list_installed_apps({"query": ""}, ToolContext.from_settings(settings))
    assert result.ok
    names = {item["name"] for item in result.data["apps"]}
    assert {"notepad", "Spotify", "Windows Terminal"} <= names


def test_launch_application_resolves_alias_and_points_unknown_to_launch_app(
    settings, monkeypatch, tmp_path: Path
) -> None:
    fake_calc = tmp_path / "calc.exe"
    fake_calc.write_text("")
    launched: list[Path] = []
    monkeypatch.setattr(
        "scout.tools.applications.resolve_application", lambda app, allow: fake_calc
    )
    monkeypatch.setattr("scout.tools.applications._start_detached", launched.append)

    res = launch_application({"application": "calculator"}, ToolContext.from_settings(settings))
    assert res.ok
    assert launched == [fake_calc]
