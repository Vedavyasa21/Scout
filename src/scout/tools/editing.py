"""Workspace-confined write, edit, move and delete tools.

Writes are the first half of the JARVIS-style tool set Scout was missing. They
follow the same rule as every other tool: model-supplied paths are resolved
(symlinks and `..` included), confined to an approved workspace, and authorized
by the central policy gate. Delete is HIGH_RISK, always asks first, and goes to
the Recycle Bin on Windows.
"""

from __future__ import annotations

import ctypes
import os
import shutil
from pathlib import Path
from typing import Any

from scout.security import PathAccessError, ensure_within_workspaces
from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

MAX_WRITE_CHARS = 2_000_000
MAX_DELETE_ENTRIES = 20_000

# Paths that hold credentials or tool internals stay refused even inside a
# workspace. `.env.example` and friends are fine; the exact `.env` is not.
BLOCKED_PARTS = frozenset(
    {".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker"}
)
BLOCKED_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".pgpass",
        ".npmrc",
        ".pypirc",
        "credentials",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
        "memory.db",
        "audit.jsonl",
    }
)


def _default_root(ctx: ToolContext) -> Path:
    if not ctx.workspaces:
        raise PathAccessError("No workspaces are configured.")
    return ctx.workspaces[0]


def _resolve(path: str, ctx: ToolContext) -> Path:
    """Resolve a model-supplied path and confine it to the workspaces."""
    return ensure_within_workspaces(Path(path), list(ctx.workspaces))


def _refuse_sensitive(path: Path) -> str | None:
    for part in path.parts:
        lowered = part.lower()
        if lowered in BLOCKED_PARTS or lowered in BLOCKED_NAMES:
            return (
                f"Refusing to change '{path}': '{part}' holds credentials or tool "
                "internals, which Scout never writes to."
            )
    if path.name.lower().startswith(("id_rsa", "id_ed25519")):
        return f"Refusing to change '{path}': it looks like a private key."
    return None


def _check_content(content: str) -> str | None:
    if len(content) > MAX_WRITE_CHARS:
        return (
            f"Content is {len(content):,} characters; the limit is "
            f"{MAX_WRITE_CHARS:,}. Split the write into smaller files."
        )
    if "\x00" in content:
        return "Content contains a NUL byte; Scout writes text files only."
    return None


def _line_ending(data: bytes) -> str:
    return "\r\n" if b"\r\n" in data else "\n"


def _write_text(path: Path, content: str, newline: str = "\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline=newline) as handle:
        handle.write(content)


def write_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        path = _resolve(args["path"], ctx)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    refusal = _refuse_sensitive(path)
    if refusal:
        return ToolResult(ok=False, error=refusal)
    content = str(args["content"])
    problem = _check_content(content)
    if problem:
        return ToolResult(ok=False, error=problem)

    overwrite = bool(args.get("overwrite", False))
    if path.exists() and path.is_dir():
        return ToolResult(ok=False, error=f"'{path}' is a directory, not a file.")
    if path.exists() and not overwrite:
        return ToolResult(
            ok=False,
            error=(
                f"'{path}' already exists. Set overwrite=true to replace it, or use "
                "edit_file for a targeted change."
            ),
        )
    existed = path.exists()
    try:
        _write_text(path, content)
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not write '{path}': {exc}")
    return ToolResult(
        ok=True,
        data={
            "path": str(path),
            "bytes": len(content.encode("utf-8")),
            "created": not existed,
            "overwritten": existed,
        },
    )


def edit_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        path = _resolve(args["path"], ctx)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    refusal = _refuse_sensitive(path)
    if refusal:
        return ToolResult(ok=False, error=refusal)
    if not path.exists():
        return ToolResult(ok=False, error=f"File does not exist: {path}")
    if not path.is_file():
        return ToolResult(ok=False, error=f"Not a file: {path}")

    # Compare with plain newlines; the file keeps its own Windows or Unix line endings.
    old_text = str(args["old_text"]).replace("\r\n", "\n")
    new_text = str(args.get("new_text", "")).replace("\r\n", "\n")
    replace_all = bool(args.get("replace_all", False))
    try:
        raw = path.read_bytes()
        current = raw.decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError) as exc:
        return ToolResult(ok=False, error=f"Could not read '{path}' as UTF-8 text: {exc}")

    occurrences = current.count(old_text)
    if occurrences == 0:
        return ToolResult(
            ok=False,
            error=(
                "old_text was not found verbatim. Read the file again and copy the "
                "exact text (including indentation) you want to replace."
            ),
        )
    if occurrences > 1 and not replace_all:
        return ToolResult(
            ok=False,
            error=(
                f"old_text appears {occurrences} times. Include more surrounding text "
                "to make it unique, or set replace_all=true."
            ),
        )
    replaced = occurrences if replace_all else 1
    updated = current.replace(old_text, new_text, -1 if replace_all else 1)
    problem = _check_content(updated)
    if problem:
        return ToolResult(ok=False, error=problem)
    try:
        _write_text(path, updated, _line_ending(raw))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not write '{path}': {exc}")
    return ToolResult(
        ok=True,
        data={"path": str(path), "replacements": replaced, "bytes": path.stat().st_size},
    )


def append_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        path = _resolve(args["path"], ctx)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    refusal = _refuse_sensitive(path)
    if refusal:
        return ToolResult(ok=False, error=refusal)
    content = str(args["content"])
    problem = _check_content(content)
    if problem:
        return ToolResult(ok=False, error=problem)
    if path.exists() and not path.is_file():
        return ToolResult(ok=False, error=f"Not a file: {path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        newline = _line_ending(path.read_bytes()) if path.exists() else "\n"
        with path.open("a", encoding="utf-8", newline=newline) as handle:
            handle.write(content.replace("\r\n", "\n"))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not append to '{path}': {exc}")
    return ToolResult(
        ok=True,
        data={"path": str(path), "appended_chars": len(content), "bytes": path.stat().st_size},
    )


def create_directory(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        path = _resolve(args["path"], ctx)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    refusal = _refuse_sensitive(path)
    if refusal:
        return ToolResult(ok=False, error=refusal)
    if path.exists():
        return ToolResult(
            ok=path.is_dir(),
            data={"path": str(path), "created": False},
            error=None if path.is_dir() else f"'{path}' exists and is not a directory.",
        )
    try:
        path.mkdir(parents=True)
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not create '{path}': {exc}")
    return ToolResult(ok=True, data={"path": str(path), "created": True})


def move_path(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        source = _resolve(args["source"], ctx)
        destination = _resolve(args["destination"], ctx)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    for path in (source, destination):
        refusal = _refuse_sensitive(path)
        if refusal:
            return ToolResult(ok=False, error=refusal)
    if not source.exists():
        return ToolResult(ok=False, error=f"Source does not exist: {source}")
    if destination.is_dir() and source != destination:  # "move it to Documents" means into it
        destination = destination / source.name
    if source == destination:
        return ToolResult(ok=False, error="Source and destination are the same path.")
    if destination.exists() and not bool(args.get("overwrite", False)):
        return ToolResult(
            ok=False,
            error=f"Destination already exists: {destination}. Set overwrite=true to replace it.",
        )
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not move '{source}': {exc}")
    return ToolResult(ok=True, data={"source": str(source), "destination": str(destination)})


def _recycle(path: Path) -> None:
    """Move to the Windows Recycle Bin; OSError when Windows did not do it."""

    class FileOp(ctypes.Structure):  # SHFILEOPSTRUCTW
        _fields_ = [
            ("hwnd", ctypes.c_void_p),
            ("func", ctypes.c_uint),
            ("source", ctypes.c_wchar_p),
            ("target", ctypes.c_wchar_p),
            ("flags", ctypes.c_ushort),
            ("aborted", ctypes.c_int),
            ("mappings", ctypes.c_void_p),
            ("title", ctypes.c_wchar_p),
        ]

    # FO_DELETE; silent, no confirmation, allow undo, no error box, and
    # FOF_WANTNUKEWARNING: Windows asks before deleting what the bin cannot hold.
    op = FileOp(func=3, source=f"{path}\0", flags=0x4 | 0x10 | 0x40 | 0x400 | 0x4000)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code or op.aborted or path.exists():
        raise OSError(f"Windows could not move it to the Recycle Bin (code {code})")


def delete_path(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        path = _resolve(args["path"], ctx)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    refusal = _refuse_sensitive(path)
    if refusal:
        return ToolResult(ok=False, error=refusal)
    if not path.exists():
        return ToolResult(ok=False, error=f"Path does not exist: {path}")
    resolved_workspaces = {os.path.normcase(str(Path(os.path.abspath(w)))) for w in ctx.workspaces}
    if os.path.normcase(str(path)) in resolved_workspaces:
        return ToolResult(ok=False, error="Refusing to delete a workspace root.")

    if path.is_dir():
        recursive = bool(args.get("recursive", False))
        try:
            entries = sum(1 for _ in path.rglob("*"))
        except OSError as exc:
            return ToolResult(ok=False, error=f"Could not inspect '{path}': {exc}")
        if entries and not recursive:
            return ToolResult(
                ok=False,
                error=(
                    f"'{path}' is not empty ({entries} entries). Set recursive=true to "
                    "delete it and everything inside."
                ),
            )
        if entries > MAX_DELETE_ENTRIES:
            return ToolResult(
                ok=False,
                error=(
                    f"'{path}' contains {entries:,} entries, above the "
                    f"{MAX_DELETE_ENTRIES:,} limit. Delete it deliberately outside Scout."
                ),
            )
    kind = "directory" if path.is_dir() else "file"
    recycled = os.name == "nt"
    try:
        if recycled:
            _recycle(path)
        elif kind == "directory":
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not delete '{path}': {exc}")
    return ToolResult(ok=True, data={"path": str(path), "type": kind, "recycle_bin": recycled})


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="write_file",
            description=(
                "Create a UTF-8 text file inside an approved workspace, or replace "
                "one with overwrite=true. Parent folders are created as needed. "
                "Credentials paths (.env, .ssh, .git, keys) are refused."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "content": {"type": "string"},
                    "overwrite": {
                        "type": "boolean",
                        "description": "Replace an existing file (default false).",
                    },
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.WRITE,
            handler=write_file,
            requires_confirmation=True,
            tags=("filesystem", "editor"),
        )
    )
    registry.register(
        Tool(
            name="edit_file",
            description=(
                "Replace an exact block of text in a file. old_text must match "
                "verbatim; when it occurs more than once set replace_all=true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "old_text": {"type": "string", "minLength": 1, "maxLength": MAX_WRITE_CHARS},
                    "new_text": {"type": "string", "maxLength": MAX_WRITE_CHARS},
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace every occurrence (default false).",
                    },
                },
                "required": ["path", "old_text"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.WRITE,
            handler=edit_file,
            requires_confirmation=True,
            tags=("filesystem", "editor"),
        )
    )
    registry.register(
        Tool(
            name="append_file",
            description="Append UTF-8 text to a file, creating it when missing.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.WRITE,
            handler=append_file,
            requires_confirmation=True,
            tags=("filesystem", "editor"),
        )
    )
    registry.register(
        Tool(
            name="create_directory",
            description="Create a folder (and missing parents) inside a workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.WRITE,
            handler=create_directory,
            requires_confirmation=True,
            tags=("filesystem",),
        )
    )
    registry.register(
        Tool(
            name="move_path",
            description=(
                "Move or rename a file or folder inside the workspaces. Existing "
                "destinations are refused unless overwrite=true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "source": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "destination": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "overwrite": {"type": "boolean"},
                },
                "required": ["source", "destination"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.EXECUTE,
            handler=move_path,
            requires_confirmation=True,
            tags=("filesystem",),
        )
    )
    registry.register(
        Tool(
            name="delete_path",
            description=(
                "Delete a file or folder inside a workspace. Non-empty folders "
                "need recursive=true. Always asks first. On Windows it goes to the Recycle Bin."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "recursive": {
                        "type": "boolean",
                        "description": "Delete a non-empty folder and its contents.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.HIGH_RISK,
            handler=delete_path,
            requires_confirmation=True,
            tags=("filesystem",),
        )
    )
