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
from pathlib import Path

PLAY_TIMEOUT_SECONDS = 120


def _play_windows(data: bytes) -> bool:
    if data[:4] != b"RIFF":
        return False
    try:
        import winsound

        winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except Exception:  # missing device, unsupported format, ...
        return False
    return True


def _players() -> list[tuple[str, list[str]]]:
    return [
        ("afplay", []),
        ("paplay", []),
        ("aplay", ["-q"]),
        ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"]),
    ]


def _play_file(path: Path) -> bool:
    for command, arguments in _players():
        executable = shutil.which(command)
        if executable is None:
            continue
        try:
            completed = subprocess.run(
                [executable, *arguments, str(path)],
                capture_output=True,
                timeout=PLAY_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode == 0:
            return True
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
