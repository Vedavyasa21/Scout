"""Desktop tools: input guardrails, window selection and app resolution."""

from __future__ import annotations

from pathlib import Path

from scout.tools import AllowAllApprover, PermissionLevel, ToolContext, build_registry, desktop


class FakeGui:
    KEYBOARD_KEYS = [
        "enter",
        "tab",
        "ctrl",
        "alt",
        "s",
        "a",
        "volumeup",
        "volumedown",
        "volumemute",
    ]

    def __init__(self) -> None:
        self.typed: list[str] = []
        self.pressed: list[str] = []
        self.hotkeys: list[tuple[str, ...]] = []
        self.clicks: list[dict] = []
        self.scrolled: list[int] = []

    def write(self, char: str) -> None:
        self.typed.append(char)

    def press(self, key: str) -> None:
        self.pressed.append(key)

    def hotkey(self, *keys: str) -> None:
        self.hotkeys.append(keys)

    def size(self) -> tuple[int, int]:
        return (1920, 1080)

    def moveTo(self, x: int, y: int, duration: float = 0.0) -> None:
        return None

    def click(self, **kwargs) -> None:
        self.clicks.append(kwargs)

    def scroll(self, amount: int) -> None:
        self.scrolled.append(amount)


class FakeWindow:
    def __init__(
        self,
        title: str,
        *,
        active: bool = False,
        minimized: bool = False,
        visible: bool = True,
    ) -> None:
        self.title = title
        self.isActive = active
        self.isMinimized = minimized
        self.visible = visible
        self.left, self.top, self.width, self.height = 0, 0, 800, 600
        self.actions: list[str] = []

    def activate(self) -> None:
        self.actions.append("activate")

    def restore(self) -> None:
        self.actions.append("restore")

    def minimize(self) -> None:
        self.actions.append("minimize")

    def maximize(self) -> None:
        self.actions.append("maximize")


class FakeGw:
    def __init__(self, windows: list[FakeWindow], active: FakeWindow | None = None) -> None:
        self.windows = windows
        self.active = active or windows[0]

    def getAllWindows(self) -> list[FakeWindow]:
        return self.windows

    def getActiveWindow(self) -> FakeWindow:
        return self.active


def _context(settings) -> ToolContext:
    return ToolContext.from_settings(settings)


def test_list_windows_puts_active_first(settings, monkeypatch) -> None:
    editor = FakeWindow("Editor", active=True)
    browser = FakeWindow("Browser")
    hidden = FakeWindow("Hidden", visible=False)
    monkeypatch.setattr(
        desktop, "_windows", lambda: FakeGw([browser, hidden, editor], active=editor)
    )

    result = desktop.list_windows({}, _context(settings))
    assert result.ok
    assert result.data["windows"][0]["title"] == "Editor"
    assert result.data["windows"][0]["active"] is True
    assert all(item["title"] != "Hidden" for item in result.data["windows"])


def test_window_control_focuses_match(settings, monkeypatch) -> None:
    editor = FakeWindow("Notes - Editor", minimized=True)
    monkeypatch.setattr(desktop, "_windows", lambda: FakeGw([editor]))

    result = desktop.window_control({"action": "focus", "title": "editor"}, _context(settings))
    assert result.ok
    assert editor.actions == ["restore", "activate"]


def test_window_control_reports_ambiguity(settings, monkeypatch) -> None:
    windows = [FakeWindow("Chrome - A"), FakeWindow("Chrome - B")]
    monkeypatch.setattr(desktop, "_windows", lambda: FakeGw(windows))

    result = desktop.window_control({"action": "focus", "title": "chrome"}, _context(settings))
    assert not result.ok
    assert "matches 2 windows" in (result.error or "")


def test_type_text_rejects_non_ascii(settings, monkeypatch) -> None:
    gui = FakeGui()
    monkeypatch.setattr(desktop, "_gui", lambda: gui)
    result = desktop.type_text({"text": "hello ☃"}, _context(settings))
    assert not result.ok
    assert "ASCII" in (result.error or "")
    assert gui.typed == []


def test_type_text_handles_newlines(settings, monkeypatch) -> None:
    gui = FakeGui()
    monkeypatch.setattr(desktop, "_gui", lambda: gui)
    result = desktop.type_text({"text": "hi\nyo"}, _context(settings))
    assert result.ok
    assert gui.typed == ["h", "i", "y", "o"]
    assert gui.pressed == ["enter"]


def test_press_keys_rejects_unknown_key(settings, monkeypatch) -> None:
    gui = FakeGui()
    monkeypatch.setattr(desktop, "_gui", lambda: gui)
    result = desktop.press_keys({"keys": ["ctrl", "not-a-key"]}, _context(settings))
    assert not result.ok
    assert "not-a-key" in (result.error or "")
    assert gui.hotkeys == []


def test_click_outside_screen_is_rejected(settings, monkeypatch) -> None:
    gui = FakeGui()
    monkeypatch.setattr(desktop, "_gui", lambda: gui)
    result = desktop.click({"x": 5000, "y": 10}, _context(settings))
    assert not result.ok
    assert "outside" in (result.error or "")
    assert gui.clicks == []


def test_find_shortcuts_recurses_and_filters(tmp_path: Path) -> None:
    root = tmp_path / "Programs"
    (root / "Music").mkdir(parents=True)
    (root / "Spotify.lnk").write_text("")
    (root / "Music" / "Spotify Helper.lnk").write_text("")
    (root / "Notes.txt").write_text("")
    matches = desktop.find_shortcuts("spotify", [root])
    assert {path.name for path in matches} == {"Spotify.lnk", "Spotify Helper.lnk"}


def test_launch_app_prefers_exact_match(settings, monkeypatch, tmp_path: Path) -> None:
    shortcut = tmp_path / "Spotify.lnk"
    shortcut.write_text("")
    monkeypatch.setattr(desktop, "find_shortcuts", lambda _query: [shortcut, tmp_path / "X.lnk"])
    launched: list[Path] = []
    monkeypatch.setattr(desktop.os, "startfile", launched.append, raising=False)

    result = desktop.launch_app({"name": "spotify"}, _context(settings))
    assert result.ok
    assert result.data["application"] == "Spotify"
    assert launched == [shortcut]


def test_desktop_tools_are_registered_with_risk_levels() -> None:
    tools = {tool.name: tool for tool in build_registry().all()}
    assert tools["list_windows"].permission is PermissionLevel.READ
    assert tools["search_web"].permission is PermissionLevel.LOW_RISK
    assert tools["type_text"].permission is PermissionLevel.EXECUTE
    assert tools["type_text"].requires_confirmation is True
    assert tools["lock_screen"].permission is PermissionLevel.HIGH_RISK


def test_search_web_opens_browser(settings, monkeypatch) -> None:
    opened_urls: list[str] = []
    monkeypatch.setattr(
        desktop.webbrowser, "open", lambda url, **_kw: opened_urls.append(url) or True
    )
    result = desktop.search_web({"query": "python tutorial"}, _context(settings))
    assert result.ok
    assert len(opened_urls) == 1
    assert "google.com/search?q=python+tutorial" in opened_urls[0]


def test_launch_app_falls_back_to_store_apps(settings, monkeypatch) -> None:
    monkeypatch.setattr(desktop, "find_shortcuts", lambda _query: [])
    monkeypatch.setattr(desktop, "_find_shortcuts_by_tokens", lambda _query: [])
    monkeypatch.setattr(
        desktop,
        "find_start_apps",
        lambda _query: [
            {"name": "Calculator", "app_id": "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"}
        ],
    )
    spawned: list[list[str]] = []
    monkeypatch.setattr(desktop.subprocess, "Popen", lambda cmd, **_kw: spawned.append(cmd))

    result = desktop.launch_app({"name": "calculator"}, _context(settings))
    assert result.ok
    assert result.data["application"] == "Calculator"
    assert result.data["source"] == "apps_folder"
    assert spawned == [
        ["explorer.exe", "shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"]
    ]


def test_media_control_presses_media_key(settings, monkeypatch) -> None:
    gui = FakeGui()
    gui.KEYBOARD_KEYS.extend(["playpause", "nexttrack", "prevtrack", "stop"])
    monkeypatch.setattr(desktop, "_gui", lambda: gui)

    result = desktop.media_control({"action": "play_pause"}, _context(settings))
    assert result.ok
    assert gui.pressed == ["playpause"]


def test_open_system_setting_uses_allowlisted_uri(settings, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(desktop.os, "name", "nt")
    monkeypatch.setattr(desktop.os, "startfile", opened.append, raising=False)

    ok_res = desktop.open_system_setting({"page": "wifi"}, _context(settings))
    assert ok_res.ok
    assert opened == ["ms-settings:network-wifi"]

    bad_res = desktop.open_system_setting({"page": "registry"}, _context(settings))
    assert not bad_res.ok


def test_clipboard_tools_require_confirmation() -> None:
    tools = {tool.name: tool for tool in build_registry().all()}
    assert tools["clipboard_get"].permission is PermissionLevel.EXECUTE
    assert tools["clipboard_get"].requires_confirmation is True
    assert tools["clipboard_set"].permission is PermissionLevel.EXECUTE
    assert tools["clipboard_set"].requires_confirmation is True
    assert tools["open_system_setting"].permission is PermissionLevel.LOW_RISK
    assert tools["media_control"].permission is PermissionLevel.LOW_RISK
    assert tools["play_youtube"].permission is PermissionLevel.LOW_RISK
    assert tools["browser_list_tabs"].permission is PermissionLevel.READ
    assert tools["browser_control"].permission is PermissionLevel.EXECUTE
    assert tools["ui_elements"].permission is PermissionLevel.LOW_RISK
    assert tools["click_element"].permission is PermissionLevel.EXECUTE


def test_play_youtube_opens_direct_watch_url(settings, monkeypatch) -> None:
    from scout.security.net import Fetched

    opened: list[str] = []
    monkeypatch.setattr(
        desktop,
        "fetch_url",
        lambda *_a, **_k: Fetched(
            url="https://www.youtube.com/results?search_query=lofi",
            content_type="text/html",
            body=b'<html>"videoId":"dQw4w9WgXcQ"</html>',
            truncated=False,
        ),
    )
    monkeypatch.setattr(desktop.webbrowser, "open", lambda url, **_k: opened.append(url) or True)

    result = desktop.play_youtube({"query": "lofi"}, _context(settings))
    assert result.ok
    assert result.data["video_id"] == "dQw4w9WgXcQ"
    assert opened == ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"]


def test_browser_list_tabs_and_switch_tab_by_title(settings, monkeypatch) -> None:
    chrome = FakeWindow("YouTube - Google Chrome", active=True)
    gui = FakeGui()
    monkeypatch.setattr(desktop, "_windows", lambda: FakeGw([chrome], active=chrome))
    monkeypatch.setattr(desktop, "_gui", lambda: gui)
    monkeypatch.setattr(
        desktop,
        "_run_uia_script",
        lambda _s, env_extra=None: (
            True,
            [
                {"index": 1, "title": "Gmail", "selected": False, "x": 120, "y": 20},
                {"index": 2, "title": "YouTube", "selected": True, "x": 280, "y": 20},
            ],
            "",
        ),
    )

    tabs_res = desktop.browser_list_tabs({}, _context(settings))
    assert tabs_res.ok
    assert tabs_res.data["count"] == 2

    sw_res = desktop.browser_control(
        {"action": "switch_tab", "tab_title": "gmail"}, _context(settings)
    )
    assert sw_res.ok
    assert gui.clicks == [{"x": 120, "y": 20}]


def test_click_element_finds_and_types(settings, monkeypatch) -> None:
    app_win = FakeWindow("YouTube - Google Chrome", active=True)
    gui = FakeGui()
    gui.KEYBOARD_KEYS.extend(["enter"])
    monkeypatch.setattr(desktop, "_windows", lambda: FakeGw([app_win], active=app_win))
    monkeypatch.setattr(desktop, "_gui", lambda: gui)
    monkeypatch.setattr(
        desktop,
        "_run_uia_script",
        lambda _s, env_extra=None: (
            True,
            [
                {
                    "name": "Search",
                    "control_type": "Edit",
                    "x": 500,
                    "y": 90,
                    "width": 200,
                    "height": 30,
                }
            ],
            "",
        ),
    )

    res = desktop.click_element(
        {"name": "Search", "text": "skyfall", "press_enter": True}, _context(settings)
    )
    assert res.ok
    assert gui.clicks[0]["x"] == 500
    assert gui.clicks[0]["y"] == 90
    assert gui.typed == ["skyfall"]
    assert gui.pressed == ["enter"]


def test_launch_app_filters_uninstall_noise_and_uses_aliases(
    settings, monkeypatch, tmp_path: Path
) -> None:
    app_lnk = tmp_path / "Visual Studio Code.lnk"
    noise_lnk = tmp_path / "Uninstall Visual Studio Code.lnk"
    app_lnk.write_text("")
    noise_lnk.write_text("")
    monkeypatch.setattr(
        desktop, "find_shortcuts", lambda q: [noise_lnk, app_lnk] if "visual" in q.lower() else []
    )
    monkeypatch.setattr(desktop, "_find_shortcuts_by_tokens", lambda _q: [])
    monkeypatch.setattr(desktop, "find_start_apps", lambda _q: [])
    launched: list[Path] = []
    monkeypatch.setattr(desktop.os, "startfile", launched.append, raising=False)

    res = desktop.launch_app({"name": "vs code"}, _context(settings))
    assert res.ok
    assert res.data["application"] == "Visual Studio Code"
    assert launched == [app_lnk]


def test_launch_app_deduplicates_identical_shortcut_names(
    settings, monkeypatch, tmp_path: Path
) -> None:
    first = tmp_path / "a" / "Visual Studio Code.lnk"
    second = tmp_path / "b" / "Visual Studio Code.lnk"
    first.parent.mkdir()
    second.parent.mkdir()
    first.write_text("")
    second.write_text("")
    monkeypatch.setattr(desktop, "find_shortcuts", lambda _q: [first, second])
    launched: list[Path] = []
    monkeypatch.setattr(desktop.os, "startfile", launched.append, raising=False)

    res = desktop.launch_app({"name": "Visual Studio Code"}, _context(settings))
    assert res.ok
    assert launched == [first]


def test_switch_app_matches_process_name_and_cycles_windows(settings, monkeypatch) -> None:
    spotify = FakeWindow("Blinding Lights - The Weeknd")
    spotify.process = "Spotify.exe"
    chrome_a = FakeWindow("Docs - Google Chrome", active=True)
    chrome_a.process = "chrome.exe"
    chrome_b = FakeWindow("YouTube - Google Chrome")
    chrome_b.process = "chrome.exe"

    monkeypatch.setattr(
        desktop,
        "_windows",
        lambda: FakeGw([chrome_a, spotify, chrome_b], active=chrome_a),
    )

    res_spotify = desktop.switch_app({"name": "spotify"}, _context(settings))
    assert res_spotify.ok
    assert res_spotify.data["switched_to"] == "Blinding Lights - The Weeknd"
    assert spotify.actions == ["activate"]

    res_chrome = desktop.switch_app({"name": "chrome"}, _context(settings))
    assert res_chrome.ok
    assert res_chrome.data["switched_to"] == "YouTube - Google Chrome"
    assert chrome_b.actions == ["activate"]

    res_missing = desktop.switch_app({"name": "discord"}, _context(settings))
    assert not res_missing.ok
    assert "launch_app" in (res_missing.error or "")


def test_app_names_match_words_not_fragments(settings, monkeypatch) -> None:
    names = ["Database Compare", "CodeTantra SEA", "Visual Studio Code", "ChatGPT", "Notepad"]
    monkeypatch.setattr(desktop, "_shortcut_files", lambda: [Path(f"{n}.lnk") for n in names])
    monkeypatch.setattr(desktop, "_all_start_apps", lambda: [])
    launched: list[str] = []
    monkeypatch.setattr(
        desktop.os, "startfile", lambda path: launched.append(Path(path).stem), raising=False
    )
    monkeypatch.setattr(desktop, "_find_registry_app_path", lambda _query: None)
    monkeypatch.setattr(desktop.shutil, "which", lambda _query: None)
    for said in ("code", "chat gpt", "notpad", "ChatGPT desktop", "tab", "any app"):
        desktop.launch_app({"name": said}, _context(settings))
    assert launched == ["Visual Studio Code", "ChatGPT", "Notepad", "ChatGPT"]


def test_close_app_closes_only_the_app_that_was_named(settings, monkeypatch) -> None:
    class Closable(FakeWindow):
        stays = False

        def close(self) -> None:
            self.actions.append("close")
            self.visible = self.stays

    page = Closable("Notepad tips - Google Chrome")
    editor, draft = Closable("notes.txt - Notepad"), Closable("draft - Word")
    draft.stays = True  # asks whether to save
    windows = [page, editor, draft, Closable("Program Manager")]
    monkeypatch.setattr(desktop, "_windows", lambda: FakeGw(windows))
    monkeypatch.setattr(desktop.time, "sleep", lambda _s: None)

    def close(name: str):
        return desktop.close_app({"name": name}, _context(settings))

    assert close("notepad").data["summary"] == "Closed notepad."
    assert editor.actions == ["close"] and page.actions == []
    assert "still open" in close("word").data["summary"]
    assert not close("tips").ok and not close("program manager").ok
    windows.append(Closable("Second - Google Chrome"))
    assert not close("chrome").ok and page.actions == []  # two windows: never guess


def test_unmute_never_mutes_and_a_level_is_exact(settings, monkeypatch) -> None:
    from scout import volume

    speakers = {"level": 30, "muted": False}
    monkeypatch.setattr(volume, "set_level", lambda level: speakers.update(level=level))
    monkeypatch.setattr(volume, "set_muted", lambda muted: speakers.update(muted=muted))
    monkeypatch.setattr(volume, "read", lambda: (speakers["level"], speakers["muted"]))
    context = ToolContext.from_settings(settings, AllowAllApprover())

    def say(**arguments):
        return build_registry().execute("set_volume", arguments, context)

    assert say(action="unmute").data == {"volume": 30, "muted": False}
    assert say(action="mute").data == {"volume": 30, "muted": True}
    assert say(action="set", level=55).data == {"volume": 55, "muted": False}
    assert not say(action="set").ok
