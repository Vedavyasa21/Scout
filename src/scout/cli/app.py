"""Typer application: commands, interactive session and progress rendering."""

from __future__ import annotations

import contextlib
import os
import platform
import sys
import time
from pathlib import Path

import typer
from rich.table import Table

from scout import __version__
from scout.agent import Agent, AgentCancelled, AgentHooks
from scout.cli.approval import RichApprover
from scout.cli.doctor import run_doctor
from scout.cli.render import (
    console,
    print_banner,
    render_answer,
    render_error,
    render_model_call,
    render_tool_result,
    render_tool_start,
    render_tools_table,
)
from scout.cli.streaming import StreamRenderer, render_streamed_footer, run_streaming
from scout.config import (
    ConfigurationError,
    Settings,
    global_env_file,
    load_settings,
    save_api_key,
)
from scout.logging import configure_logging
from scout.providers import ModelProvider, ProviderError, Turn, UserTurn, create_provider
from scout.security.audit import AuditLedger
from scout.security.policy import AllowAllApprover
from scout.tools import build_registry
from scout.voice import VoiceError, record_wav
from scout.voice.service import speak_reply, stop_speaking, transcribe_recording

app = typer.Typer(
    name="scout",
    help="Scout - a secure CLI AI agent for your computer.",
    add_completion=False,
    no_args_is_help=False,
    invoke_without_command=True,
    rich_markup_mode="rich",
)

MAX_HISTORY_TURNS = 40


def _transcription_label(settings: Settings) -> str:
    """Human-readable engine name for `scout config`."""
    if settings.voice_api_url.strip():
        return "voice API"
    if settings.provider.strip().lower() == "groq":
        return f"groq ({settings.groq_stt_model})"
    if settings.stt_provider != "gemini" and settings.groq_key:
        return f"groq ({settings.groq_stt_model}) → {settings.provider} fallback"
    return f"{settings.provider} ({settings.transcription_model})"


def _fail(message: str) -> None:
    render_error(message)
    raise typer.Exit(1)


def _prompt_for_key(settings: Settings) -> Settings:
    """First-run onboarding: ask for the user's own key and store it per user."""
    if not sys.stdin.isatty():
        _fail(
            "No API key configured. Run `scout init` first, or set SCOUT_API_KEY. "
            "Get a key at https://aistudio.google.com/apikey"
        )
    console.print(
        "[bold cyan]Scout needs your own Gemini API key.[/bold cyan]\n"
        "[dim]Create one at https://aistudio.google.com/apikey — it is stored only "
        "on this computer and is never sent anywhere except Google.[/dim]"
    )
    key = typer.prompt("Paste your Gemini API key", hide_input=True)
    if not key.strip():
        _fail("No API key entered. Run `scout init` when you have one.")
    try:
        path = save_api_key(key)
    except ConfigurationError as exc:
        _fail(str(exc))
    where = "Windows Credential Manager" if path is None else str(path)
    console.print(f"[green]Saved[/green] your key to [bold]{where}[/bold]\n")
    return settings.model_copy(update={"api_key": key.strip()})


def _load(*, prompt_for_key: bool = True) -> Settings:
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        _fail(str(exc))
    configure_logging(settings)
    provider = settings.provider.strip().lower()
    # Groq and Ollama do not use the Gemini key. A Groq-only install must not be
    # forced through the Gemini onboarding prompt.
    if prompt_for_key and not settings.api_key.strip() and provider not in {"ollama", "groq"}:
        settings = _prompt_for_key(settings)
    return settings


def _build_agent(settings: Settings, hooks: AgentHooks) -> tuple[Agent, ModelProvider]:
    try:
        provider = create_provider(settings)
    except ConfigurationError as exc:
        _fail(str(exc))
    except ProviderError as exc:
        _fail(str(exc))
    registry = build_registry()
    if settings.full_access:
        console.print(
            "[bold yellow]Warning:[/bold yellow] full access is enabled by configuration; "
            "WRITE/EXECUTE/HIGH_RISK tools run without confirmation. "
            "Set SCOUT_FULL_ACCESS=false to restore approvals.\n"
        )
    approver = (
        AllowAllApprover() if getattr(settings, "full_access", False) else RichApprover(console)
    )
    agent = Agent(
        provider=provider,
        registry=registry,
        settings=settings,
        hooks=hooks,
        approver=approver,
    )
    return agent, provider


def _speak_if_enabled(settings: Settings, text: str) -> None:
    """Speak the final answer with the configured engine when opted in."""
    if not settings.speak_replies:
        return
    if not speak_reply(settings, text):
        console.print("[dim]speech engine unavailable[/dim]")


def _trim_history(turns: list[Turn]) -> list[Turn]:
    trimmed = turns[-MAX_HISTORY_TURNS:]
    while trimmed and not isinstance(trimmed[0], UserTurn):
        trimmed.pop(0)
    return trimmed


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    version: bool = typer.Option(
        False, "--version", "-V", is_eager=True, help="Show the Scout version and exit."
    ),
) -> None:
    """Start an interactive session when no subcommand is given."""
    if version:
        console.print(f"scout v{__version__}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        interactive()


@app.command()
def ask(
    request: str = typer.Argument(..., help="Natural-language request for Scout."),
) -> None:
    """Run one request and print the result."""
    if not request.strip():
        _fail("The request is empty.")

    settings = _load()
    hooks = AgentHooks(
        on_model_call=render_model_call,
        on_tool_start=render_tool_start,
        on_tool_result=render_tool_result,
    )
    agent, provider = _build_agent(settings, hooks)

    streamer = StreamRenderer(console)
    try:
        result = run_streaming(agent, request, streamer=streamer)
    except ProviderError as exc:
        _fail(str(exc))
    except AgentCancelled:
        console.print("[yellow]stopped[/yellow]")
        raise typer.Exit(130) from None
    except KeyboardInterrupt:
        console.print("\n[dim]interrupted[/dim]")
        raise typer.Exit(130) from None

    if streamer.streamed:
        render_streamed_footer(console, result)
    else:
        render_answer(
            result.text,
            duration_ms=result.duration_ms,
            model_ms=result.model_ms,
            tools=result.succeeded_tools,
        )
    _speak_if_enabled(settings, result.text)
    if not result.completed:
        raise typer.Exit(1)


@app.command()
def init(
    check: bool = typer.Option(
        True, "--check/--no-check", help="Verify the key with one small provider request."
    ),
) -> None:
    """Save your own Gemini API key in a per-user config file (safe for open source)."""
    settings = _load(prompt_for_key=False)
    console.print(
        "[bold cyan]Set up Scout[/bold cyan]\n"
        "[dim]Scout is open source and never ships a shared key. Use your own from "
        "https://aistudio.google.com/apikey[/dim]"
    )
    existing = bool(settings.api_key.strip())
    if existing:
        console.print("[dim]A key is already configured. Press Enter to keep it.[/dim]")
    key = typer.prompt(
        "Paste your Gemini API key", hide_input=True, default="", show_default=False
    ).strip()
    if key:
        try:
            path = save_api_key(key)
        except ConfigurationError as exc:
            _fail(str(exc))
        settings = settings.model_copy(update={"api_key": key})
        where = "Windows Credential Manager" if path is None else str(path)
        console.print(f"[green]Saved[/green] your key to [bold]{where}[/bold]")
    elif existing:
        console.print("[dim]Keeping the existing key.[/dim]")
    else:
        _fail("No API key entered. Run `scout init` again when you have one.")

    if not check:
        return
    try:
        provider = create_provider(settings)
        text = provider.verify()
    except (ConfigurationError, ProviderError) as exc:
        _fail(f"The key was saved, but the check failed: {exc}")
    console.print(
        f"[green]Your key works.[/green] [dim]model replied: {text[:40] or '(empty)'}[/dim]\n"
        "[dim]Next: `scout` to chat, `scout voice` to talk, `scout overlay` for the icon.[/dim]"
    )


@app.command()
def status() -> None:
    """Show provider, model and workspace configuration."""
    settings = _load(prompt_for_key=False)
    registry = build_registry()

    table = Table(title=f"scout v{__version__}", header_style="bold cyan", show_header=False)
    table.add_column("key", style="bold")
    table.add_column("value")
    from scout.skills import SkillRegistry

    table.add_row("provider", settings.provider)
    table.add_row("model", settings.model)
    table.add_row(
        "offline fallback",
        f"{settings.fallback_provider} ({settings.ollama_model or 'first installed model'})"
        if settings.fallback_provider
        else "[dim]disabled[/dim]",
    )
    table.add_row("api key", "configured" if settings.api_key.strip() else "[red]missing[/red]")
    table.add_row(
        "memory",
        f"{settings.resolved_memory_file}" if settings.memory_enabled else "[dim]disabled[/dim]",
    )
    table.add_row(
        "skills",
        str(len(SkillRegistry.load(settings.resolved_skills_dir)))
        if settings.skills_enabled
        else "[dim]disabled[/dim]",
    )
    table.add_row(
        "workspace bridge",
        "[green]configured[/green]"
        if settings.google_script_url.strip()
        else "[dim]not configured[/dim]",
    )
    table.add_row("tools", str(len(registry)))
    table.add_row("step limit", str(settings.max_tool_steps))
    table.add_row(
        "full access",
        "[red]enabled (approvals bypassed)[/red]"
        if settings.full_access
        else "[green]prompted[/green]",
    )
    table.add_row("workspaces", "\n".join(str(w) for w in settings.workspaces))
    table.add_row("log file", str(settings.resolved_log_file))
    table.add_row("audit file", str(settings.resolved_audit_file))
    table.add_row("python", platform.python_version())
    table.add_row("platform", f"{platform.system()} {platform.release()}")
    console.print(table)


@app.command(name="wake-setup")
def wake_setup() -> None:
    """Download the small offline speech model used for wake phrases (about 40 MB, once)."""
    from scout.voice.vosk_wake import download_model

    def progress(done: int, total: int) -> None:
        if total:
            console.print(f"\r{done * 100 // total}%", end="")

    path = download_model(progress=progress)
    console.print(f"\nWake model ready: {path}")


@app.command(name="wake-test")
def wake_test(
    seconds: int = typer.Option(20, min=5, max=120),
    list_devices: bool = typer.Option(False, "--list", help="List microphones and exit."),
) -> None:
    """Listen for the wake phrases and print what the engine hears (for troubleshooting)."""
    import time

    if list_devices:
        import sounddevice as sd

        for index, dev in enumerate(sd.query_devices()):
            if dev["max_input_channels"] > 0:
                console.print(f"{index}: {dev['name']}")
        console.print("Set SCOUT_MIC_DEVICE to an index or part of a name.")
        return

    from scout.voice.sapi_wake import SapiWakeDetector
    from scout.voice.vosk_wake import VoskWakeDetector

    settings = _load(prompt_for_key=False)
    words = tuple(settings.wake_words)
    show = lambda line: line and console.print(f"[dim]engine: {line}[/dim]")  # noqa: E731
    on_wake = lambda phrase, *_: console.print(f"[green]WAKE:[/green] {phrase}")  # noqa: E731
    from scout.voice import mic_device

    detector = VoskWakeDetector(
        on_wake,
        words,
        min_confidence=min(settings.wake_min_confidence, 0.7),
        on_line=show,
        device=mic_device(settings.mic_device),
    )
    if detector.available():
        console.print("Engine: Vosk (offline)")
    elif SapiWakeDetector.available():
        console.print("Engine: Windows speech (run `scout wake-setup` for the better engine)")
        detector = SapiWakeDetector(
            on_wake, words, min_confidence=settings.wake_min_confidence, on_line=show
        )
    else:
        _fail("No wake engine available. Run `scout wake-setup`.")
    console.print(f"Say one of: {', '.join(words)}  (listening {seconds}s)")
    detector.start()
    time.sleep(seconds)
    detector.stop()


@app.command()
def autostart(
    action: str = typer.Argument("status", help="on, off or status"),
) -> None:
    """Start Scout's overlay and wake word at Windows sign-in (current user only)."""
    if sys.platform != "win32":
        _fail("autostart is only available on Windows.")
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    # At sign-in the working directory is not this folder, so the project's .env
    # (keys, wake words) would be missed without naming it.
    command = (
        f'"{pythonw if pythonw.exists() else sys.executable}" -m scout overlay'
        f' --project-dir "{Path.cwd()}"'
    )
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_ALL_ACCESS) as key:
        if action == "on":
            winreg.SetValueEx(key, "Scout", 0, winreg.REG_SZ, command)
            console.print("Scout will start at sign-in. Say a wake phrase or press Ctrl+Alt+S.")
        elif action == "off":
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(key, "Scout")
            console.print("Scout will no longer start at sign-in.")
        else:
            try:
                console.print(f"On: {winreg.QueryValueEx(key, 'Scout')[0]}")
            except FileNotFoundError:
                console.print("Off")


@app.command()
def tools() -> None:
    """List every registered tool and its permission level."""
    _load(prompt_for_key=False)
    render_tools_table(build_registry().all())


@app.command()
def audit(
    limit: int = typer.Option(20, "--limit", min=1, max=500, help="Number of recent records."),
) -> None:
    """Show recent approval and tool-execution audit records."""
    settings = _load(prompt_for_key=False)
    records = AuditLedger(settings.resolved_audit_file, enabled=settings.audit_enabled).read_recent(
        limit
    )
    if not records:
        console.print(f"[dim]No audit records yet at {settings.resolved_audit_file}[/dim]")
        return
    table = Table(title="scout audit", header_style="bold cyan")
    for column in ("time", "event", "tool", "decision", "ok", "detail"):
        table.add_column(column)
    for record in records:
        table.add_row(
            str(record.get("ts", ""))[11:19],
            str(record.get("event", "")),
            str(record.get("tool", "")),
            str(record.get("decision", "")),
            "" if "ok" not in record else ("yes" if record.get("ok") else "no"),
            str(record.get("error", record.get("reason", "")))[:70],
        )
    console.print(table)


@app.command(name="config")
def show_config() -> None:
    """Show the resolved configuration with secrets masked."""
    settings = _load(prompt_for_key=False)

    table = Table(title="scout configuration", header_style="bold cyan", show_header=False)
    table.add_column("key", style="bold")
    table.add_column("value")
    rows = {
        "provider": settings.provider,
        "model": settings.model,
        "groq model": settings.groq_model,
        "transcription": _transcription_label(settings),
        "groq STT model": settings.groq_stt_model,
        "groq key": "configured" if settings.groq_key else "none",
        "offline fallback": settings.fallback_provider or "disabled",
        "ollama url": settings.ollama_url,
        "ollama model": settings.ollama_model or "auto (first installed)",
        "category routing": "enabled" if settings.category_routing else "disabled",
        "memory": str(settings.resolved_memory_file) if settings.memory_enabled else "disabled",
        "skills dir": str(settings.resolved_skills_dir) if settings.skills_enabled else "disabled",
        "workspace bridge": "configured" if settings.google_script_url.strip() else "missing",
        "spoken replies": "enabled" if settings.speak_replies else "disabled",
        "speech voice": settings.speech_voice or "system default",
        "voice api": settings.voice_api_url or "not configured (Gemini + OS voice)",
        "voice api voice": settings.voice_api_voice or "provider default",
        "voice api key": "configured" if settings.voice_api_key.strip() else "none",
        "monitor": "enabled" if settings.monitor_enabled else "disabled",
        "api key": "configured" if settings.api_key.strip() else "[red]missing[/red]",
        "user config": str(global_env_file()),
        "full access": "enabled" if settings.full_access else "disabled",
        "max tool steps": str(settings.max_tool_steps),
        "thinking budget": "default"
        if settings.thinking_budget < 0
        else str(settings.thinking_budget),
        "tool timeout (s)": str(settings.tool_timeout),
        "request timeout (s)": str(settings.request_timeout),
        "log level": settings.log_level,
        "log file": str(settings.resolved_log_file),
        "audit file": str(settings.resolved_audit_file),
        "denied tools": ", ".join(settings.denied_tools) or "none",
        "auto-approved tools": ", ".join(settings.auto_approve_tools) or "none",
        "egress allowlist": ", ".join(settings.egress_allowlist) or "any http(s) host",
        "shell allowlist": ", ".join(settings.shell_allowed_commands) or "built-in developer set",
        "shell timeout (s)": str(settings.shell_timeout),
        "image model": settings.image_model,
        "workspaces": "\n".join(str(w) for w in settings.workspaces),
        "allowed apps": ", ".join(sorted(settings.allowed_apps)),
    }
    for key, value in rows.items():
        table.add_row(key, value)
    console.print(table)


@app.command()
def doctor(
    check_api: bool = typer.Option(
        False, "--check-api", help="Also make a minimal request to the configured provider."
    ),
) -> None:
    """Diagnose installation, configuration and connectivity."""
    settings = _load(prompt_for_key=False)
    raise typer.Exit(run_doctor(settings, check_api=check_api))


@app.command()
def voice() -> None:
    """Talk to Scout: record a spoken request, transcribe it, then run it."""
    settings = _load()
    hooks = AgentHooks(
        on_model_call=render_model_call,
        on_tool_start=render_tool_start,
        on_tool_result=render_tool_result,
    )
    agent, provider = _build_agent(settings, hooks)

    console.print(
        "[bold cyan]Voice mode[/bold cyan] [dim]· speak after the prompt · say 'exit' to stop · say 'mute voice' or 'voiceover on' to toggle spoken replies[/dim]"
    )
    history: list[Turn] = []
    speak_enabled = settings.speak_replies
    while True:
        stop_speaking()
        console.print("[dim]listening…[/dim]")
        try:
            recording = record_wav(
                max_seconds=settings.voice_max_seconds,
                silence_seconds=settings.voice_silence_seconds,
            )
        except VoiceError as exc:
            _fail(str(exc))
        except KeyboardInterrupt:
            console.print("\n[dim]stopped[/dim]")
            break
        if recording is None:
            console.print("[yellow]heard nothing[/yellow] [dim](try again)[/dim]")
            continue

        try:
            text = transcribe_recording(settings, provider, recording)
        except ProviderError as exc:
            render_error(str(exc))
            continue
        console.print(f"[bold cyan]you[/bold cyan] [dim]›[/dim] {text}")
        spoken_cmd = text.strip().lower().rstrip(".!?")
        if spoken_cmd in {"exit", "quit", "stop listening", "goodbye"}:
            break
        if spoken_cmd in {"mute voice", "voiceover off", "stop speaking", "quiet mode"}:
            speak_enabled = False
            console.print("[dim]voiceover muted[/dim]")
            continue
        if spoken_cmd in {"voiceover on", "unmute voice", "speak replies"}:
            speak_enabled = True
            console.print("[green]voiceover enabled[/green]")
            _speak_if_enabled(
                settings.model_copy(update={"speak_replies": True}), "Voiceover is on."
            )
            continue

        streamer = StreamRenderer(console)
        try:
            result = run_streaming(agent, text, history=history, streamer=streamer)
        except ProviderError as exc:
            render_error(str(exc))
            continue
        except AgentCancelled:
            console.print("[yellow]stopped[/yellow]")
            continue
        except KeyboardInterrupt:
            console.print("\n[dim]interrupted[/dim]")
            continue
        history = _trim_history(list(result.turns))
        if streamer.streamed:
            render_streamed_footer(console, result)
        else:
            render_answer(
                result.text,
                duration_ms=result.duration_ms,
                model_ms=result.model_ms,
                tools=result.succeeded_tools,
            )
        if speak_enabled:
            _speak_if_enabled(settings.model_copy(update={"speak_replies": True}), result.text)


@app.command()
def overlay(
    opacity: float | None = typer.Option(
        None, "--opacity", min=0.3, max=1.0, help="Icon opacity (default from config)."
    ),
    companion: bool = typer.Option(
        True, "--companion/--no-companion", help="Show the Scout character on the desktop."
    ),
    project_dir: str | None = typer.Option(
        None, "--project-dir", help="Folder whose .env to use (set by `scout autostart on`)."
    ),
) -> None:
    """Show the floating Scout icon (click to talk, right-click for menu)."""
    if project_dir and Path(project_dir).is_dir():
        os.chdir(project_dir)
    settings = _load()
    from scout.desktop.overlay import run_overlay

    try:
        run_overlay(settings, opacity=opacity, enable_companion=companion)
    except KeyboardInterrupt:
        console.print("[dim]overlay closed[/dim]")
    except ProviderError as exc:
        _fail(str(exc))
    except ConfigurationError as exc:
        _fail(str(exc))
    except Exception as exc:
        _fail(f"Could not open the overlay: {exc}")


@app.command()
def enable(
    wake_word: bool = typer.Option(
        True,
        "--wake-word/--no-wake-word",
        help="Listen continuously for 'Hey Scout' or custom code.",
    ),
    hotkey: bool = typer.Option(
        True, "--hotkey/--no-hotkey", help="Enable Windows global hotkey Ctrl+Alt+S."
    ),
    opacity: float | None = typer.Option(
        None, "--opacity", min=0.3, max=1.0, help="Overlay opacity."
    ),
    companion: bool = typer.Option(
        True, "--companion/--no-companion", help="Show the Scout character on the desktop."
    ),
) -> None:
    """Enable hands-free Scout assistant mode and launch overlay immediately listening."""
    settings = _load()
    from scout.desktop.overlay import run_overlay
    from scout.voice import trigger_custom_enable_hook

    trigger_custom_enable_hook()

    console.print(
        "[bold cyan]Scout Assistant Enabled[/bold cyan] [dim]· Voice & wake detection active[/dim]\n"
        "[dim]• Press [bold]Ctrl+Alt+S[/bold] anytime to talk (always local)\n"
        "• Wake-word audio stays local unless SCOUT_WAKE_CLOUD_FALLBACK=true\n"
        "• Overlay launched in active listening mode right now[/dim]\n"
    )
    try:
        run_overlay(
            settings,
            opacity=opacity,
            auto_listen=True,
            enable_wake_word=wake_word,
            enable_hotkey=hotkey,
            enable_companion=companion,
        )
    except KeyboardInterrupt:
        console.print("[dim]assistant mode stopped[/dim]")
    except ProviderError as exc:
        _fail(str(exc))
    except ConfigurationError as exc:
        _fail(str(exc))
    except Exception as exc:
        _fail(f"Could not open assistant mode: {exc}")


@app.command()
def memory(
    limit: int = typer.Option(10, "--limit", min=1, max=50, help="Recent notes to show."),
) -> None:
    """Show memory statistics and the most recent durable notes."""
    settings = _load(prompt_for_key=False)
    if not settings.memory_enabled:
        _fail("Memory is disabled. Set SCOUT_MEMORY_ENABLED=true to use it.")
    from scout.memory import MemoryStore

    store = MemoryStore(settings.resolved_memory_file)
    stats = store.stats()
    console.print(
        f"[bold]{stats['memories']}[/bold] notes · "
        f"[bold]{stats['exchanges']}[/bold] conversations · "
        f"[dim]{settings.resolved_memory_file}[/dim]"
    )
    notes = store.recent(limit=limit)
    if not notes:
        console.print("[dim]No durable notes yet. Ask Scout to remember something.[/dim]")
        return
    table = Table(title="recent memory", header_style="bold cyan")
    table.add_column("id", justify="right")
    table.add_column("kind")
    table.add_column("note", overflow="fold")
    table.add_column("saved")
    for note in notes:
        table.add_row(
            str(note["id"]),
            str(note["kind"]),
            str(note["text"])[:160],
            str(note["created_at"])[:16],
        )
    console.print(table)


@app.command()
def remember(
    text: str = typer.Argument(..., help="The note, preference or fact to keep."),
    kind: str = typer.Option("note", "--kind", help="note, preference, fact or task."),
    tags: str = typer.Option("", "--tags", help="Comma-separated keywords."),
) -> None:
    """Save a durable note directly from the shell."""
    settings = _load(prompt_for_key=False)
    if not settings.memory_enabled:
        _fail("Memory is disabled. Set SCOUT_MEMORY_ENABLED=true to use it.")
    from scout.memory import MemoryStore

    try:
        saved = MemoryStore(settings.resolved_memory_file).remember(text, kind=kind, tags=tags)
    except Exception as exc:
        _fail(str(exc))
    verb = "Updated" if saved["duplicate"] else "Saved"
    console.print(f"[green]{verb}[/green] memory #{saved['id']} · [dim]{saved['text'][:120]}[/dim]")


@app.command()
def recall(
    query: str = typer.Argument(..., help="Words to search for."),
    limit: int = typer.Option(5, "--limit", min=1, max=20),
) -> None:
    """Search durable notes and past conversations."""
    settings = _load(prompt_for_key=False)
    if not settings.memory_enabled:
        _fail("Memory is disabled. Set SCOUT_MEMORY_ENABLED=true to use it.")
    from scout.memory import MemoryStore

    store = MemoryStore(settings.resolved_memory_file)
    notes = store.search(query, limit=limit)
    conversations = store.search_exchanges(query, limit=min(limit, 3))
    if not notes and not conversations:
        console.print(f"[dim]No memories matched '{query}'.[/dim]")
        return
    if notes:
        table = Table(title="matching notes", header_style="bold cyan")
        table.add_column("id", justify="right")
        table.add_column("kind")
        table.add_column("note", overflow="fold")
        for note in notes:
            table.add_row(str(note["id"]), str(note["kind"]), str(note["text"])[:200])
        console.print(table)
    for exchange in conversations:
        console.print(
            f"[dim]{str(exchange['created_at'])[:16]}[/dim] "
            f"[bold]you[/bold] {str(exchange['user_text'])[:120]}"
        )
        console.print(f"  [cyan]scout[/cyan] {str(exchange['assistant_text'])[:200]}")


@app.command()
def skills() -> None:
    """List installed markdown skills."""
    settings = _load(prompt_for_key=False)
    from scout.skills import SkillRegistry

    registry = SkillRegistry.load(settings.resolved_skills_dir)
    if not len(registry):
        console.print(
            f"[dim]No skills found in {settings.resolved_skills_dir}. "
            "Add a markdown file with name/description frontmatter.[/dim]"
        )
        return
    table = Table(title="scout skills", header_style="bold cyan")
    table.add_column("name", style="bold")
    table.add_column("description", overflow="fold")
    table.add_column("path", overflow="fold")
    for skill in registry.all():
        table.add_row(skill.name, skill.description, str(skill.path))
    console.print(table)


@app.command()
def workspace() -> None:
    """Check the configured Google Workspace Apps Script bridge."""
    settings = _load(prompt_for_key=False)
    from scout.integrations.google.apps_script import WorkspaceError, bridge_from_settings

    try:
        result = bridge_from_settings(settings).call("ping")
    except WorkspaceError as exc:
        _fail(str(exc))
    console.print(f"[green]Workspace bridge is reachable.[/green] [dim]{result}[/dim]")


@app.command()
def monitor() -> None:
    """Watch the screen for configured keywords and print proactive alerts."""
    settings = _load(prompt_for_key=False)
    if not settings.monitor_keywords:
        _fail(
            "No watched keywords. Set SCOUT_MONITOR_KEYWORDS (comma-separated), "
            "for example SCOUT_MONITOR_KEYWORDS=error,failed,build."
        )
    from scout.monitor import BackgroundMonitor

    watcher = BackgroundMonitor.from_settings(settings)
    console.print(
        f"[bold cyan]Background monitor[/bold cyan] [dim]· every {settings.monitor_interval:.0f}s "
        f"· watching {', '.join(watcher.keywords)} · Ctrl+C to stop[/dim]"
    )

    def on_alert(alert) -> None:
        console.print(
            f"\n[bold yellow]⚡ {alert.title}[/bold yellow] "
            f"[dim](importance {alert.importance}/10 · {alert.reason})[/dim]\n{alert.text}"
        )
        _speak_if_enabled(settings, alert.text)

    watcher.start(on_alert)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        watcher.stop()
        console.print("[dim]monitor stopped[/dim]")


@app.command()
def interactive() -> None:
    """Chat with Scout in a persistent session (default command)."""
    settings = _load()
    hooks = AgentHooks(
        on_model_call=render_model_call,
        on_tool_start=render_tool_start,
        on_tool_result=render_tool_result,
    )
    agent, provider = _build_agent(settings, hooks)
    registry = agent.registry

    console.print()
    print_banner(settings, len(registry))
    console.print("[dim]Type /help for commands, /exit to quit.[/dim]\n")

    history: list[Turn] = []
    speak_enabled = settings.speak_replies
    while True:
        try:
            message = console.input("[bold cyan]you[/bold cyan] [dim]›[/dim] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            break

        if not message:
            continue
        if message.lower() in {"enable", "/enable"}:
            import subprocess

            from scout.voice import trigger_custom_enable_hook

            trigger_custom_enable_hook()
            cmd = [sys.executable, "-m", "scout", "enable"]
            subprocess.Popen(
                cmd,
                creationflags=subprocess.DETACHED_PROCESS if sys.platform == "win32" else 0,
                close_fds=True,
            )
            access_line = (
                "Full access active (tools run without confirmation prompts)"
                if settings.full_access
                else "Approvals enabled (WRITE/EXECUTE actions ask first)"
            )
            console.print(
                "[green]✓ Scout Assistant Mode enabled![/green]\n"
                "[dim]• Overlay started immediately in active listening mode\n"
                "• Press Ctrl+Alt+S anytime to interact; wake audio stays local\n"
                f"• {access_line}[/dim]"
            )
            continue
        if message.startswith("/"):
            command = message.lower()
            if command in {"/exit", "/quit"}:
                stop_speaking()
                break
            if command == "/help":
                console.print(
                    "[dim]/voice  speak a request · /speak  toggle voiceover · /stop  stop speaking · "
                    "/enable  hands-free overlay · /overlay  floating icon · /tools  list tools · "
                    "/clear  clear conversation · /exit  quit[/dim]"
                )
                continue
            if command == "/speak":
                speak_enabled = not speak_enabled
                if not speak_enabled:
                    stop_speaking()
                state = "[green]on[/green]" if speak_enabled else "[dim]off[/dim]"
                console.print(f"voiceover: {state}")
                continue
            if command == "/stop":
                stop_speaking()
                console.print("[dim]stopped speaking[/dim]")
                continue
            if command == "/voice":
                stop_speaking()
                console.print("[dim]listening…[/dim]")
                try:
                    recording = record_wav(
                        max_seconds=settings.voice_max_seconds,
                        silence_seconds=settings.voice_silence_seconds,
                    )
                except VoiceError as exc:
                    render_error(str(exc))
                    continue
                if recording is None:
                    console.print("[yellow]heard nothing[/yellow]")
                    continue
                try:
                    message = transcribe_recording(settings, provider, recording)
                except ProviderError as exc:
                    render_error(str(exc))
                    continue
                console.print(f"[bold cyan]you (voice)[/bold cyan] [dim]›[/dim] {message}")
            elif command == "/overlay":
                import subprocess

                subprocess.Popen(
                    [sys.executable, "-m", "scout", "overlay"],
                    creationflags=subprocess.DETACHED_PROCESS if sys.platform == "win32" else 0,
                    close_fds=True,
                )
                console.print("[green]✓ Scout floating icon activated on your screen.[/green]")
                continue
            elif command == "/tools":
                render_tools_table(registry.all())
                continue
            elif command == "/clear":
                history = []
                console.print("[dim]conversation cleared[/dim]")
                continue
            else:
                console.print(f"[yellow]unknown command:[/yellow] {message} (try /help)")
                continue

        streamer = StreamRenderer(console)
        try:
            result = run_streaming(agent, message, history=history, streamer=streamer)
        except ProviderError as exc:
            render_error(str(exc))
            continue
        except AgentCancelled:
            console.print("[yellow]stopped[/yellow]")
            continue
        except KeyboardInterrupt:
            console.print("\n[dim]interrupted[/dim]")
            continue

        history = _trim_history(list(result.turns))
        if streamer.streamed:
            render_streamed_footer(console, result)
        else:
            render_answer(
                result.text,
                duration_ms=result.duration_ms,
                model_ms=result.model_ms,
                tools=result.succeeded_tools,
            )
        if speak_enabled:
            _speak_if_enabled(settings.model_copy(update={"speak_replies": True}), result.text)


def _configure_stdio() -> None:
    """Use UTF-8 on Windows consoles so Rich glyphs render instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):  # pragma: no cover - best effort only
            continue


def main() -> None:
    """Console-script entry point."""
    _configure_stdio()
    from scout.tools.desktop import prewarm_app_index

    prewarm_app_index()  # background: makes the first "open X" instant
    try:
        app()
    except ConfigurationError as exc:  # defensive: surfaces instead of a traceback
        render_error(str(exc))
        sys.exit(1)
