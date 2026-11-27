"""Spoken replies through the operating system's own speech engine.

No Python dependency and no cloud round trip: Windows uses System.Speech via
PowerShell, macOS uses `say`, Linux uses `espeak` when installed. Failures are
reported as False rather than raised, so a missing voice never breaks a reply.
"""

from __future__ import annotations

import os
import shutil
import subprocess

MAX_SPEECH_CHARS = 1200
MAX_ARG_CHARS = 900


def _speak_windows(text: str, rate: int) -> bool:
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if powershell is None:
        return False
    script = (
        "$ErrorActionPreference='Stop';"
        "$text=[Console]::In.ReadToEnd();"
        "Add-Type -AssemblyName System.Speech;"
        f"$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$s.Rate={max(-10, min(10, int(rate)))};"
        "$s.Speak($text);"
    )
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            input=text,
            text=True,
            capture_output=True,
            timeout=90,
            creationflags=creation,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _speak_command(text: str, rate: int) -> bool:
    for command, args in (
        ("say", ["-r", str(180 + rate * 15)]),
        ("espeak", ["-s", str(175 + rate * 15)]),
    ):
        executable = shutil.which(command)
        if executable is None:
            continue
        try:
            completed = subprocess.run(
                [executable, *args, text[:MAX_ARG_CHARS]],
                capture_output=True,
                timeout=90,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return completed.returncode == 0
    return False


def speech_available() -> bool:
    """Whether a local speech engine looks installed."""
    if os.name == "nt":
        return bool(shutil.which("powershell.exe") or shutil.which("pwsh"))
    return bool(shutil.which("say") or shutil.which("espeak"))


def speak(text: str, *, rate: int = 0) -> bool:
    """Speak `text` locally. Returns False when no engine could speak it."""
    cleaned = " ".join(str(text).split()).strip()
    if not cleaned:
        return False
    cleaned = cleaned[:MAX_SPEECH_CHARS]
    if os.name == "nt":
        return _speak_windows(cleaned, rate)
    return _speak_command(cleaned, rate)
