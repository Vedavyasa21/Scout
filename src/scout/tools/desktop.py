"""Desktop control tools: windows, keyboard, mouse, apps, volume, screenshots.

These tools can act outside the filesystem sandbox, so they are gated by the
approval policy: anything that injects input or changes the machine requires an
explicit user confirmation. Imports are lazy so a missing GUI dependency only
disables this module instead of breaking the whole CLI.
"""

from __future__ import annotations

import contextlib
import ctypes
import difflib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

from platformdirs import user_cache_path

from scout import volume
from scout.perception import (
    PerceptionError,
    active_window_info,
    capture_screen,
    crop_region,
    ocr_image,
    prune_screenshots,
    save_screenshot,
    sensitive_title,
)
from scout.security.egress import EgressDeniedError, EgressPolicy
from scout.security.net import UnsafeUrlError, fetch_url
from scout.tools.base import (
    PermissionLevel,
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
    ToolResult,
)


def _gui() -> Any:
    try:
        import pyautogui
    except Exception as exc:  # pragma: no cover - depends on host install
        raise ToolError("Desktop control is not installed. Run: pip install pyautogui") from exc
    pyautogui.FAILSAFE = True  # slam the pointer into a corner to abort
    pyautogui.PAUSE = 0.05
    return pyautogui


def _windows() -> Any:
    try:
        import pygetwindow as gw
    except Exception as exc:  # pragma: no cover - depends on host install
        raise ToolError("Window control is not installed. Run: pip install pygetwindow") from exc
    return gw


def _ok(data: Any) -> ToolResult:
    return ToolResult(ok=True, data=data)


def _fail(message: str) -> ToolResult:
    return ToolResult(ok=False, error=message)


def _title(window: Any) -> str:
    return (getattr(window, "title", "") or "").strip()


def _window_process_name(window: Any, pid_cache: dict[int, str] | None = None) -> str:
    """Return executable name (e.g. 'chrome.exe') for a pygetwindow Window, if known."""
    explicit = getattr(window, "process", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if os.name != "nt":
        return ""
    hwnd = getattr(window, "_hWnd", None)
    if not hwnd:
        return ""
    try:
        from ctypes import wintypes

        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))  # type: ignore[attr-defined]
        pid_int = int(pid.value)
        if not pid_int:
            return ""
        if pid_cache is not None and pid_int in pid_cache:
            return pid_cache[pid_int]
        import psutil

        name = psutil.Process(pid_int).name()
        if pid_cache is not None:
            pid_cache[pid_int] = name
        return name
    except Exception:
        return ""


_WINDOW_PROCESS_ALIASES: dict[str, tuple[str, ...]] = {
    "vs code": ("code", "visual studio code"),
    "vscode": ("code", "visual studio code"),
    "edge": ("msedge", "microsoft edge"),
    "chrome": ("chrome", "google chrome"),
    "calculator": ("calculatorapp", "calc"),
    "calc": ("calculatorapp", "calc"),
    "file explorer": ("explorer",),
    "files": ("explorer",),
    "terminal": ("windowsterminal", "wt"),
    "paint": ("mspaint",),
    "task manager": ("taskmgr",),
    "word": ("winword",),
    "excel": ("excel",),
    "powerpoint": ("powerpnt",),
}


def _find_window(gw: Any, title: str | None) -> Any:
    if not title:
        active = gw.getActiveWindow()
        if active is None:
            raise ToolError("No active window found.")
        return active
    needle = title.strip().lower()
    all_windows = list(gw.getAllWindows())
    matches = [w for w in all_windows if needle in _title(w).lower()]
    if not matches:
        # Fall back to matching the window's process name (e.g. 'spotify' or 'explorer').
        pid_cache: dict[int, str] = {}
        terms = _WINDOW_PROCESS_ALIASES.get(needle, (needle,))
        proc_matches = []
        for w in all_windows:
            if not _title(w):
                continue
            proc = _window_process_name(w, pid_cache).lower()
            stem = proc[:-4] if proc.endswith(".exe") else proc
            if stem and any(term in stem or stem in term for term in terms):
                proc_matches.append(w)
        matches = proc_matches
    if not matches:
        raise ToolError(f"No visible window title contains '{title}'.")
    exact = [w for w in matches if _title(w).lower() == needle]
    if exact:
        return exact[0]
    if len(matches) > 1:
        titles = ", ".join(_title(w) for w in matches[:6])
        raise ToolError(
            f"'{title}' matches {len(matches)} windows: {titles}. Use a more specific title."
        )
    return matches[0]


# --------------------------------------------------------------------------- windows


def list_windows(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gw = _windows()
    try:
        active = gw.getActiveWindow()
        active_title = _title(active) if active is not None else ""
    except Exception:
        active_title = ""

    pid_cache: dict[int, str] = {}
    windows: list[dict[str, Any]] = []
    for window in gw.getAllWindows():
        title = _title(window)
        if not title:
            continue
        try:
            visible = bool(window.visible)
            rect = {
                "x": int(window.left),
                "y": int(window.top),
                "width": int(window.width),
                "height": int(window.height),
            }
            minimized = bool(window.isMinimized)
        except Exception:
            visible, rect, minimized = True, {}, False
        if not visible:
            continue
        windows.append(
            {
                "title": title,
                "process": _window_process_name(window, pid_cache),
                "active": title == active_title,
                "minimized": minimized,
                "rect": rect,
            }
        )

    windows.sort(key=lambda item: (not item["active"], item["title"].lower()))
    return _ok({"windows": windows[:40], "count": len(windows), "truncated": len(windows) > 40})


def switch_app(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Switch focus to a running application by app name or window title."""
    gw = _windows()
    query = str(args["name"]).strip()
    needle = query.lower()
    terms = _WINDOW_PROCESS_ALIASES.get(needle, (needle,))

    try:
        active = gw.getActiveWindow()
        active_title = _title(active) if active is not None else ""
    except Exception:
        active = None
        active_title = ""

    pid_cache: dict[int, str] = {}
    candidates: list[Any] = []
    for win in gw.getAllWindows():
        title = _title(win)
        if not title:
            continue
        try:
            if not bool(win.visible):
                continue
        except Exception:
            pass
        proc = _window_process_name(win, pid_cache).lower()
        stem = proc[:-4] if proc.endswith(".exe") else proc
        title_low = title.lower()
        if any(term in title_low or (stem and term in stem) for term in terms):
            candidates.append(win)

    if not candidates:
        return _fail(
            f"'{query}' is not currently open in a visible window. Call launch_app to open it."
        )

    # If the user is already in one window of that app and more exist, cycle to the next.
    chosen = candidates[0]
    if len(candidates) > 1 and active_title:
        for idx, win in enumerate(candidates):
            if _title(win) == active_title:
                chosen = candidates[(idx + 1) % len(candidates)]
                break

    try:
        focused_title = _focus_window(chosen)
    except Exception as exc:
        return _fail(f"Could not switch to '{query}': {exc}")
    return _ok(
        {
            "switched_to": focused_title,
            "process": _window_process_name(chosen, pid_cache),
            "matches": len(candidates),
        }
    )


def window_control(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gw = _windows()
    action = args["action"]
    try:
        window = _find_window(gw, args.get("title"))
    except ToolError as exc:
        return _fail(str(exc))
    try:
        if action == "focus":
            if getattr(window, "isMinimized", False):
                window.restore()
            window.activate()
        elif action == "minimize":
            window.minimize()
        elif action == "maximize":
            window.maximize()
        elif action == "restore":
            window.restore()
        elif action == "close":
            window.close()
        else:  # pragma: no cover - schema restricts the enum
            return _fail(f"Unsupported action: {action}")
    except Exception as exc:
        return _fail(f"Could not {action} '{_title(window)}': {exc}")
    time.sleep(0.15)
    return _ok({"action": action, "title": _title(window)})


def _is_app_window(window: Any, name: str, pid_cache: dict[int, str]) -> bool:
    """Whether this is a window *of* the app. A page or file called that does not count."""
    title, needle = _title(window), name.strip().lower()
    if not title or title == "Program Manager" or not getattr(window, "visible", True):
        return False  # Program Manager is the Windows desktop itself
    app_name = re.split(r" [-–—] ", title)[-1].lower()  # "notes.txt - Notepad"
    stem = _window_process_name(window, pid_cache).lower().removesuffix(".exe")
    squeezed = re.sub(r"\W", "", needle)
    return (
        needle in (app_name, _VENDOR.sub("", app_name))
        or squeezed in (stem, re.sub(r"\W", "", app_name))
        or stem in _WINDOW_PROCESS_ALIASES.get(needle, ())
    )


def close_app(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    name = str(args["name"]).strip()
    gw, pid_cache = _windows(), {}
    windows = [w for w in gw.getAllWindows() if _is_app_window(w, name, pid_cache)]
    if not windows:
        return _fail(f"No open window belongs to an app called '{name}'. Call list_windows.")
    if len(windows) > 1:
        titles = "; ".join(_title(w) for w in windows[:6])
        return _fail(f"'{name}' has {len(windows)} windows: {titles}. Ask which one to close.")
    window, title = windows[0], _title(windows[0])
    try:
        window.close()
    except Exception as exc:
        return _fail(f"Could not close '{title}': {exc}")
    for _ in range(20):
        if not any(w == window and getattr(w, "visible", True) for w in gw.getAllWindows()):
            return _ok({"closed": title, "summary": f"Closed {name}."})
        time.sleep(0.1)
    waiting = f"I asked {name} to close, but it is still open. It may be asking you to save."
    return _ok({"closed": False, "title": title, "summary": waiting})


# --------------------------------------------------------------------------- input


def type_text(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gui = _gui()
    text = args["text"]
    unsupported = sorted({ch for ch in text if ord(ch) > 127})
    if unsupported:
        return _fail(
            "Typing currently supports ASCII only; unsupported characters: "
            + " ".join(repr(ch) for ch in unsupported[:8])
        )
    try:
        for char in text:
            if char == "\n":
                gui.press("enter")
            elif char == "\t":
                gui.press("tab")
            else:
                gui.write(char)
    except Exception as exc:
        return _fail(f"Typing failed: {exc}")
    return _ok({"typed_chars": len(text)})


def press_keys(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gui = _gui()
    keys = [str(key).strip().lower() for key in args["keys"] if str(key).strip()]
    if not keys:
        return _fail("At least one key is required.")
    invalid = [key for key in keys if key not in gui.KEYBOARD_KEYS]
    if invalid:
        return _fail(f"Unknown key name(s): {', '.join(invalid)}")
    try:
        gui.hotkey(*keys)
    except Exception as exc:
        return _fail(f"Key press failed: {exc}")
    return _ok({"keys": keys})


def click(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gui = _gui()
    width, height = gui.size()
    x, y = args["x"], args["y"]
    if not (0 <= x < width and 0 <= y < height):
        return _fail(f"Coordinates ({x}, {y}) are outside the {width}x{height} screen.")
    try:
        gui.moveTo(x, y, duration=0.1)
        gui.click(
            x=x,
            y=y,
            clicks=args.get("clicks", 1),
            interval=0.08,
            button=args.get("button", "left"),
        )
    except Exception as exc:
        return _fail(f"Click failed: {exc}")
    return _ok(
        {"x": x, "y": y, "button": args.get("button", "left"), "clicks": args.get("clicks", 1)}
    )


def scroll(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gui = _gui()
    if "x" in args and "y" in args:
        gui.moveTo(args["x"], args["y"], duration=0.1)
    try:
        gui.scroll(args["amount"])
    except Exception as exc:
        return _fail(f"Scroll failed: {exc}")
    return _ok({"amount": args["amount"]})


# --------------------------------------------------------------------------- screen & media


def screen_size(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    gui = _gui()
    width, height = gui.size()
    return _ok({"width": width, "height": height})


def screenshot(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    patterns = list(ctx.settings.screenshot_blocked_titles)
    title = str(active_window_info().get("title", ""))
    blocked = sensitive_title(title, patterns)
    if blocked:
        return _fail(
            f"Screenshot blocked: the focused window matches the sensitive pattern "
            f"'{blocked}'. Switch to a non-sensitive window and try again."
        )

    try:
        image, masked = capture_screen(patterns)
        path = save_screenshot(image, ctx.settings.data_dir / "screenshots", "shot")
    except PerceptionError as exc:
        return _fail(str(exc))
    prune_screenshots(
        ctx.settings.data_dir / "screenshots",
        ctx.settings.screenshot_retention_days,
        ctx.settings.screenshot_max_files,
    )
    return _ok(
        {
            "path": str(path),
            "width": image.width,
            "height": image.height,
            "masked_windows": masked,
        }
    )


def screenshot_region(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    region = {
        "x": args["x"],
        "y": args["y"],
        "width": args["width"],
        "height": args["height"],
    }
    patterns = list(ctx.settings.screenshot_blocked_titles)
    title = str(active_window_info().get("title", ""))
    blocked = sensitive_title(title, patterns)
    if blocked:
        return _fail(
            f"Screenshot blocked: the focused window matches the sensitive pattern "
            f"'{blocked}'. Switch to a non-sensitive window and try again."
        )

    try:
        image, masked = capture_screen(patterns)
        cropped = crop_region(image, region)
        path = save_screenshot(cropped, ctx.settings.data_dir / "screenshots", "region")
    except PerceptionError as exc:
        return _fail(str(exc))
    prune_screenshots(
        ctx.settings.data_dir / "screenshots",
        ctx.settings.screenshot_retention_days,
        ctx.settings.screenshot_max_files,
    )
    return _ok(
        {
            "path": str(path),
            "width": cropped.width,
            "height": cropped.height,
            "region": region,
            "masked_windows": masked,
        }
    )


def active_window(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    return _ok(active_window_info())


def read_screen_text(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Capture (optionally a region), mask sensitive windows, then OCR locally."""
    region: dict[str, int] | None = None
    keys = ("x", "y", "width", "height")
    if any(key in args for key in keys):
        if not all(key in args for key in keys):
            return _fail("Provide x, y, width and height together for a region.")
        region = {key: args[key] for key in keys}

    patterns = list(ctx.settings.screenshot_blocked_titles)
    blocked = sensitive_title(str(active_window_info().get("title", "")), patterns)
    if blocked:
        return _fail(
            f"Screen reading blocked: the focused window matches the sensitive pattern '{blocked}'."
        )

    try:
        image, masked = capture_screen(patterns)
        target = crop_region(image, region) if region is not None else image
        path = save_screenshot(target, ctx.settings.data_dir / "screenshots", "ocr")
    except PerceptionError as exc:
        return _fail(str(exc))
    prune_screenshots(
        ctx.settings.data_dir / "screenshots",
        ctx.settings.screenshot_retention_days,
        ctx.settings.screenshot_max_files,
    )
    try:
        text = ocr_image(path)
    except PerceptionError as exc:
        return _fail(str(exc))
    return _ok(
        {
            "text": text[:20000],
            "truncated": len(text) > 20000,
            "path": str(path),
            "region": region,
            "masked_windows": masked,
        }
    )


def set_volume(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    action = args["action"]
    if action in {"set", "mute", "unmute"}:
        if action == "set" and "level" not in args:
            return _fail("Give `level`, 0 to 100, to set the volume.")
        try:
            if action == "set":
                volume.set_level(args["level"])
            volume.set_muted(action == "mute")
            level, muted = volume.read()
        except (OSError, AttributeError) as exc:  # no speakers, or not Windows
            return _fail(f"Volume control failed: {exc}")
        return _ok({"volume": level, "muted": muted})
    gui = _gui()
    key = {"up": "volumeup", "down": "volumedown"}[action]
    steps = args.get("steps", 1)
    try:
        for _ in range(steps):
            gui.press(key)
    except Exception as exc:
        return _fail(f"Volume control failed: {exc}")
    return _ok({"action": action, "steps": steps})


def set_brightness(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    level, change = args.get("level"), args.get("change")
    if (level is None) == (change is None):
        return _fail("Give either `level` or `change`.")
    powershell = shutil.which("powershell.exe")
    if powershell is None:
        return _fail("Brightness control needs Windows.")
    wanted = str(int(level)) if level is not None else f"$now+({int(change)})"
    script = (
        "$ErrorActionPreference='Stop';$space='root/WMI';"
        "$now=(Get-CimInstance -Namespace $space WmiMonitorBrightness)[0].CurrentBrightness;"
        f"$new=[Math]::Max(0,[Math]::Min(100,{wanted}));"
        "(Get-CimInstance -Namespace $space WmiMonitorBrightnessMethods)[0]|"
        "Invoke-CimMethod -MethodName WmiSetBrightness "
        "-Arguments @{Timeout=[uint32]0;Brightness=[byte]$new}|Out-Null;$new"
    )
    try:
        done = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _fail(f"Brightness control failed: {exc}")
    if done.returncode or not done.stdout.strip().isdigit():
        return _fail("This screen does not let Windows change its brightness.")
    return _ok({"brightness": int(done.stdout)})


def media_control(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Control media playback using standard OS media keys."""
    gui = _gui()
    action = args["action"]
    key_map = {
        "play_pause": "playpause",
        "next_track": "nexttrack",
        "previous_track": "prevtrack",
        "stop": "stop",
    }
    key = key_map.get(action)
    if key is None:
        return _fail(f"Unsupported media action: {action}")
    try:
        gui.press(key)
    except Exception as exc:
        return _fail(f"Media control failed: {exc}")
    return _ok({"action": action})


_SYSTEM_SETTINGS_URIS: dict[str, str] = {
    "about": "ms-settings:about",
    "apps": "ms-settings:appsfeatures",
    "battery": "ms-settings:batterysaver",
    "bluetooth": "ms-settings:bluetooth",
    "camera": "ms-settings:privacy-webcam",
    "default-apps": "ms-settings:defaultapps",
    "display": "ms-settings:display",
    "keyboard": "ms-settings:keyboard",
    "microphone": "ms-settings:privacy-microphone",
    "mouse": "ms-settings:mousetouchpad",
    "network": "ms-settings:network-status",
    "notifications": "ms-settings:notifications",
    "personalization": "ms-settings:personalization",
    "power": "ms-settings:powersleep",
    "privacy": "ms-settings:privacy",
    "sound": "ms-settings:sound",
    "storage": "ms-settings:storagesense",
    "time": "ms-settings:dateandtime",
    "updates": "ms-settings:windowsupdate",
    "wifi": "ms-settings:network-wifi",
}


def open_system_setting(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Open an allowlisted Windows Settings page."""
    if os.name != "nt":
        return _fail("System Settings pages are only implemented on Windows.")
    page = args["page"].strip().lower()
    uri = _SYSTEM_SETTINGS_URIS.get(page)
    if uri is None:
        available = ", ".join(sorted(_SYSTEM_SETTINGS_URIS))
        return _fail(f"Unknown settings page '{page}'. Available: {available}")
    try:
        os.startfile(uri)  # type: ignore[attr-defined]
    except Exception as exc:
        return _fail(f"Could not open settings page '{page}': {exc}")
    return _ok({"page": page, "uri": uri, "opened": True})


MAX_CLIPBOARD_CHARS = 10_000


def clipboard_get(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Read plain text currently on the system clipboard."""
    if os.name == "nt":
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if powershell is None:
            return _fail("PowerShell is required to read the clipboard on Windows.")
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                [
                    powershell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=creation,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return _fail(f"Could not read clipboard: {exc}")
        if completed.returncode != 0:
            return _fail("Clipboard is empty or could not be read.")
        text = completed.stdout or ""
    else:
        return _fail("Clipboard read is currently implemented on Windows only.")

    truncated = len(text) > MAX_CLIPBOARD_CHARS
    return _ok({"text": text[:MAX_CLIPBOARD_CHARS], "length": len(text), "truncated": truncated})


def clipboard_set(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    """Copy plain text onto the system clipboard."""
    text = str(args["text"])
    if os.name == "nt":
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if powershell is None:
            return _fail("PowerShell is required to write the clipboard on Windows.")
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            completed = subprocess.run(
                [
                    powershell,
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "$t=[Console]::In.ReadToEnd(); Set-Clipboard -Value $t",
                ],
                input=text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                creationflags=creation,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return _fail(f"Could not update clipboard: {exc}")
        if completed.returncode != 0:
            return _fail("Could not write to clipboard.")
    else:
        return _fail("Clipboard write is currently implemented on Windows only.")
    return _ok({"copied_chars": len(text)})


# --------------------------------------------------------------------------- launching


def open_url(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    url = args["url"].strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return _fail("Only absolute http:// or https:// URLs are allowed.")
    try:
        EgressPolicy(ctx.settings.egress_allowlist).check(url)
    except EgressDeniedError as exc:
        return _fail(str(exc))
    try:
        opened = webbrowser.open(url, new=2)
    except Exception as exc:
        return _fail(f"Could not open the browser: {exc}")
    if not opened:
        return _fail("No browser accepted the URL.")
    return _ok({"opened": url})


def search_web(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = args["query"].strip()
    if not query:
        return _fail("Search query cannot be empty.")
    url = f"https://www.google.com/search?q={quote_plus(query)}"
    try:
        EgressPolicy(ctx.settings.egress_allowlist).check(url)
    except EgressDeniedError as exc:
        return _fail(str(exc))
    try:
        opened = webbrowser.open(url, new=2)
    except Exception as exc:
        return _fail(f"Could not open browser for search: {exc}")
    if not opened:
        return _fail("No browser accepted the search URL.")
    return _ok({"opened": url, "query": query})


def start_menu_roots() -> list[Path]:
    """Locations that hold Start Menu shortcuts on Windows."""
    roots: list[Path] = []
    for env in ("ProgramData", "APPDATA", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        candidate = Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if candidate.is_dir():
            roots.append(candidate)
    return roots


_SHORTCUT_SUFFIXES = {".lnk", ".url"}
_SHORTCUT_CACHE: tuple[float, list[Path]] = (0.0, [])
_SHORTCUT_TTL_SECONDS = 300.0


def _shortcut_files() -> list[Path]:
    """All Start Menu shortcuts plus shallow Desktop ones, cached for a few minutes.

    Walking the whole Desktop tree took ~4s per lookup, so only the Start Menu is
    scanned recursively.
    """
    global _SHORTCUT_CACHE
    cached_at, cached = _SHORTCUT_CACHE
    if cached and time.monotonic() - cached_at < _SHORTCUT_TTL_SECONDS:
        return cached
    found: list[Path] = []
    for root in start_menu_roots():
        found.extend(p for p in root.rglob("*") if p.suffix.lower() in _SHORTCUT_SUFFIXES)
    for desktop_dir in (
        Path.home() / "Desktop",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
    ):
        if desktop_dir.is_dir():
            for pattern in ("*", "*/*"):
                found.extend(
                    p for p in desktop_dir.glob(pattern) if p.suffix.lower() in _SHORTCUT_SUFFIXES
                )
    _SHORTCUT_CACHE = (time.monotonic(), found)
    return found


def find_shortcuts(query: str, roots: list[Path] | None = None) -> list[Path]:
    """Find .lnk/.url shortcuts whose name contains `query` (case-insensitive)."""
    needle = query.strip().lower()
    if len(needle) < 2:
        return []
    if roots is None:
        candidates: Any = _shortcut_files()
    else:
        candidates = (
            p
            for root in roots
            if root.is_dir()
            for p in root.rglob("*")
            if p.suffix.lower() in _SHORTCUT_SUFFIXES
        )
    matches: list[Path] = []
    for path in candidates:
        if needle in path.stem.lower():
            matches.append(path)
            if len(matches) >= 40:
                break
    return matches


def _extra_shortcut_roots() -> list[Path]:
    """Desktop shortcut folders in addition to the Start Menu."""
    roots = list(start_menu_roots())
    for candidate in (
        Path.home() / "Desktop",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
    ):
        if candidate.is_dir() and candidate not in roots:
            roots.append(candidate)
    return roots


def _find_shortcuts_by_tokens(query: str) -> list[Path]:
    tokens = [tok for tok in re.split(r"[\s_-]+", query.strip().lower()) if len(tok) >= 2]
    if not tokens:
        return []
    matches = [p for p in _shortcut_files() if all(tok in p.stem.lower() for tok in tokens)]
    return matches[:40]


_START_APPS_LOCK = threading.Lock()
_START_APPS_CACHE: tuple[float, list[dict[str, str]]] = (0.0, [])
_START_APPS_TTL_SECONDS = 3600.0

_NOISE_SHORTCUT_WORDS = ("uninstall", "installer", "setup", "readme", "manual", "release notes")

_DESKTOP_APP_ALIASES: dict[str, str] = {
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "edge": "Microsoft Edge",
    "chrome": "Google Chrome",
    "calc": "Calculator",
    "terminal": "Windows Terminal",
    "wt": "Windows Terminal",
    "file explorer": "File Explorer",
    "files": "File Explorer",
    "task manager": "Task Manager",
    "paint": "Paint",
    "snipping tool": "Snipping Tool",
    "word": "Word",
    "excel": "Excel",
    "powerpoint": "PowerPoint",
}


_START_APPS_FILE = user_cache_path("Scout", appauthor=False) / "start_apps.json"
_refreshing = threading.Event()


def _query_start_apps() -> list[dict[str, str]]:
    """Ask PowerShell for Start Menu and Store apps (takes 3-6s)."""
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if powershell is None:
        return []
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"
    )
    try:
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=creation,
        )
        raw = json.loads(completed.stdout) if completed.returncode == 0 else []
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return []
    rows = [raw] if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    parsed: list[dict[str, str]] = []
    for row in rows:
        if isinstance(row, dict):
            name = str(row.get("Name") or "").strip()
            app_id = str(row.get("AppID") or "").strip()
            if name and app_id:
                parsed.append({"name": name, "app_id": app_id})
    return parsed


def _refresh_start_apps() -> list[dict[str, str]]:
    rows = _query_start_apps()
    if rows:
        with _START_APPS_LOCK:
            globals()["_START_APPS_CACHE"] = (time.monotonic(), rows)
        with contextlib.suppress(OSError):
            _START_APPS_FILE.parent.mkdir(parents=True, exist_ok=True)
            _START_APPS_FILE.write_text(json.dumps(rows), encoding="utf-8")
    return rows


def _refresh_in_background() -> None:
    if _refreshing.is_set():
        return
    _refreshing.set()

    def work() -> None:
        try:
            _refresh_start_apps()
        finally:
            _refreshing.clear()

    threading.Thread(target=work, name="scout-app-index", daemon=True).start()


def prewarm_app_index() -> None:
    """Load the app list from disk now and refresh it in the background."""
    if os.name == "nt":

        def warm() -> None:
            _all_start_apps()
            _shortcut_files()

        threading.Thread(target=warm, name="scout-app-index", daemon=True).start()


def _all_start_apps() -> list[dict[str, str]]:
    """Start Menu and Store apps. Served from memory or disk; stale data refreshes
    in the background so a lookup almost never waits for PowerShell."""
    if os.name != "nt":
        return []
    with _START_APPS_LOCK:
        cached_at, cached_rows = _START_APPS_CACHE
    if cached_rows:
        if time.monotonic() - cached_at > _START_APPS_TTL_SECONDS:
            _refresh_in_background()
        return cached_rows
    try:
        disk = json.loads(_START_APPS_FILE.read_text(encoding="utf-8"))
        if isinstance(disk, list) and disk:
            with _START_APPS_LOCK:
                globals()["_START_APPS_CACHE"] = (time.monotonic(), disk)
            _refresh_in_background()
            return disk
    except (OSError, ValueError):
        pass
    return _refresh_start_apps()  # first ever run: one blocking query


def find_start_apps(query: str = "") -> list[dict[str, str]]:
    """Query cached Windows Start Menu & Microsoft Store/UWP apps."""
    rows = _all_start_apps()
    needle = query.strip().lower()
    if not needle:
        return rows
    tokens = [tok for tok in re.split(r"[\s_-]+", needle) if tok]
    compact = re.sub(r"[^a-z0-9]", "", needle)
    results: list[dict[str, str]] = []
    for row in rows:
        low = row["name"].lower()
        low_compact = re.sub(r"[^a-z0-9]", "", low)
        if (
            needle in low
            or (compact and compact in low_compact)
            or (tokens and all(tok in low for tok in tokens))
        ):
            results.append(row)
    return results


def discover_installed_apps(*, query: str = "", limit: int = 80) -> list[dict[str, str]]:
    """Collect installed Start Menu shortcuts and Windows Store apps."""
    apps: list[dict[str, str]] = []
    seen: set[str] = set()
    needle = query.strip().lower()

    for path in _shortcut_files():
        name = path.stem.strip()
        if not name or (needle and needle not in name.lower()):
            continue
        key = name.lower()
        if key not in seen:
            seen.add(key)
            apps.append({"name": name, "source": "start_menu"})
            if len(apps) >= limit:
                return apps

    for row in find_start_apps(query):
        key = row["name"].lower()
        if key not in seen:
            seen.add(key)
            apps.append({"name": row["name"], "source": "store_or_start"})
            if len(apps) >= limit:
                break
    return apps


def _find_registry_app_path(query: str) -> Path | None:
    """Resolve an executable registered in Windows App Paths."""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    name = query.strip()
    candidates = [name] if name.lower().endswith(".exe") else [f"{name}.exe", name]
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for candidate in candidates:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{candidate}"
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    value, _ = winreg.QueryValueEx(key, "")
            except OSError:
                continue
            cleaned = str(value).strip().strip('"')
            if cleaned:
                path = Path(cleaned)
                if path.is_file():
                    return path
    return None


_VENDOR = re.compile(r"^(?:google|microsoft|mozilla|adobe) ")


def _is_named(query: str, name: str) -> bool:
    """True when the query starts words of the name: "tab" is not in "Database Compare"."""
    asked, words = (re.findall(r"\w+", text.lower()) for text in (query, name))
    joined = "".join(asked)  # "chat gpt" is ChatGPT
    return bool(asked) and (
        all(any(word.startswith(part) for word in words) for part in asked)
        or any("".join(words[i:]).startswith(joined) for i in range(len(words)))
    )


def _pick_best_match(query: str, items: list[tuple[str, Any]]) -> tuple[str, Any] | list[str]:
    """Return a single unambiguous match or a list of candidate names."""
    needle = query.strip().lower()
    non_noise = [
        item for item in items if not any(word in item[0].lower() for word in _NOISE_SHORTCUT_WORDS)
    ]
    raw_pool = non_noise or items
    # Deduplicate identical app names across user/system Start Menu and Desktop roots.
    deduped: list[tuple[str, Any]] = []
    seen_names: set[str] = set()
    for item in raw_pool:
        key = item[0].strip().lower()
        if key not in seen_names:
            seen_names.add(key)
            deduped.append(item)
    pool = deduped

    exact = [item for item in pool if item[0].lower() == needle]
    if len(exact) == 1:
        return exact[0]
    if len(pool) == 1:
        return pool[0]
    # "chrome" means Google Chrome, not a profile shortcut such as "Work - Chrome".
    branded = [item for item in pool if _VENDOR.sub("", item[0].lower()) == needle]
    if len(branded) == 1:
        return branded[0]
    # A whole word first: "code" is Visual Studio Code, not CodeTantra.
    word_matches = [
        item for item in pool if re.search(rf"\b{re.escape(needle)}\b", item[0].lower())
    ]
    if len(word_matches) == 1:
        return word_matches[0]
    starts = [item for item in pool if item[0].lower().startswith(needle)]
    if len(starts) == 1:
        return starts[0]
    return sorted({item[0] for item in pool})[:8]


def _launch_via_shortcut_or_store(query: str) -> ToolResult | None:
    matches = find_shortcuts(query)
    if not matches:
        matches = _find_shortcuts_by_tokens(query)
    matches = [path for path in matches if _is_named(query, path.stem)]
    if matches:
        choice = _pick_best_match(query, [(path.stem, path) for path in matches])
        if isinstance(choice, list):
            names = ", ".join(choice)
            return _fail(f"'{query}' matches several apps: {names}. Use a more specific name.")
        name, chosen = choice
        try:
            os.startfile(chosen)  # type: ignore[attr-defined]
        except Exception as exc:
            return _fail(f"Could not launch {chosen.stem}: {exc}")
        return _ok({"application": name, "shortcut": str(chosen)})

    # Fall back to Windows Store / UWP apps (Calculator, Terminal, Photos, WhatsApp, etc.).
    start_apps = [row for row in find_start_apps(query) if _is_named(query, row["name"])]
    if start_apps:
        choice = _pick_best_match(query, [(row["name"], row["app_id"]) for row in start_apps])
        if isinstance(choice, list):
            names = ", ".join(choice)
            return _fail(f"'{query}' matches several apps: {names}. Use a more specific name.")
        app_name, app_id = choice
        try:
            subprocess.Popen(  # noqa: S603 - fixed explorer shell:AppsFolder target
                ["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
            )
        except Exception as exc:
            return _fail(f"Could not launch {app_name}: {exc}")
        return _ok({"application": app_name, "app_id": app_id, "source": "apps_folder"})

    # Fall back to Windows App Paths registry or executable on PATH.
    reg_path = _find_registry_app_path(query)
    if reg_path is not None:
        try:
            os.startfile(str(reg_path))  # type: ignore[attr-defined]
        except Exception as exc:
            return _fail(f"Could not launch {reg_path.stem}: {exc}")
        return _ok({"application": reg_path.stem, "path": str(reg_path), "source": "app_paths"})

    which_path = shutil.which(query) or shutil.which(f"{query}.exe")
    if which_path:
        try:
            os.startfile(which_path)  # type: ignore[attr-defined]
        except Exception as exc:
            return _fail(f"Could not launch {query}: {exc}")
        return _ok({"application": Path(which_path).stem, "path": which_path, "source": "path"})

    return None


def _is_tie(query: str, close: list[str]) -> bool:
    """True when two candidates are almost equally close, so guessing would be unsafe."""
    ratios = [difflib.SequenceMatcher(None, query.lower(), c.lower()).ratio() for c in close]
    return len(ratios) > 1 and abs(ratios[0] - ratios[1]) < 0.05


def launch_app(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    query = args["name"].strip()
    lowered = query.lower()
    if lowered in {"settings", "windows settings", "system settings"} and os.name == "nt":
        try:
            os.startfile("ms-settings:")  # type: ignore[attr-defined]
        except Exception as exc:
            return _fail(f"Could not open Windows Settings: {exc}")
        return _ok({"application": "Settings", "uri": "ms-settings:", "source": "settings"})

    direct = _launch_via_shortcut_or_store(query)
    if direct is not None:
        return direct

    alias = _DESKTOP_APP_ALIASES.get(lowered)
    if alias and alias.lower() != lowered:
        aliased = _launch_via_shortcut_or_store(alias)
        if aliased is not None:
            return aliased

    shorter = re.sub(r"\s+(?:desktop|app|application)$", "", query, flags=re.IGNORECASE)
    if shorter != query and shorter.lower() not in {"the", "any", "my", "this"}:  # "Claude desktop"
        return launch_app({"name": shorter}, _ctx)

    # Typos and mishearings ("whatsap", "spotifi"): retry with the closest known name.
    known = {row["name"].lower() for row in _all_start_apps()}
    known |= {path.stem.lower() for path in _shortcut_files()}
    close = difflib.get_close_matches(lowered, sorted(known), n=2, cutoff=0.78)
    if close and (len(close) == 1 or not _is_tie(query, close)):
        fuzzy = _launch_via_shortcut_or_store(close[0])
        if fuzzy is not None:
            return fuzzy
    return _fail(
        f"No installed application matched '{query}'. Call list_installed_apps to see available names."
    )


# --------------------------------------------------------------------------- YouTube, browser & UI automation

_BROWSER_TITLE_MARKERS = ("chrome", "edge", "firefox", "brave", "opera", "vivaldi")
_YOUTUBE_VIDEO_RE = re.compile(r'"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"')


def play_youtube(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Search YouTube for a song or video and open the top match to play immediately."""
    query = str(args["query"]).strip()
    if not query:
        return _fail("Provide a song or video name to play on YouTube.")

    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    try:
        EgressPolicy(ctx.settings.egress_allowlist).check(search_url)
    except EgressDeniedError as exc:
        return _fail(str(exc))

    target_url = search_url
    video_id: str | None = None
    try:
        fetched = fetch_url(search_url, max_bytes=1_500_000, timeout=10.0)
        html = fetched.body.decode("utf-8", errors="replace")
        match = _YOUTUBE_VIDEO_RE.search(html)
        if match:
            video_id = match.group(1)
            target_url = f"https://www.youtube.com/watch?v={video_id}"
    except (UnsafeUrlError, OSError):
        # Fall back cleanly to opening the search results page in the browser.
        target_url = search_url

    try:
        EgressPolicy(ctx.settings.egress_allowlist).check(target_url)
        opened = webbrowser.open(target_url, new=2)
    except EgressDeniedError as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Could not open YouTube in the browser: {exc}")
    if not opened:
        return _fail("No browser accepted the YouTube URL.")
    return _ok(
        {
            "query": query,
            "video_id": video_id,
            "url": target_url,
            "opened": True,
            "note": (
                "Opened the top YouTube video directly."
                if video_id
                else "Opened YouTube search results."
            ),
        }
    )


def _run_uia_script(script: str, env_extra: dict[str, str] | None = None) -> tuple[bool, Any, str]:
    """Execute a small read-only Windows UI Automation script and parse JSON output."""
    if os.name != "nt":
        return False, None, "Windows UI Automation is only available on Windows."
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if powershell is None:
        return False, None, "PowerShell is required for UI Automation."
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            env=env,
            creationflags=creation,
        )
    except subprocess.TimeoutExpired:
        return False, None, "UI Automation query timed out."
    except OSError as exc:
        return False, None, f"UI Automation failed: {exc}"
    if completed.returncode != 0:
        err = (completed.stderr or "").strip() or "UI Automation query failed."
        return False, None, err
    raw = (completed.stdout or "").strip()
    if not raw:
        return True, [], ""
    try:
        return True, json.loads(raw), ""
    except json.JSONDecodeError:
        return False, None, "Could not parse UI Automation output."


_UIA_TABS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class WinPtr {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
"@
$hwnd = [WinPtr]::GetForegroundWindow()
if ($hwnd -eq [IntPtr]::Zero) { Write-Output '[]'; exit 0 }
$win = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
$cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::TabItem
)
$tabs = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$out = @()
$idx = 0
foreach ($tab in $tabs) {
    $name = ($tab.Current.Name -as [string]).Trim()
    if (-not $name) { continue }
    $idx++
    $rect = $tab.Current.BoundingRectangle
    $cx = if ([double]::IsInfinity($rect.Left) -or $rect.Width -le 0) { -1 } else { [int]($rect.Left + $rect.Width / 2) }
    $cy = if ([double]::IsInfinity($rect.Top) -or $rect.Height -le 0) { -1 } else { [int]($rect.Top + $rect.Height / 2) }
    $selected = $false
    try {
        $pat = $null
        if ($tab.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pat)) {
            $selected = [bool]$pat.Current.IsSelected
        }
    } catch {}
    $out += [PSCustomObject]@{ index = $idx; title = $name; selected = $selected; x = $cx; y = $cy }
    if ($out.Count -ge 30) { break }
}
if ($out.Count -eq 0) { Write-Output '[]' } else { ConvertTo-Json -InputObject @($out) -Compress }
"""

_UIA_ELEMENTS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class WinPtr {
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
}
"@
$hwnd = [WinPtr]::GetForegroundWindow()
if ($hwnd -eq [IntPtr]::Zero) { Write-Output '[]'; exit 0 }
$win = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
$wantTypes = @(
    [System.Windows.Automation.ControlType]::Button,
    [System.Windows.Automation.ControlType]::Edit,
    [System.Windows.Automation.ControlType]::ComboBox,
    [System.Windows.Automation.ControlType]::MenuItem,
    [System.Windows.Automation.ControlType]::TabItem,
    [System.Windows.Automation.ControlType]::Hyperlink,
    [System.Windows.Automation.ControlType]::ListItem,
    [System.Windows.Automation.ControlType]::CheckBox,
    [System.Windows.Automation.ControlType]::RadioButton,
    [System.Windows.Automation.ControlType]::TreeItem
)
$conds = $wantTypes | ForEach-Object {
    New-Object System.Windows.Automation.PropertyCondition(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty, $_
    )
}
$orCond = New-Object System.Windows.Automation.OrCondition($conds)
$items = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants, $orCond)
$query = ($env:SCOUT_UIA_QUERY -as [string])
if ($null -eq $query) { $query = '' }
$query = $query.Trim().ToLower()
$ctypeFilter = ($env:SCOUT_UIA_TYPE -as [string])
if ($null -eq $ctypeFilter) { $ctypeFilter = '' }
$ctypeFilter = $ctypeFilter.Trim().ToLower()
$maxItems = [int]($env:SCOUT_UIA_MAX)
if ($maxItems -le 0) { $maxItems = 50 }
$out = @()
foreach ($el in $items) {
    if ($el.Current.IsOffscreen -or -not $el.Current.IsEnabled) { continue }
    $name = ($el.Current.Name -as [string]).Trim()
    if (-not $name) { continue }
    $ctype = ($el.Current.ControlType.ProgrammaticName -replace '^ControlType\.', '')
    if ($ctypeFilter -and $ctype.ToLower() -ne $ctypeFilter) { continue }
    if ($query -and -not $name.ToLower().Contains($query)) { continue }
    $rect = $el.Current.BoundingRectangle
    if ([double]::IsInfinity($rect.Left) -or $rect.Width -le 1 -or $rect.Height -le 1) { continue }
    $out += [PSCustomObject]@{
        name = $name
        control_type = $ctype
        x = [int]($rect.Left + $rect.Width / 2)
        y = [int]($rect.Top + $rect.Height / 2)
        width = [int]$rect.Width
        height = [int]$rect.Height
    }
    if ($out.Count -ge $maxItems) { break }
}
if ($out.Count -eq 0) { Write-Output '[]' } else { ConvertTo-Json -InputObject @($out) -Compress }
"""


def _find_browser_window(gw: Any, title: str | None = None) -> Any:
    if title:
        return _find_window(gw, title)
    active = gw.getActiveWindow()
    if active is not None and any(m in _title(active).lower() for m in _BROWSER_TITLE_MARKERS):
        return active
    for win in gw.getAllWindows():
        if not getattr(win, "visible", True):
            continue
        low = _title(win).lower()
        if any(m in low for m in _BROWSER_TITLE_MARKERS):
            return win
    raise ToolError("No open browser window was found.")


def _focus_window(window: Any) -> str:
    if getattr(window, "isMinimized", False):
        window.restore()
    window.activate()
    time.sleep(0.12)
    return _title(window)


def browser_list_tabs(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """List open tabs in the active or detected browser window."""
    gw = _windows()
    try:
        win = _find_browser_window(gw, args.get("window_title"))
    except ToolError as exc:
        return _fail(str(exc))

    title = _title(win)
    blocked = sensitive_title(title, list(ctx.settings.screenshot_blocked_titles))
    if blocked:
        return _fail(
            f"Tab inspection blocked: browser window matches sensitive pattern '{blocked}'."
        )

    try:
        active = gw.getActiveWindow()
        if active is None or _title(active) != title:
            _focus_window(win)
    except Exception:
        pass

    ok, data, err = _run_uia_script(_UIA_TABS_SCRIPT)
    if not ok:
        return _fail(err)
    tabs = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    return _ok({"browser": title, "tabs": tabs, "count": len(tabs)})


def browser_control(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Control browser tabs, navigation, in-page search, and media playback."""
    gw = _windows()
    gui = _gui()
    action = args["action"]
    try:
        win = _find_browser_window(gw, args.get("window_title"))
        browser_title = _focus_window(win)
    except Exception as exc:
        return _fail(str(exc))

    url = str(args.get("url") or "").strip()
    query = str(args.get("query") or "").strip()
    tab_title = str(args.get("tab_title") or "").strip()
    tab_index = args.get("tab_index")

    try:
        if action == "new_tab":
            gui.hotkey("ctrl", "t")
            time.sleep(0.15)
            target = url or query
            if url:
                EgressPolicy(ctx.settings.egress_allowlist).check(url)
            if target:
                gui.write(target)
                gui.press("enter")
            return _ok({"action": action, "browser": browser_title, "target": target or None})

        if action == "close_tab":
            gui.hotkey("ctrl", "w")
            return _ok({"action": action, "browser": browser_title})

        if action == "reopen_tab":
            gui.hotkey("ctrl", "shift", "t")
            return _ok({"action": action, "browser": browser_title})

        if action == "next_tab":
            gui.hotkey("ctrl", "tab")
            return _ok({"action": action, "browser": browser_title})

        if action == "previous_tab":
            gui.hotkey("ctrl", "shift", "tab")
            return _ok({"action": action, "browser": browser_title})

        if action == "switch_tab":
            if tab_index is not None:
                idx = int(tab_index)
                gui.hotkey("ctrl", str(min(9, max(1, idx))))
                return _ok({"action": action, "tab_index": idx, "browser": browser_title})
            if not tab_title:
                return _fail("Provide 'tab_index' (1-9) or 'tab_title' to switch tabs.")
            ok, data, err = _run_uia_script(_UIA_TABS_SCRIPT)
            if not ok:
                return _fail(err)
            tabs = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
            needle = tab_title.lower()
            matches = [t for t in tabs if needle in str(t.get("title", "")).lower()]
            if not matches:
                return _fail(f"No open tab matched '{tab_title}'.")
            chosen = matches[0]
            cx, cy = int(chosen.get("x", -1)), int(chosen.get("y", -1))
            if cx >= 0 and cy >= 0:
                gui.click(x=cx, y=cy)
            else:
                idx = int(chosen.get("index", 1))
                gui.hotkey("ctrl", str(min(9, max(1, idx))))
            return _ok(
                {
                    "action": action,
                    "tab": chosen.get("title"),
                    "index": chosen.get("index"),
                    "browser": browser_title,
                }
            )

        if action == "go_to_url":
            if not url:
                return _fail("Provide 'url' for go_to_url.")
            EgressPolicy(ctx.settings.egress_allowlist).check(url)
            gui.hotkey("ctrl", "l")
            time.sleep(0.08)
            gui.write(url)
            gui.press("enter")
            return _ok({"action": action, "url": url, "browser": browser_title})

        if action == "search":
            if not query:
                return _fail("Provide 'query' for search.")
            gui.hotkey("ctrl", "l")
            time.sleep(0.08)
            gui.write(query)
            gui.press("enter")
            return _ok({"action": action, "query": query, "browser": browser_title})

        if action == "find_in_page":
            if not query:
                return _fail("Provide 'query' for find_in_page.")
            gui.hotkey("ctrl", "f")
            time.sleep(0.08)
            gui.write(query)
            gui.press("enter")
            return _ok({"action": action, "query": query, "browser": browser_title})

        hotkey_actions: dict[str, tuple[str, ...]] = {
            "back": ("alt", "left"),
            "forward": ("alt", "right"),
            "refresh": ("ctrl", "r"),
            "play_pause": ("k",),
            "mute_tab": ("m",),
            "fullscreen": ("f",),
        }
        if action in hotkey_actions:
            keys = hotkey_actions[action]
            if len(keys) == 1:
                gui.press(keys[0])
            else:
                gui.hotkey(*keys)
            return _ok({"action": action, "browser": browser_title})

        scroll_actions = {
            "scroll_down": -6,
            "scroll_up": 6,
        }
        if action in scroll_actions:
            gui.scroll(scroll_actions[action])
            return _ok({"action": action, "browser": browser_title})
        if action == "scroll_top":
            gui.press("home")
            return _ok({"action": action, "browser": browser_title})
        if action == "scroll_bottom":
            gui.press("end")
            return _ok({"action": action, "browser": browser_title})

        return _fail(f"Unsupported browser action: {action}")
    except EgressDeniedError as exc:
        return _fail(str(exc))
    except Exception as exc:
        return _fail(f"Browser control failed: {exc}")


def ui_elements(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Inspect visible interactive UI controls (buttons, tabs, links, inputs) by name."""
    gw = _windows()
    window_title = str(args.get("window_title") or "").strip() or None
    try:
        win = _find_window(gw, window_title)
        title = _title(win)
    except ToolError as exc:
        return _fail(str(exc))

    blocked = sensitive_title(title, list(ctx.settings.screenshot_blocked_titles))
    if blocked:
        return _fail(f"UI inspection blocked: window matches sensitive pattern '{blocked}'.")

    if window_title:
        try:
            _focus_window(win)
        except Exception as exc:
            return _fail(f"Could not focus '{title}': {exc}")

    ok, data, err = _run_uia_script(
        _UIA_ELEMENTS_SCRIPT,
        env_extra={
            "SCOUT_UIA_QUERY": str(args.get("query") or ""),
            "SCOUT_UIA_TYPE": str(args.get("control_type") or ""),
            "SCOUT_UIA_MAX": str(int(args.get("max_results") or 50)),
        },
    )
    if not ok:
        return _fail(err)
    elements = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    return _ok({"window": title, "elements": elements, "count": len(elements)})


def click_element(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Find a visible UI element by name and click it (and optionally type text)."""
    gw = _windows()
    gui = _gui()
    name_query = str(args["name"]).strip()
    control_type = str(args.get("control_type") or "").strip()
    window_title = str(args.get("window_title") or "").strip() or None
    index = int(args.get("index") or 1)
    text_to_type = args.get("text")
    press_enter = bool(args.get("press_enter", False))

    try:
        win = _find_window(gw, window_title)
        title = _title(win)
    except ToolError as exc:
        return _fail(str(exc))

    blocked = sensitive_title(title, list(ctx.settings.screenshot_blocked_titles))
    if blocked:
        return _fail(f"UI click blocked: window matches sensitive pattern '{blocked}'.")

    if window_title:
        try:
            _focus_window(win)
        except Exception as exc:
            return _fail(f"Could not focus '{title}': {exc}")

    ok, data, err = _run_uia_script(
        _UIA_ELEMENTS_SCRIPT,
        env_extra={
            "SCOUT_UIA_QUERY": name_query,
            "SCOUT_UIA_TYPE": control_type,
            "SCOUT_UIA_MAX": "30",
        },
    )
    if not ok:
        return _fail(err)
    elements = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    if not elements:
        return _fail(
            f"No interactive UI element matched '{name_query}' in '{title}'. "
            "Call ui_elements to inspect visible controls."
        )

    needle = name_query.lower()
    exact = [el for el in elements if str(el.get("name", "")).strip().lower() == needle]
    pool = exact or elements
    chosen = pool[min(max(0, index - 1), len(pool) - 1)]
    cx, cy = int(chosen["x"]), int(chosen["y"])

    try:
        gui.moveTo(cx, cy, duration=0.08)
        gui.click(x=cx, y=cy, button=args.get("button", "left"), clicks=args.get("clicks", 1))
        if text_to_type:
            time.sleep(0.1)
            unsupported = any(ord(ch) > 127 for ch in str(text_to_type))
            if unsupported:
                clip_res = clipboard_set({"text": str(text_to_type)}, ctx)
                if not clip_res.ok:
                    return clip_res
                gui.hotkey("ctrl", "v")
            else:
                gui.write(str(text_to_type))
            if press_enter:
                gui.press("enter")
        elif press_enter:
            gui.press("enter")
    except Exception as exc:
        return _fail(f"Could not click '{chosen.get('name')}': {exc}")

    return _ok(
        {
            "window": title,
            "element": chosen.get("name"),
            "control_type": chosen.get("control_type"),
            "x": cx,
            "y": cy,
            "typed": bool(text_to_type),
        }
    )


def lock_screen(_args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
    if os.name != "nt":
        return _fail("Screen locking is only implemented on Windows.")
    try:
        ctypes.windll.user32.LockWorkStation()  # type: ignore[attr-defined]
    except Exception as exc:
        return _fail(f"Could not lock the screen: {exc}")
    return _ok({"locked": True})


# --------------------------------------------------------------------------- registration


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


TITLE = {"type": "string", "maxLength": 200, "minLength": 1}


def register(registry: ToolRegistry) -> None:
    """Register desktop tools on `registry`."""
    registry.register(
        Tool(
            name="list_windows",
            description="List visible windows with their titles, active state and position.",
            parameters=_schema({}),
            permission=PermissionLevel.READ,
            handler=list_windows,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="active_window",
            description=(
                "Inspect the focused window: title, process name and pid, position, "
                "size and minimized state."
            ),
            parameters=_schema({}),
            permission=PermissionLevel.READ,
            handler=active_window,
            tags=("desktop", "perception"),
        )
    )
    registry.register(
        Tool(
            name="close_app",
            description="Close an open application by its name, e.g. 'Notepad'. Not for tabs.",
            parameters=_schema({"name": {"type": "string", "minLength": 1}}, ["name"]),
            permission=PermissionLevel.EXECUTE,
            handler=close_app,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="window_control",
            description=(
                "Focus, minimize, maximize, restore or close a window. Omit title to use the "
                "currently active window."
            ),
            parameters=_schema(
                {
                    "action": {
                        "type": "string",
                        "enum": ["focus", "minimize", "maximize", "restore", "close"],
                    },
                    "title": TITLE,
                },
                ["action"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=window_control,
            requires_confirmation=True,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="type_text",
            description=(
                "Type text into the focused window as if using the keyboard. ASCII only; "
                "use this to fill search boxes or forms."
            ),
            parameters=_schema(
                {"text": {"type": "string", "minLength": 1, "maxLength": 2000}},
                ["text"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=type_text,
            requires_confirmation=True,
            tags=("desktop", "input"),
        )
    )
    registry.register(
        Tool(
            name="press_keys",
            description=(
                "Press a key or key combination in the focused window, e.g. "
                "['ctrl','s'], ['alt','tab'], ['enter']."
            ),
            parameters=_schema(
                {
                    "keys": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 20},
                        "minItems": 1,
                        "maxItems": 4,
                    }
                },
                ["keys"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=press_keys,
            requires_confirmation=True,
            tags=("desktop", "input"),
        )
    )
    registry.register(
        Tool(
            name="click",
            description="Move the mouse and click at absolute screen coordinates.",
            parameters=_schema(
                {
                    "x": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "y": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                    "clicks": {"type": "integer", "minimum": 1, "maximum": 3},
                },
                ["x", "y"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=click,
            requires_confirmation=True,
            tags=("desktop", "input"),
        )
    )
    registry.register(
        Tool(
            name="scroll",
            description="Scroll the focused window. Positive is up, negative is down.",
            parameters=_schema(
                {
                    "amount": {"type": "integer", "minimum": -20, "maximum": 20},
                    "x": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "y": {"type": "integer", "minimum": 0, "maximum": 20000},
                },
                ["amount"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=scroll,
            requires_confirmation=True,
            tags=("desktop", "input"),
        )
    )
    registry.register(
        Tool(
            name="screen_size",
            description="Get the primary screen resolution.",
            parameters=_schema({}),
            permission=PermissionLevel.READ,
            handler=screen_size,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="screenshot",
            description="Capture the screen to a PNG file and return its path and dimensions.",
            parameters=_schema({}),
            permission=PermissionLevel.LOW_RISK,
            handler=screenshot,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="screenshot_region",
            description=(
                "Capture a rectangular screen region to PNG. Sensitive inactive "
                "windows are masked; the focused window is refused if sensitive."
            ),
            parameters=_schema(
                {
                    "x": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "y": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "width": {"type": "integer", "minimum": 1, "maximum": 20000},
                    "height": {"type": "integer", "minimum": 1, "maximum": 20000},
                },
                ["x", "y", "width", "height"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=screenshot_region,
            tags=("desktop", "perception"),
        )
    )
    registry.register(
        Tool(
            name="read_screen_text",
            description=(
                "Read visible text from the screen (or a rectangular region) using "
                "the local Windows OCR engine. Sensitive windows are masked/refused."
            ),
            parameters=_schema(
                {
                    "x": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "y": {"type": "integer", "minimum": 0, "maximum": 20000},
                    "width": {"type": "integer", "minimum": 1, "maximum": 20000},
                    "height": {"type": "integer", "minimum": 1, "maximum": 20000},
                }
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=read_screen_text,
            tags=("desktop", "perception", "ocr"),
        )
    )
    registry.register(
        Tool(
            name="set_volume",
            description=(
                "Turn the system volume up/down by steps, set it to an exact `level`, "
                "mute it or unmute it."
            ),
            parameters=_schema(
                {
                    "action": {"type": "string", "enum": ["up", "down", "set", "mute", "unmute"]},
                    "steps": {"type": "integer", "minimum": 1, "maximum": 10},
                    "level": {"type": "integer", "minimum": 0, "maximum": 100},
                },
                ["action"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=set_volume,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="set_brightness",
            description=(
                "Change the laptop screen brightness. For brighter or dimmer use `change`, "
                "such as -20; use `level` (0-100) only when the user names the exact level."
            ),
            parameters=_schema(
                {
                    "level": {"type": "integer", "minimum": 0, "maximum": 100},
                    "change": {"type": "integer", "minimum": -100, "maximum": 100},
                }
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=set_brightness,
            tags=("desktop", "screen"),
        )
    )
    registry.register(
        Tool(
            name="media_control",
            description="Control system media playback: play_pause, next_track, previous_track or stop.",
            parameters=_schema(
                {
                    "action": {
                        "type": "string",
                        "enum": ["play_pause", "next_track", "previous_track", "stop"],
                    }
                },
                ["action"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=media_control,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="open_system_setting",
            description=(
                "Open a Windows Settings page by name (e.g. 'wifi', 'bluetooth', 'sound', "
                "'display', 'battery', 'storage', 'apps', 'updates', 'privacy')."
            ),
            parameters=_schema(
                {
                    "page": {
                        "type": "string",
                        "enum": sorted(_SYSTEM_SETTINGS_URIS),
                    }
                },
                ["page"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=open_system_setting,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="clipboard_get",
            description="Read plain text currently copied on the system clipboard.",
            parameters=_schema({}),
            permission=PermissionLevel.EXECUTE,
            handler=clipboard_get,
            requires_confirmation=True,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="clipboard_set",
            description="Copy plain text onto the system clipboard.",
            parameters=_schema(
                {"text": {"type": "string", "minLength": 1, "maxLength": MAX_CLIPBOARD_CHARS}},
                ["text"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=clipboard_set,
            requires_confirmation=True,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="open_url",
            description=(
                "Open any website (YouTube, Gmail, docs, a search result) in the "
                "default browser. Use this for every web URL instead of launching a "
                "browser application or suggesting a shell command."
            ),
            parameters=_schema(
                {"url": {"type": "string", "minLength": 8, "maxLength": 2000}},
                ["url"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=open_url,
            tags=("web", "desktop"),
            category="web",
        )
    )
    registry.register(
        Tool(
            name="search_web",
            description=(
                "Open a Google results page in the user's browser, only when they ask to see "
                "one. It returns no facts; to answer a question use web_search."
            ),
            parameters=_schema(
                {"query": {"type": "string", "minLength": 1, "maxLength": 500}},
                ["query"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=search_web,
            tags=("web", "desktop"),
            category="web",
        )
    )
    registry.register(
        Tool(
            name="launch_app",
            description=(
                "Launch any installed Windows or Store/UWP app by name (e.g. 'spotify', "
                "'calculator', 'whatsapp', 'word', 'vs code', 'settings', 'steam')."
            ),
            parameters=_schema(
                {"name": {"type": "string", "minLength": 2, "maxLength": 100}},
                ["name"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=launch_app,
            requires_confirmation=True,
            tags=("desktop", "launch"),
        )
    )
    registry.register(
        Tool(
            name="switch_app",
            description=(
                "Switch focus to an already-open application or window by app name or "
                "title (e.g. 'chrome', 'spotify', 'vs code', 'explorer'). Cycles to the "
                "next window if multiple windows of that app are open."
            ),
            parameters=_schema(
                {"name": {"type": "string", "minLength": 1, "maxLength": 120}},
                ["name"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=switch_app,
            requires_confirmation=True,
            tags=("desktop",),
        )
    )
    registry.register(
        Tool(
            name="play_youtube",
            description=(
                "Search YouTube for a song or video and open the top match in the browser "
                "so it starts playing immediately."
            ),
            parameters=_schema(
                {"query": {"type": "string", "minLength": 1, "maxLength": 300}},
                ["query"],
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=play_youtube,
            tags=("desktop", "media"),
        )
    )
    registry.register(
        Tool(
            name="browser_list_tabs",
            description="List open tabs (index, title, active state) in the running browser window.",
            parameters=_schema({"window_title": TITLE}),
            permission=PermissionLevel.READ,
            handler=browser_list_tabs,
            tags=("desktop", "browser"),
        )
    )
    registry.register(
        Tool(
            name="browser_control",
            description=(
                "Control the browser: open/close/reopen/switch tabs, go to URL, search, "
                "find in page, go back/forward, refresh, play/pause, mute tab, scroll."
            ),
            parameters=_schema(
                {
                    "action": {
                        "type": "string",
                        "enum": [
                            "new_tab",
                            "close_tab",
                            "reopen_tab",
                            "next_tab",
                            "previous_tab",
                            "switch_tab",
                            "go_to_url",
                            "search",
                            "find_in_page",
                            "back",
                            "forward",
                            "refresh",
                            "play_pause",
                            "mute_tab",
                            "fullscreen",
                            "scroll_down",
                            "scroll_up",
                            "scroll_top",
                            "scroll_bottom",
                        ],
                    },
                    "window_title": TITLE,
                    "url": {"type": "string", "maxLength": 2000},
                    "query": {"type": "string", "maxLength": 500},
                    "tab_title": {"type": "string", "maxLength": 200},
                    "tab_index": {"type": "integer", "minimum": 1, "maximum": 9},
                },
                ["action"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=browser_control,
            requires_confirmation=True,
            tags=("desktop", "browser"),
        )
    )
    registry.register(
        Tool(
            name="ui_elements",
            description=(
                "Inspect visible interactive UI controls (buttons, tabs, links, search "
                "boxes, menus) in the focused or named window with their coordinates."
            ),
            parameters=_schema(
                {
                    "window_title": TITLE,
                    "query": {"type": "string", "maxLength": 120},
                    "control_type": {
                        "type": "string",
                        "enum": [
                            "Button",
                            "Edit",
                            "ComboBox",
                            "MenuItem",
                            "TabItem",
                            "Hyperlink",
                            "ListItem",
                            "CheckBox",
                            "RadioButton",
                            "TreeItem",
                        ],
                    },
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 100},
                }
            ),
            permission=PermissionLevel.LOW_RISK,
            handler=ui_elements,
            tags=("desktop", "perception"),
        )
    )
    registry.register(
        Tool(
            name="click_element",
            description=(
                "Find any button, tab, link, menu item or input field by its visible name "
                "and click it (optionally typing text and pressing Enter)."
            ),
            parameters=_schema(
                {
                    "name": {"type": "string", "minLength": 1, "maxLength": 160},
                    "control_type": {
                        "type": "string",
                        "enum": [
                            "Button",
                            "Edit",
                            "ComboBox",
                            "MenuItem",
                            "TabItem",
                            "Hyperlink",
                            "ListItem",
                            "CheckBox",
                            "RadioButton",
                            "TreeItem",
                        ],
                    },
                    "window_title": TITLE,
                    "index": {"type": "integer", "minimum": 1, "maximum": 20},
                    "button": {"type": "string", "enum": ["left", "right", "middle"]},
                    "clicks": {"type": "integer", "minimum": 1, "maximum": 3},
                    "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "press_enter": {"type": "boolean"},
                },
                ["name"],
            ),
            permission=PermissionLevel.EXECUTE,
            handler=click_element,
            requires_confirmation=True,
            tags=("desktop", "input"),
        )
    )
    registry.register(
        Tool(
            name="lock_screen",
            description="Lock the Windows session immediately.",
            parameters=_schema({}),
            permission=PermissionLevel.HIGH_RISK,
            handler=lock_screen,
            requires_confirmation=True,
            tags=("desktop",),
        )
    )
