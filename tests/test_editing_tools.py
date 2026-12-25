"""Write/edit tools: workspace confinement, exact edits and delete guardrails."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from scout.security.permissions import PermissionLevel
from scout.tools import AllowAllApprover, ToolContext, build_registry
from scout.tools.editing import (
    append_file,
    create_directory,
    delete_path,
    edit_file,
    move_path,
    write_file,
)


@pytest.fixture(autouse=True)
def recycled(monkeypatch) -> list[Path]:
    """Keep test files out of the real Recycle Bin."""
    from scout.tools import editing

    paths: list[Path] = []

    def fake(path: Path) -> None:
        paths.append(path)
        shutil.rmtree(path) if path.is_dir() else path.unlink()

    monkeypatch.setattr(editing, "_recycle", fake)
    return paths


def _ctx(settings) -> ToolContext:
    return ToolContext.from_settings(settings, AllowAllApprover())


def test_write_creates_file_and_parents(workspace: Path, settings) -> None:
    target = workspace / "notes" / "todo.md"
    result = write_file({"path": str(target), "content": "buy milk\n"}, _ctx(settings))
    assert result.ok
    assert target.read_text(encoding="utf-8") == "buy milk\n"
    assert result.data["created"] is True


def test_write_uses_lf_endings(workspace: Path, settings) -> None:
    target = workspace / "code.py"
    write_file({"path": str(target), "content": "a\nb\n"}, _ctx(settings))
    assert target.read_bytes() == b"a\nb\n"


def test_write_refuses_overwrite_without_flag(workspace: Path, settings) -> None:
    target = workspace / "keep.txt"
    target.write_text("original")
    result = write_file({"path": str(target), "content": "new"}, _ctx(settings))
    assert not result.ok
    assert "already exists" in (result.error or "")
    assert target.read_text() == "original"


def test_write_overwrites_when_asked(workspace: Path, settings) -> None:
    target = workspace / "keep.txt"
    target.write_text("original")
    result = write_file({"path": str(target), "content": "new", "overwrite": True}, _ctx(settings))
    assert result.ok
    assert target.read_text() == "new"


def test_write_outside_workspace_is_denied(tmp_path: Path, settings) -> None:
    outside = tmp_path / "outside.txt"
    result = write_file({"path": str(outside), "content": "x"}, _ctx(settings))
    assert not result.ok
    assert "outside the approved workspaces" in (result.error or "")
    assert not outside.exists()


@pytest.mark.parametrize("name", [".env", "id_rsa", ".netrc"])
def test_write_refuses_credential_paths(workspace: Path, settings, name: str) -> None:
    result = write_file({"path": str(workspace / name), "content": "x"}, _ctx(settings))
    assert not result.ok
    assert "Refusing" in (result.error or "")


def test_write_refuses_directory(workspace: Path, settings) -> None:
    result = write_file({"path": str(workspace), "content": "x"}, _ctx(settings))
    assert not result.ok
    assert "directory" in (result.error or "")


def test_edit_replaces_one_occurrence(workspace: Path, settings) -> None:
    target = workspace / "app.py"
    target.write_text("value = 1\nprint(value)\n")
    result = edit_file(
        {"path": str(target), "old_text": "value = 1", "new_text": "value = 2"},
        _ctx(settings),
    )
    assert result.ok
    assert result.data["replacements"] == 1
    assert target.read_text() == "value = 2\nprint(value)\n"


def test_edit_requires_unique_text(workspace: Path, settings) -> None:
    target = workspace / "app.py"
    target.write_text("x = 1\nx = 1\n")
    result = edit_file(
        {"path": str(target), "old_text": "x = 1", "new_text": "x = 2"}, _ctx(settings)
    )
    assert not result.ok
    assert "appears 2 times" in (result.error or "")


def test_edit_replace_all(workspace: Path, settings) -> None:
    target = workspace / "app.py"
    target.write_text("x = 1\nx = 1\n")
    result = edit_file(
        {
            "path": str(target),
            "old_text": "x = 1",
            "new_text": "x = 2",
            "replace_all": True,
        },
        _ctx(settings),
    )
    assert result.ok
    assert result.data["replacements"] == 2
    assert target.read_text() == "x = 2\nx = 2\n"


def test_edit_reports_missing_text(workspace: Path, settings) -> None:
    target = workspace / "app.py"
    target.write_text("value = 1\n")
    result = edit_file({"path": str(target), "old_text": "nope", "new_text": "x"}, _ctx(settings))
    assert not result.ok
    assert "not found verbatim" in (result.error or "")


def test_edit_missing_file(workspace: Path, settings) -> None:
    result = edit_file(
        {"path": str(workspace / "ghost.py"), "old_text": "a", "new_text": "b"}, _ctx(settings)
    )
    assert not result.ok
    assert "does not exist" in (result.error or "")


def test_append_creates_and_appends(workspace: Path, settings) -> None:
    target = workspace / "log.txt"
    assert append_file({"path": str(target), "content": "one\n"}, _ctx(settings)).ok
    assert append_file({"path": str(target), "content": "two\n"}, _ctx(settings)).ok
    assert target.read_text() == "one\ntwo\n"


def test_create_directory(workspace: Path, settings) -> None:
    target = workspace / "a" / "b"
    result = create_directory({"path": str(target)}, _ctx(settings))
    assert result.ok
    assert target.is_dir()
    again = create_directory({"path": str(target)}, _ctx(settings))
    assert again.ok
    assert again.data["created"] is False


def test_move_path(workspace: Path, settings) -> None:
    source = workspace / "old.txt"
    source.write_text("x")
    destination = workspace / "nested" / "new.txt"
    result = move_path({"source": str(source), "destination": str(destination)}, _ctx(settings))
    assert result.ok
    assert not source.exists()
    assert destination.read_text() == "x"


def test_delete_file(workspace: Path, settings, recycled) -> None:
    target = workspace / "gone.txt"
    target.write_text("x")
    result = delete_path({"path": str(target)}, _ctx(settings))
    assert result.ok
    assert not target.exists()
    assert recycled == ([target] if os.name == "nt" else [])


@pytest.mark.skipif(os.name != "nt", reason="Windows Recycle Bin")
def test_a_failed_recycle_never_deletes_for_good(workspace: Path, settings, monkeypatch) -> None:
    from scout.tools import editing

    def refuse(_path: Path) -> None:
        raise OSError("bin unavailable")

    monkeypatch.setattr(editing, "_recycle", refuse)
    target = workspace / "keep.txt"
    target.write_text("x")
    assert not delete_path({"path": str(target)}, _ctx(settings)).ok
    assert target.exists()


def test_delete_non_empty_directory_needs_recursive(workspace: Path, settings) -> None:
    target = workspace / "tree"
    target.mkdir()
    (target / "child.txt").write_text("x")
    refused = delete_path({"path": str(target)}, _ctx(settings))
    assert not refused.ok
    assert "recursive" in (refused.error or "")
    assert delete_path({"path": str(target), "recursive": True}, _ctx(settings)).ok
    assert not target.exists()


def test_delete_workspace_root_is_refused(workspace: Path, settings) -> None:
    result = delete_path({"path": str(workspace), "recursive": True}, _ctx(settings))
    assert not result.ok
    assert "workspace root" in (result.error or "")
    assert workspace.is_dir()


def test_delete_has_high_risk_permission() -> None:
    tool = build_registry().get("delete_path")
    assert tool.permission is PermissionLevel.HIGH_RISK
    assert tool.requires_confirmation is True


def test_windows_line_endings_survive_edits(settings, workspace) -> None:
    context = ToolContext.from_settings(settings, AllowAllApprover())
    registry = build_registry()
    script = workspace / "run.bat"
    script.write_bytes(b"@echo off\r\necho one\r\necho two\r\n")

    edited = registry.execute(
        "edit_file",
        {"path": str(script), "old_text": "one\r\necho two", "new_text": "1\necho 2"},
        context,
    )
    added = registry.execute("append_file", {"path": str(script), "content": "pause\n"}, context)

    assert edited.ok and added.ok
    assert script.read_bytes() == b"@echo off\r\necho 1\r\necho 2\r\npause\r\n"


def test_moving_to_a_folder_puts_the_file_inside(settings, workspace) -> None:
    context = ToolContext.from_settings(settings, AllowAllApprover())
    (workspace / "Docs").mkdir()
    for text in ("first", "second"):
        (workspace / "a.txt").write_text(text)
        arguments = {"source": str(workspace / "a.txt"), "destination": str(workspace / "Docs")}
        result = build_registry().execute("move_path", arguments, context)
        assert result.ok is (text == "first")  # never replaces a file unasked

    assert (workspace / "Docs" / "a.txt").read_text() == "first"
