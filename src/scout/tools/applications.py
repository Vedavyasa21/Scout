"""Launching allowlisted applications and folders."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import psutil

from scout.security import PathAccessError, ensure_existing_directory, ensure_existing_file
from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

# Extensions refused by open_file so it only opens documents/media, never scripts.
_BLOCKED_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".bat",
        ".cmd",
        ".com",
        ".pif",
        ".scr",
        ".msi",
        ".msp",
        ".ps1",
        ".psm1",
        ".psd1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".hta",
        ".reg",
        ".lnk",
    }
)

# Common install locations used when an executable is not on PATH.
_WINDOWS_FALLBACKS: dict[str, tuple[str, ...]] = {
    "notepad": (r"{system32}\notepad.exe",),
    "calc": (r"{system32}\calc.exe",),
    "mspaint": (r"{system32}\mspaint.exe",),
    "explorer": (r"{windows}\explorer.exe",),
    "taskmgr": (r"{system32}\Taskmgr.exe",),
    "control": (r"{system32}\control.exe",),
    "cmd": (r"{system32}\cmd.exe",),
    "powershell": (r"{system32}\WindowsPowerShell\v1.0\powershell.exe",),
    "pwsh": (r"{programfiles}\PowerShell\7\pwsh.exe",),
    "wt": (r"{localappdata}\Microsoft\WindowsApps\wt.exe",),
    "snippingtool": (r"{system32}\SnippingTool.exe",),
    "code": (
        r"{localappdata}\Programs\Microsoft VS Code\Code.exe",
        r"{programfiles}\Microsoft VS Code\Code.exe",
    ),
    "msedge": (
        r"{programfiles_x86}\Microsoft\Edge\Application\msedge.exe",
        r"{programfiles}\Microsoft\Edge\Application\msedge.exe",
    ),
    "chrome": (
        r"{programfiles}\Google\Chrome\Application\chrome.exe",
        r"{programfiles_x86}\Google\Chrome\Application\chrome.exe",
        r"{localappdata}\Google\Chrome\Application\chrome.exe",
    ),
    "firefox": (
        r"{programfiles}\Mozilla Firefox\firefox.exe",
        r"{programfiles_x86}\Mozilla Firefox\firefox.exe",
    ),
    "brave": (
        r"{programfiles}\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"{programfiles_x86}\BraveSoftware\Brave-Browser\Application\brave.exe",
    ),
}

_BROWSER_NAMES = {"msedge", "edge", "chrome", "firefox", "brave", "opera", "vivaldi"}

_APP_ALIASES: dict[str, str] = {
    "calculator": "calc",
    "windows calculator": "calc",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "google chrome": "chrome",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "windows terminal": "wt",
    "terminal": "wt",
    "paint": "mspaint",
    "ms paint": "mspaint",
    "task manager": "taskmgr",
    "file explorer": "explorer",
    "files": "explorer",
    "command prompt": "cmd",
}


class AppNotAllowedError(PermissionError):
    """Raised when an application is not on the allowlist."""


class AppNotFoundError(FileNotFoundError):
    """Raised when an allowlisted application cannot be located."""


def _normalise(name: str) -> str:
    base = Path(name).name.lower()
    return base[:-4] if base.endswith(".exe") else base


def _allowlist_entry(app: str, allowlist: list[str]) -> str:
    key = _normalise(app)
    for entry in allowlist:
        if _normalise(entry) == key:
            return entry
    raise AppNotAllowedError(
        f"'{app}' is not on the application allowlist. "
        f"Allowed: {', '.join(sorted(_normalise(e) for e in allowlist))}"
    )


def resolve_application(app: str, allowlist: list[str]) -> Path:
    """Resolve an allowlisted app name to an existing executable path."""
    entry = _allowlist_entry(app, allowlist)

    candidate = Path(entry).expanduser()
    if candidate.is_absolute():
        if candidate.exists():
            return candidate
        raise AppNotFoundError(f"Allowlisted application path does not exist: {candidate}")

    found = shutil.which(entry) or shutil.which(f"{entry}.exe")
    if found:
        return Path(found)

    if sys.platform == "win32":
        windows_root = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
        variables = {
            "system32": str(windows_root / "System32"),
            "windows": str(windows_root),
            "programfiles": os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            "programfiles_x86": os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            "localappdata": os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")),
        }
        for template in _WINDOWS_FALLBACKS.get(_normalise(entry), ()):
            path = Path(template.format(**variables))
            if path.exists():
                return path

    raise AppNotFoundError(f"Could not locate allowlisted application '{entry}' on this system")


def _start_detached(path: Path) -> None:
    """Launch an app without a shell and without blocking Scout."""
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606 - resolved allowlisted path only
        return
    subprocess.Popen(  # noqa: S603 - argument array, resolved allowlisted path, no shell
        [str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        shell=False,
    )


def launch_application(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    app = args["application"]
    lookup = _APP_ALIASES.get(_normalise(app), app)
    try:
        path = resolve_application(lookup, ctx.settings.allowed_apps)
        _start_detached(path)
    except AppNotAllowedError as exc:
        message = str(exc)
        if _normalise(app) in _BROWSER_NAMES:
            message += " To open a website, call open_url with the full URL instead."
        else:
            message += " Use launch_app(name=...) for other installed Windows or Store apps."
        return ToolResult(ok=False, error=message)
    except AppNotFoundError as exc:
        return ToolResult(ok=False, error=str(exc))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Launch failed: {exc}")

    return ToolResult(
        ok=True,
        data={
            "application": app,
            "resolved_path": str(path),
            "launched": True,
            "note": "The OS accepted the launch request; Scout cannot confirm window state.",
        },
    )


def is_application_installed(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    app = args["application"]
    allowlist = ctx.settings.allowed_apps
    if _normalise(app) not in {_normalise(entry) for entry in allowlist}:
        return ToolResult(
            ok=True,
            data={
                "application": app,
                "allowlisted": False,
                "installed": None,
                "note": "Not on the allowlist; installation was not probed.",
            },
        )
    try:
        path = resolve_application(app, allowlist)
    except (AppNotAllowedError, AppNotFoundError):
        return ToolResult(
            ok=True, data={"application": app, "allowlisted": True, "installed": False}
        )
    return ToolResult(
        ok=True,
        data={
            "application": app,
            "allowlisted": True,
            "installed": True,
            "resolved_path": str(path),
        },
    )


def list_running_applications(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    try:
        counts: dict[str, int] = {}
        total = 0
        for proc in psutil.process_iter(["name"]):
            name = proc.info.get("name") or "unknown"
            counts[name] = counts.get(name, 0) + 1
            total += 1
    except Exception as exc:
        return ToolResult(ok=False, error=f"Could not list running applications: {exc}")

    top = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:60]
    return ToolResult(
        ok=True,
        data={
            "total_processes": total,
            "applications": [{"name": name, "processes": count} for name, count in top],
        },
    )


def _open_with_default_app(path: Path) -> None:
    """Open a file or folder with the OS default handler without a shell."""
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606 - validated workspace path only
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    resolved = shutil.which(opener)
    if resolved is None:
        raise OSError(f"System opener '{opener}' is not available.")
    subprocess.Popen(  # noqa: S603 - argument array, validated path, no shell
        [resolved, str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        shell=False,
    )


def open_folder(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        folder = ensure_existing_directory(args["path"], list(ctx.workspaces))
        _open_with_default_app(folder)
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    except (FileNotFoundError, NotADirectoryError) as exc:
        return ToolResult(ok=False, error=str(exc))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not open folder: {exc}")

    return ToolResult(
        ok=True,
        data={"path": str(folder), "opened": True},
    )


def open_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Open a document, image or media file inside a workspace with its default app."""
    try:
        file_path = ensure_existing_file(args["path"], list(ctx.workspaces))
    except PathAccessError as exc:
        return ToolResult(ok=False, error=str(exc))
    except (FileNotFoundError, IsADirectoryError) as exc:
        return ToolResult(ok=False, error=str(exc))

    suffix = file_path.suffix.lower()
    if suffix in _BLOCKED_FILE_EXTENSIONS:
        return ToolResult(
            ok=False,
            error=(
                f"Refused to open '{file_path.name}': executable and script files "
                f"({suffix}) cannot be opened directly with open_file."
            ),
        )

    try:
        _open_with_default_app(file_path)
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not open file: {exc}")

    return ToolResult(
        ok=True,
        data={"path": str(file_path), "opened": True},
    )


def list_installed_apps(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """List installed applications from the allowlist, Start Menu and Store apps."""
    query = str(args.get("query") or "").strip().lower()
    limit = int(args.get("limit") or 60)
    seen: dict[str, dict[str, str]] = {}

    for entry in ctx.settings.allowed_apps:
        name = _normalise(entry)
        if query and query not in name:
            continue
        seen.setdefault(name, {"name": entry, "source": "allowlist"})

    from scout.tools.desktop import discover_installed_apps

    for item in discover_installed_apps(query=query, limit=limit * 2):
        key = item["name"].strip().lower()
        if key not in seen:
            seen[key] = item

    apps = sorted(seen.values(), key=lambda row: row["name"].lower())
    truncated = len(apps) > limit
    return ToolResult(
        ok=True,
        data={
            "apps": apps[:limit],
            "count": len(apps[:limit]),
            "total_found": len(apps),
            "truncated": truncated,
        },
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="launch_application",
            description=(
                "Launch a built-in allowlisted app ('notepad', 'calc', 'code', 'chrome', "
                "'msedge', etc.). For ANY other installed desktop or Store app (Spotify, "
                "Discord, Word, WhatsApp, Steam, etc.), use launch_app instead. For "
                "websites, use open_url."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "application": {
                        "type": "string",
                        "description": "Allowlisted application name or executable path.",
                        "minLength": 1,
                        "maxLength": 260,
                    },
                },
                "required": ["application"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=launch_application,
            tags=("applications",),
        )
    )
    registry.register(
        Tool(
            name="is_application_installed",
            description="Check whether an allowlisted application is installed and where it lives.",
            parameters={
                "type": "object",
                "properties": {
                    "application": {"type": "string", "minLength": 1, "maxLength": 260},
                },
                "required": ["application"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=is_application_installed,
            tags=("applications",),
        )
    )
    registry.register(
        Tool(
            name="list_running_applications",
            description="List running application process names with process counts.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            permission=PermissionLevel.READ,
            handler=list_running_applications,
            tags=("applications",),
        )
    )
    registry.register(
        Tool(
            name="open_folder",
            description="Open an approved workspace folder in the system file manager.",
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Directory to open. Must be inside an approved workspace.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=open_folder,
            tags=("applications",),
        )
    )
    registry.register(
        Tool(
            name="open_file",
            description=(
                "Open a document, image, PDF or media file inside an approved workspace "
                "using its default application. Refuses executables and scripts."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File path to open. Must be inside an approved workspace.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=open_file,
            tags=("applications",),
        )
    )
    registry.register(
        Tool(
            name="list_installed_apps",
            description=(
                "List installed applications on this computer (Start Menu shortcuts, "
                "Windows Store apps, and allowlisted tools), optionally filtered by name."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "maxLength": 80,
                        "description": "Optional name filter, e.g. 'office' or 'chrome'.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 120,
                        "description": "Maximum entries to return (default 60).",
                    },
                },
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=list_installed_apps,
            tags=("applications",),
        )
    )
