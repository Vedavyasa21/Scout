"""Play audio returned by the cloud voice API.

Windows can play WAV bytes directly through `winsound` (no dependency). Other
platforms, and non-WAV responses, go through a small set of installed players.
A failure returns False so the caller can fall back to the OS speech engine
instead of leaving a silent gap.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

PLAY_TIMEOUT_SECONDS = 120

_PLAY_LOCK = threading.Lock()
_ACTIVE_PLAYER: subprocess.Popen[bytes] | None = None
_STOP_PLAYBACK = threading.Event()


def stop_playback() -> None:
    """Stop any currently playing voice API audio."""
    _STOP_PLAYBACK.set()
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import winsound

            winsound.PlaySound(None, 0)
    with _PLAY_LOCK:
        proc = _ACTIVE_PLAYER
    if proc is not None and proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=0.4)
        except Exception:
            with contextlib.suppress(OSError):
                proc.kill()


def _play_windows(data: bytes) -> bool:
    if data[:4] != b"RIFF":
        return False
    try:
        import winsound

        _STOP_PLAYBACK.clear()
        winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except Exception:  # missing device, unsupported format, ...
        return False
    return not _STOP_PLAYBACK.is_set()


def _players() -> list[tuple[str, list[str]]]:
    return [
        ("afplay", []),
        ("paplay", []),
        ("aplay", ["-q"]),
        ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"]),
    ]


def _play_file(path: Path) -> bool:
    global _ACTIVE_PLAYER
    _STOP_PLAYBACK.clear()
    for command, arguments in _players():
        executable = shutil.which(command)
        if executable is None:
            continue
        try:
            proc = subprocess.Popen(
                [executable, *arguments, str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            continue
        with _PLAY_LOCK:
            _ACTIVE_PLAYER = proc
        try:
            deadline = time.monotonic() + PLAY_TIMEOUT_SECONDS
            while proc.poll() is None:
                if _STOP_PLAYBACK.is_set() or time.monotonic() >= deadline:
                    with contextlib.suppress(OSError):
                        proc.terminate()
                    return False
                time.sleep(0.04)
            if proc.returncode == 0 and not _STOP_PLAYBACK.is_set():
                return True
        finally:
            with _PLAY_LOCK:
                if _ACTIVE_PLAYER is proc:
                    _ACTIVE_PLAYER = None
    return False


def play_audio(data: bytes) -> bool:
    """Play encoded audio locally. Returns False when no player could."""
    if not data:
        return False
    if os.name == "nt" and _play_windows(data):
        return True

    suffix = ".wav" if data[:4] == b"RIFF" else ".audio"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
        handle.write(data)
        path = Path(handle.name)
    try:
        return _play_file(path)
    finally:
        with contextlib.suppress(OSError):
            path.unlink()
