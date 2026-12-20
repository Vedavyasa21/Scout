"""Offline "Hey Scout"-style wake word using the Windows speech engine.

A long-lived PowerShell process runs System.Speech with a grammar that contains
only the wake phrases plus a few decoys, so it needs no model download, uses
almost no CPU and never sends audio anywhere. Decoys give ordinary speech
somewhere harmless to land, which keeps false triggers down; a confidence
threshold filters the rest.
"""

from __future__ import annotations

import base64
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable

from scout.logging import get_logger

logger = get_logger("voice.sapi_wake")

DECOYS = (
    "hello there",
    "good morning",
    "what time is it",
    "play some music",
    "thank you",
    "okay then",
    "hey google",
    "hey siri",
    "hey there",
    "scoot over",
)

_SCRIPT = r"""
Add-Type -AssemblyName System.Speech
$phrases = @(%s)
try {
  $rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine
  $rec.SetInputToDefaultAudioDevice()
  $choices = New-Object System.Speech.Recognition.Choices
  foreach ($p in $phrases) { $choices.Add($p) }
  $gb = New-Object System.Speech.Recognition.GrammarBuilder
  $gb.Append($choices)
  $rec.LoadGrammar((New-Object System.Speech.Recognition.Grammar($gb)))
  [Console]::Out.WriteLine('READY'); [Console]::Out.Flush()
  while ($true) {
    $r = $rec.Recognize([TimeSpan]::FromSeconds(30))
    if ($r -ne $null) {
      [Console]::Out.WriteLine(('HEARD|{0}|{1:N2}' -f $r.Text, $r.Confidence)); [Console]::Out.Flush()
    }
  }
} catch { [Console]::Out.WriteLine('ERR|' + $_.Exception.Message); [Console]::Out.Flush(); exit 1 }
"""


def build_script(wake_words: tuple[str, ...]) -> str:
    phrases = [re.sub(r"[^a-z0-9 ]", "", w.lower()).strip() for w in (*wake_words, *DECOYS)]
    quoted = ",".join(f"'{p}'" for p in dict.fromkeys(p for p in phrases if p))
    return _SCRIPT % quoted


def parse_wake_line(line: str, wake_words: tuple[str, ...], min_confidence: float) -> str | None:
    """Return the matched wake phrase for a `HEARD|text|confidence` line, else None."""
    parts = line.strip().split("|")
    if len(parts) != 3 or parts[0] != "HEARD":
        return None
    text = parts[1].strip().lower()
    try:
        confidence = float(parts[2].replace(",", "."))
    except ValueError:
        return None
    wanted = {re.sub(r"[^a-z0-9 ]", "", w.lower()).strip() for w in wake_words}
    return text if text in wanted and confidence >= min_confidence else None


class SapiWakeDetector:
    def __init__(
        self,
        on_wake: Callable[[str], None],
        wake_words: tuple[str, ...],
        *,
        min_confidence: float = 0.75,
        on_line: Callable[[str], None] | None = None,
    ) -> None:
        self.on_line = on_line
        self.on_wake = on_wake
        self.wake_words = wake_words
        self.min_confidence = min_confidence
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def available() -> bool:
        return sys.platform == "win32" and shutil.which("powershell.exe") is not None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True, name="ScoutSapiWake")
        self._thread.start()

    def stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()

    def _run(self) -> None:
        encoded = base64.b64encode(build_script(self.wake_words).encode("utf-16-le")).decode()
        try:
            self._proc = subprocess.Popen(  # noqa: S603 - fixed program, generated script
                [
                    shutil.which("powershell.exe") or "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-EncodedCommand",
                    encoded,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            logger.warning("wake engine failed to start: %s", exc)
            return
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            if self.on_line is not None:
                self.on_line(line.strip())
            if line.startswith("READY"):
                logger.info("wake engine listening for: %s", ", ".join(self.wake_words))
            elif line.startswith("ERR|"):
                logger.warning("wake engine error: %s", line.strip())
            elif matched := parse_wake_line(line, self.wake_words, self.min_confidence):
                logger.info("wake phrase heard: %s", matched)
                try:
                    self.on_wake(matched)
                except Exception as exc:
                    logger.warning("wake callback failed: %s", exc)
