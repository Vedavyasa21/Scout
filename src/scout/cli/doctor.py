"""`scout doctor`: environment and configuration diagnostics."""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

from rich.table import Table

from scout.cli.render import console, render_error
from scout.config import Settings
from scout.providers import SUPPORTED_PROVIDERS, create_provider
from scout.tools.applications import AppNotFoundError, resolve_application

OK = "ok"
WARN = "warn"
FAIL = "fail"

_ICONS = {OK: "[green]✓[/green]", WARN: "[yellow]![/yellow]", FAIL: "[red]✗[/red]"}


@dataclass
class Check:
    name: str
    status: str
    detail: str


def _check_python() -> Check:
    version = sys.version_info
    if version >= (3, 11):
        return Check("Python version", OK, f"{version.major}.{version.minor}.{version.micro}")
    return Check(
        "Python version",
        FAIL,
        f"{version.major}.{version.minor} found; Scout requires 3.11 or newer",
    )


def _check_provider(settings: Settings) -> Check:
    if settings.provider.lower() in SUPPORTED_PROVIDERS:
        return Check("Provider", OK, settings.provider)
    return Check(
        "Provider",
        FAIL,
        f"'{settings.provider}' is not supported (supported: {', '.join(SUPPORTED_PROVIDERS)})",
    )


def _check_api_key(settings: Settings) -> Check:
    provider = settings.provider.strip().lower()
    if provider == "ollama":
        return Check("API key", OK, "not needed for the local Ollama provider")
    if provider == "groq":
        if settings.groq_key:
            return Check("API key", OK, "Groq key configured (value not displayed)")
        return Check(
            "API key",
            FAIL,
            "missing; set SCOUT_GROQ_API_KEY for SCOUT_PROVIDER=groq",
        )
    if settings.api_key.strip():
        return Check("API key", OK, "configured (value not displayed)")
    return Check(
        "API key",
        FAIL,
        "missing; run `scout init` (or set SCOUT_API_KEY) with your own Gemini key",
    )


def _check_fallback(settings: Settings) -> Check | None:
    """Confirm the local brain is reachable when a fallback is configured."""
    if not settings.fallback_provider:
        return None
    if settings.fallback_provider != "ollama":
        key = settings.groq_key if settings.fallback_provider == "groq" else settings.api_key
        return Check(
            "Backup model",
            OK if key.strip() else WARN,
            f"{settings.fallback_provider} (cloud) "
            + ("takes over when the main one fails" if key.strip() else "has no API key"),
        )
    from scout.connectivity import tcp_probe

    parsed = urlparse(settings.ollama_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 11434
    if tcp_probe(host, port, 1.5):
        return Check(
            "Offline fallback",
            OK,
            f"{settings.fallback_provider} at {host}:{port} · "
            f"model {settings.ollama_model or 'auto (first installed)'}",
        )
    return Check(
        "Offline fallback",
        WARN,
        f"Ollama is not reachable at {host}:{port}; run `ollama serve` to enable offline mode",
    )


def _check_memory(settings: Settings) -> Check:
    if not settings.memory_enabled:
        return Check("Memory", WARN, "disabled by SCOUT_MEMORY_ENABLED=false")
    try:
        from scout.memory import MemoryStore

        stats = MemoryStore(settings.resolved_memory_file).stats()
    except Exception as exc:
        return Check("Memory", FAIL, f"cannot open {settings.resolved_memory_file}: {exc}")
    return Check(
        "Memory",
        OK,
        f"{stats['memories']} notes · {stats['exchanges']} conversations · "
        f"{settings.resolved_memory_file}",
    )


def _check_skills(settings: Settings) -> Check:
    if not settings.skills_enabled:
        return Check("Skills", WARN, "disabled by SCOUT_SKILLS_ENABLED=false")
    from scout.skills import SkillRegistry

    registry = SkillRegistry.load(settings.resolved_skills_dir)
    if not len(registry):
        return Check(
            "Skills",
            WARN,
            f"none found in {settings.resolved_skills_dir}; the agent still works",
        )
    return Check("Skills", OK, f"{len(registry)} installed in {settings.resolved_skills_dir}")


def _check_workspace(settings: Settings) -> Check | None:
    url = settings.google_script_url.strip()
    if not url:
        return None
    if not url.lower().startswith("https://"):
        return Check("Workspace bridge", FAIL, "SCOUT_GOOGLE_SCRIPT_URL must start with https://")
    return Check("Workspace bridge", OK, "configured (run `scout workspace` to test it)")


def _check_speech(settings: Settings) -> Check | None:
    if not settings.speak_replies:
        return None
    if settings.voice_api_url.strip():
        return Check("Spoken replies", OK, "handled by the configured voice API")
    from scout.voice.tts import speech_available

    if speech_available():
        return Check("Spoken replies", OK, "local speech engine found")
    return Check(
        "Spoken replies",
        WARN,
        "SCOUT_SPEAK_REPLIES is on but no local speech engine was found",
    )


def _check_transcription(settings: Settings) -> Check:
    """Report which engine will turn speech into text."""
    if settings.voice_api_url.strip():
        return Check("Transcription", OK, "the configured voice API")
    if settings.stt_provider == "local":
        from scout.voice.vosk_wake import default_model_dir

        if not default_model_dir().is_dir():
            return Check("Transcription", WARN, "local model missing; run `scout wake-setup`")
        return Check("Transcription", OK, "offline Vosk model (SCOUT_STT_PROVIDER=local)")
    provider = settings.provider.strip().lower()
    if settings.stt_provider == "gemini":
        return Check("Transcription", OK, f"{provider} (SCOUT_STT_PROVIDER=gemini)")
    if provider == "groq":
        return Check("Transcription", OK, f"Groq · {settings.groq_stt_model}")
    if settings.groq_key:
        return Check(
            "Transcription",
            OK,
            f"Groq · {settings.groq_stt_model} (falls back to {provider})",
        )
    if settings.stt_provider == "groq":
        return Check(
            "Transcription",
            WARN,
            "SCOUT_STT_PROVIDER=groq but SCOUT_GROQ_API_KEY is empty; using the primary provider",
        )
    return Check("Transcription", OK, f"{provider} (no Groq key configured)")


def _check_wake(settings: Settings) -> Check:
    """Which engine will hear the wake phrase; never claims one that cannot work."""
    from scout.voice.sapi_wake import SapiWakeDetector
    from scout.voice.vosk_wake import VoskWakeDetector

    words = ", ".join(settings.wake_words)
    if VoskWakeDetector(lambda *_: None, tuple(settings.wake_words)).available():
        return Check("Wake word", OK, f"Vosk offline · {words}")
    if SapiWakeDetector.available():
        return Check("Wake word", WARN, "Windows speech only; run `scout wake-setup` for Vosk")
    if settings.wake_cloud_fallback:
        return Check("Wake word", WARN, "cloud fallback only (sends ambient audio)")
    return Check("Wake word", FAIL, "no engine; run `scout wake-setup` (hotkey still works)")


def _check_voice_api(settings: Settings) -> Check | None:
    """Report the optional cloud voice API without making a paid request."""
    url = settings.voice_api_url.strip()
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return Check(
            "Voice API",
            FAIL,
            "SCOUT_VOICE_API_URL must be a full http:// or https:// base URL",
        )
    detail = f"{parsed.scheme}://{parsed.hostname} · TTS {settings.voice_api_tts_path}"
    detail += f" · STT {settings.voice_api_stt_path}"
    detail += f" · voice {settings.voice_api_voice or 'provider default'}"
    if not settings.voice_api_key.strip():
        detail += " · no key (fine for a local service)"
    return Check("Voice API", OK, detail)


def _check_sdk(settings: Settings) -> Check:
    installed = importlib.util.find_spec("google.genai") is not None
    if installed:
        return Check("google-genai SDK", OK, "installed")
    if settings.provider.strip().lower() == "ollama" and not settings.fallback_provider:
        return Check("google-genai SDK", OK, "not needed for the local provider")
    if settings.provider.strip().lower() == "groq":
        return Check("google-genai SDK", OK, "not needed for the Groq provider")
    return Check("google-genai SDK", FAIL, "not installed; run pip install -e '.[dev]'")


def _check_workspaces(settings: Settings) -> list[Check]:
    checks: list[Check] = []
    writable = 0
    for workspace in settings.workspaces:
        if not workspace.is_dir():
            checks.append(Check("Workspace", FAIL, f"{workspace} is not a directory"))
            continue
        readable = os.access(workspace, os.R_OK)
        can_write = os.access(workspace, os.W_OK)
        writable += int(can_write)
        checks.append(
            Check(
                "Workspace",
                OK if readable else WARN,
                f"{workspace} (readable={readable}, writable={can_write})",
            )
        )
    if not writable:
        checks.append(
            Check("Workspace writes", WARN, "no workspace is writable; write tools will fail")
        )
    return checks


def _check_access(settings: Settings) -> Check:
    """Full access is convenient but removes most of the human approval gate."""
    if settings.full_access:
        return Check(
            "Tool approvals",
            WARN,
            "SCOUT_FULL_ACCESS=true: only deleting, overwriting, running commands and "
            "sending ask first; set it to false to be asked about every change",
        )
    return Check("Tool approvals", OK, "WRITE/EXECUTE/HIGH_RISK actions ask first")


def _check_log(settings: Settings) -> Check:
    path = settings.resolved_log_file
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8"):
            pass
    except OSError as exc:
        return Check("Log file", WARN, f"cannot write {path}: {exc}")
    return Check("Log file", OK, str(path))


def _check_apps(settings: Settings) -> Check:
    found: list[str] = []
    missing: list[str] = []
    for app in settings.allowed_apps:
        try:
            resolve_application(app, settings.allowed_apps)
        except AppNotFoundError:
            missing.append(app)
        else:
            found.append(app)
    if not found:
        return Check("Allowlisted apps", WARN, "none found; launching is unavailable")
    detail = f"{len(found)} found"
    if missing:
        detail += f" · not on this system: {', '.join(missing)}"
    return Check("Allowlisted apps", OK, detail)


def _check_api(settings: Settings) -> Check:
    if settings.provider.strip().lower() == "ollama":
        try:
            from scout.providers.ollama import OllamaProvider

            text = OllamaProvider(
                model=settings.ollama_model, base_url=settings.ollama_url
            ).verify()
        except Exception as exc:
            return Check("API round trip", FAIL, str(exc))
        return Check("API round trip", OK, f"local model replied: {text[:40] or '(empty)'}")
    try:
        provider = create_provider(settings)
        text = provider.verify()
    except Exception as exc:
        primary_error = str(exc)
    else:
        return Check("API round trip", OK, f"model replied: {text[:40] or '(empty)'}")

    if settings.fallback_provider:
        from scout.providers import _build

        try:
            backup = _build(settings, settings.fallback_provider).verify()
        except Exception as fallback_error:
            return Check(
                "API round trip",
                FAIL,
                f"cloud failed ({primary_error}); the backup also failed ({fallback_error})",
            )
        return Check(
            "API round trip",
            WARN,
            f"cloud failed ({primary_error}); the backup replied: {backup[:40] or '(empty)'}",
        )
    return Check("API round trip", FAIL, primary_error)


def run_doctor(settings: Settings, check_api: bool = False) -> int:
    """Run diagnostics and return a process exit code."""
    checks = [
        _check_python(),
        _check_provider(settings),
        _check_api_key(settings),
        _check_sdk(settings),
        *_check_workspaces(settings),
        _check_access(settings),
        _check_log(settings),
        _check_apps(settings),
        _check_memory(settings),
        _check_skills(settings),
    ]
    for optional in (
        _check_fallback(settings),
        _check_workspace(settings),
        _check_voice_api(settings),
        _check_transcription(settings),
        _check_wake(settings),
        _check_speech(settings),
    ):
        if optional is not None:
            checks.append(optional)
    if check_api:
        if not settings.api_key.strip():
            checks.append(Check("API round trip", FAIL, "skipped: no API key configured"))
        else:
            with console.status("[dim]contacting provider…[/dim]", spinner="dots"):
                checks.append(_check_api(settings))

    table = Table(title="scout doctor", header_style="bold cyan", expand=False)
    table.add_column("status", justify="center")
    table.add_column("check", style="bold")
    table.add_column("detail")
    for check in checks:
        table.add_row(_ICONS[check.status], check.name, check.detail)
    console.print(table)

    failures = [check for check in checks if check.status == FAIL]
    warnings = [check for check in checks if check.status == WARN]
    if failures:
        render_error(f"{len(failures)} check(s) failed, {len(warnings)} warning(s)")
        return 1
    console.print(
        "[green]All checks passed.[/green]"
        + (f" [yellow]{len(warnings)} warning(s).[/yellow]" if warnings else "")
    )
    return 0
