"""Spoken replies through the operating system's own speech engine.

No Python dependency and no cloud round trip: Windows uses System.Speech via
PowerShell, macOS uses `say`, Linux uses `espeak` when installed. Failures are
reported as False rather than raised, so a missing voice never breaks a reply.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import threading
import time

MAX_SPEECH_CHARS = 1200
MAX_ARG_CHARS = 900

_SPEECH_LOCK = threading.Lock()
_ACTIVE_PROCESS: subprocess.Popen[bytes] | None = None
_STOP_EVENT = threading.Event()

_RE_CODE_BLOCK = re.compile(r"```[\s\S]*?```", re.MULTILINE)
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_RE_BARE_URL = re.compile(r"https?://([^\s/]+)[^\s]*")
_RE_INLINE_CODE = re.compile(r"`([^`]+)`")
_RE_HEADING = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_RE_BULLET = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+")
_RE_EMPHASIS = re.compile(r"(\*\*|__|\*|_|~~)")


def prepare_speech_text(text: str, *, max_chars: int = MAX_SPEECH_CHARS) -> str:
    """Turn markdown or CLI output into clean, natural text for voiceover."""
    raw = str(text or "").strip()
    if not raw:
        return ""

    cleaned = _RE_CODE_BLOCK.sub(" (code snippet omitted). ", raw)
    cleaned = _RE_MD_LINK.sub(r"\1", cleaned)
    cleaned = _RE_BARE_URL.sub(r"\1", cleaned)
    cleaned = _RE_INLINE_CODE.sub(r"\1", cleaned)
    cleaned = _RE_HEADING.sub("", cleaned)
    cleaned = _RE_BULLET.sub(", ", cleaned)
    cleaned = _RE_EMPHASIS.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return ""

    if len(cleaned) <= max_chars:
        return cleaned

    head = cleaned[:max_chars]
    # Prefer ending at a sentence or word boundary when truncating long replies.
    for sep in (". ", "! ", "? "):
        idx = head.rfind(sep)
        if idx >= max_chars // 2:
            return head[: idx + 1].strip()
    space = head.rfind(" ")
    if space >= max_chars // 2:
        return head[:space].strip()
    return head


def stop_speaking() -> None:
    """Immediately silence any active local OS speech process."""
    _STOP_EVENT.set()
    with _SPEECH_LOCK:
        proc = _ACTIVE_PROCESS
    if proc is not None and proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            proc.wait(timeout=0.4)
        except Exception:
            with contextlib.suppress(OSError):
                proc.kill()


def _run_cancellable(
    cmd: list[str],
    *,
    input_text: str | None = None,
    creationflags: int = 0,
    timeout: float = 90.0,
) -> bool:
    global _ACTIVE_PROCESS
    _STOP_EVENT.clear()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError:
        return False

    with _SPEECH_LOCK:
        _ACTIVE_PROCESS = proc

    try:
        if input_text is not None and proc.stdin is not None:
            with contextlib.suppress(OSError):
                proc.stdin.write(input_text.encode("utf-8"))
                proc.stdin.close()

        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if _STOP_EVENT.is_set() or time.monotonic() >= deadline:
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=0.4)
                except Exception:
                    with contextlib.suppress(OSError):
                        proc.kill()
                return False
            time.sleep(0.04)
        return proc.returncode == 0 and not _STOP_EVENT.is_set()
    finally:
        with _SPEECH_LOCK:
            if _ACTIVE_PROCESS is proc:
                _ACTIVE_PROCESS = None


def _speak_windows(text: str, rate: int, voice: str = "") -> bool:
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if powershell is None:
        return False
    safe_voice = voice.replace("'", "''").strip()
    voice_block = ""
    if safe_voice:
        voice_block = (
            f"$want='{safe_voice}'.ToLower();"
            "$match=$s.GetInstalledVoices()|%{$_.VoiceInfo}|"
            "Where-Object{$_.Enabled -and $_.Name.ToLower().Contains($want)}|Select-Object -First 1;"
            "if($match){$s.SelectVoice($match.Name)};"
        )
    script = (
        "$ErrorActionPreference='Stop';"
        # The console code page would garble curly quotes, rupee signs and accents.
        "$text=[IO.StreamReader]::new([Console]::OpenStandardInput(),"
        "[Text.Encoding]::UTF8).ReadToEnd();"
        "Add-Type -AssemblyName System.Speech;"
        "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        f"$s.Rate={max(-10, min(10, int(rate)))};"
        f"{voice_block}"
        "$s.Speak($text);"
    )
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return _run_cancellable(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
        input_text=text,
        creationflags=creation,
    )


def _speak_command(text: str, rate: int, voice: str = "") -> bool:
    safe_voice = voice.strip()
    for command, args in (
        ("say", ["-r", str(180 + rate * 15), *(["-v", safe_voice] if safe_voice else [])]),
        ("espeak", ["-s", str(175 + rate * 15), *(["-v", safe_voice] if safe_voice else [])]),
    ):
        executable = shutil.which(command)
        if executable is None:
            continue
        return _run_cancellable([executable, *args, text[:MAX_ARG_CHARS]])
    return False


def speech_available() -> bool:
    """Whether a local speech engine looks installed."""
    if os.name == "nt":
        return bool(shutil.which("powershell.exe") or shutil.which("pwsh"))
    return bool(shutil.which("say") or shutil.which("espeak"))


def list_voices() -> list[str]:
    """List installed OS speech voice names (best-effort)."""
    if os.name != "nt":
        return []
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if powershell is None:
        return []
    script = (
        "Add-Type -AssemblyName System.Speech;"
        "(New-Object System.Speech.Synthesis.SpeechSynthesizer).GetInstalledVoices()|"
        "Where-Object{$_.Enabled}|ForEach-Object{$_.VoiceInfo.Name}"
    )
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=creation,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    return [line.strip() for line in completed.stdout.splitlines() if line.strip()]


def speak(text: str, *, rate: int = 0, voice: str = "") -> bool:
    """Speak `text` locally. Returns False when no engine could speak it."""
    cleaned = prepare_speech_text(text, max_chars=MAX_SPEECH_CHARS)
    if not cleaned:
        return False
    stop_speaking()
    if os.name == "nt":
        if voice.strip():
            return _speak_windows(cleaned, rate, voice)
        return _speak_windows(cleaned, rate)
    if voice.strip():
        return _speak_command(cleaned, rate, voice)
    return _speak_command(cleaned, rate)
