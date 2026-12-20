"""Configuration models and loading.

Secrets live only in the environment / `.env` file. They are never written to
logs, the database, prompts or error messages.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from typing import Annotated

from platformdirs import user_config_path, user_data_path, user_log_path
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Always "hey ...": single words such as "mulvey" kept firing on ordinary speech.
DEFAULT_WAKE_WORDS = ("hey scout", "hey scott", "hey claude", "hey malvi", "hey mulvey")

APP_NAME = "scout"

DEFAULT_ALLOWED_APPS: tuple[str, ...] = (
    "notepad",
    "calc",
    "mspaint",
    "explorer",
    "code",
    # Browsers are low-risk launches. Websites should still use open_url, but
    # allowlisting the common browsers keeps a direct request from dead-ending.
    "msedge",
    "chrome",
    "firefox",
    "brave",
    "gnome-calculator",
    "xdg-open",
    "gedit",
)

# Whole screenshots are refused when the focused window looks sensitive.
DEFAULT_SCREENSHOT_BLOCKED_TITLES: tuple[str, ...] = (
    "1password",
    "bitwarden",
    "keepass",
    "lastpass",
    "dashlane",
    "authenticator",
    "password manager",
    "online banking",
    "bank account",
)


def _split_csv(value: object) -> object:
    """Accept comma-separated strings for list fields."""
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return value


class Settings(BaseSettings):
    """Validated application settings loaded from env / `.env`."""

    model_config = SettingsConfigDict(
        env_prefix="SCOUT_",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    provider: str = "gemini"
    api_key: str = ""

    # Groq: optional fast cloud brain and/or hosted Whisper transcription.
    # SCOUT_STT_PROVIDER=auto uses Groq for listening when a key is present,
    # otherwise the primary provider. "groq" forces it; "gemini" disables it.
    groq_api_key: str = ""
    groq_model: str = "llama-3.3-70b-versatile"
    groq_stt_model: str = "whisper-large-v3"
    groq_base_url: str = "https://api.groq.com/openai/v1"
    stt_provider: str = "auto"
    # Language you speak to Scout (ISO code). Naming it stops Whisper from guessing
    # another language on short commands; empty detects it every time.
    stt_language: str = "en"
    # Flash-lite answers tool-call turns in ~1s; larger Flash models take 9-70s.
    model: str = "gemini-3.5-flash-lite"
    # -1 leaves the provider default. 0 disables thinking on models that allow it
    # (3.5 flash-lite rejects 0 and costs an extra retry, so leave it at -1).
    thinking_budget: int = Field(default=-1, ge=-1, le=32768)
    # Empty uses the provider default, which measured fastest on 3.5 flash-lite.
    # Set minimal/low/medium/high to request explicit thinking.
    thinking_level: str = ""

    max_tool_steps: int = Field(default=24, ge=1, le=60)
    # Scout's own browser window; False lets you watch it work.
    browser_headless: bool = False
    # Plain "open X" commands skip the model and launch directly.
    fast_path: bool = True
    tool_timeout: float = Field(default=60.0, gt=0, le=600)
    request_timeout: float = Field(default=120.0, gt=0, le=600)
    max_retries: int = Field(default=2, ge=0, le=5)

    workspaces: Annotated[list[Path], NoDecode] = Field(default_factory=list)
    allowed_apps: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_APPS)
    )

    voice_model: str = ""  # empty = use `model`
    voice_max_seconds: float = Field(default=15.0, gt=1.0, le=60.0)
    # The pause that ends a spoken request. Raise it if Scout cuts you off.
    voice_silence_seconds: float = Field(default=0.9, gt=0.3, le=5.0)
    overlay_opacity: float = Field(default=0.65, ge=0.3, le=1.0)
    overlay_label: str = Field(default="scout", max_length=60)
    full_access: bool = Field(
        default=False,
        description=(
            "When true, bypasses manual tool approval checks. Disabled by default; "
            "enable only for fully trusted, non-interactive automation."
        ),
    )
    # Hard-deny wins over full access; auto-approve skips the prompt only.
    denied_tools: Annotated[list[str], NoDecode] = Field(default_factory=list)
    auto_approve_tools: Annotated[list[str], NoDecode] = Field(default_factory=list)
    egress_allowlist: Annotated[list[str], NoDecode] = Field(default_factory=list)

    audit_enabled: bool = True
    audit_file: Path | None = None

    screenshot_blocked_titles: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_SCREENSHOT_BLOCKED_TITLES)
    )
    screenshot_retention_days: int = Field(default=7, ge=0, le=365)
    screenshot_max_files: int = Field(default=50, ge=0, le=1000)

    # Cloud wake-word audio is opt-in; hotkey/custom local detectors still work.
    wake_cloud_fallback: bool = False
    # Offline wake phrases (SCOUT_WAKE_WORDS, comma separated). The one list both
    # wake engines use; "scott" covers how the model often hears "Scout".
    wake_words: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_WAKE_WORDS)
    )
    # Microphone for wake word and voice input: an index or part of its name
    # (see `scout wake-test --list`). Empty uses the Windows default input.
    mic_device: str = ""
    wake_min_confidence: float = Field(default=0.75, ge=0.3, le=0.99)

    # Hybrid brain: keep working when the cloud is unreachable.
    fallback_provider: str = ""  # "ollama" enables the local fallback
    ollama_url: str = "http://localhost:11434"
    # Empty means "use the first model already installed in Ollama". Scout
    # never downloads a model.
    ollama_model: str = ""
    connectivity_check_seconds: float = Field(default=30.0, ge=5, le=3600)
    connectivity_host: str = "generativelanguage.googleapis.com"
    connectivity_port: int = Field(default=443, ge=1, le=65535)

    # One dispatcher per category keeps the tool list small on every turn.
    category_routing: bool = True

    # Two-tier memory: session turns live in process, durable notes in SQLite.
    memory_enabled: bool = True
    memory_file: Path | None = None
    memory_recall_limit: int = Field(default=4, ge=0, le=20)

    # Reusable markdown skills (frontmatter + instructions).
    skills_enabled: bool = True
    skills_dir: Path | None = None

    # Google Workspace through a deployed Apps Script web app (no OAuth server).
    google_script_url: str = ""
    google_script_token: str = ""

    # Protected command execution: empty means the built-in developer allowlist.
    # A single "*" entry allows any program on PATH (explicit opt-in).
    shell_allowed_commands: Annotated[list[str], NoDecode] = Field(default_factory=list)
    shell_timeout: float = Field(default=120.0, gt=0, le=600)

    # Image generation reuses the Gemini key; the model is configurable because
    # image-capable model names change between releases.
    image_model: str = "gemini-2.5-flash-image"

    # Spoken replies use the OS speech engine; off by default.
    speak_replies: bool = False
    speech_rate: int = Field(default=0, ge=-10, le=10)
    speech_voice: str = ""

    # Optional cloud voice API for both transcription and speech. Empty URL
    # keeps the local path (Gemini audio input + OS speech engine). The default
    # routes follow the OpenAI-compatible /audio/transcriptions and /audio/speech
    # contract; both are configurable for a service with different paths.
    voice_api_url: str = ""
    voice_api_key: str = ""
    voice_api_voice: str = ""
    voice_api_tts_model: str = ""
    voice_api_stt_model: str = ""
    voice_api_stt_path: str = "/audio/transcriptions"
    voice_api_tts_path: str = "/audio/speech"
    voice_api_timeout: float = Field(default=30.0, gt=0, le=180)

    # Proactive background monitor: opt-in, deterministic keyword watch.
    monitor_enabled: bool = False
    monitor_interval: float = Field(default=30.0, ge=5, le=3600)
    monitor_keywords: Annotated[list[str], NoDecode] = Field(default_factory=list)
    monitor_threshold: int = Field(default=8, ge=1, le=10)
    monitor_ocr: bool = True

    log_level: str = "INFO"
    log_file: Path | None = None

    @field_validator(
        "workspaces",
        "allowed_apps",
        "denied_tools",
        "auto_approve_tools",
        "egress_allowlist",
        "screenshot_blocked_titles",
        "monitor_keywords",
        "wake_words",
        "shell_allowed_commands",
        mode="before",
    )
    @classmethod
    def _parse_csv(cls, value: object) -> object:
        return _split_csv(value)

    @field_validator("thinking_level")
    @classmethod
    def _check_thinking_level(cls, value: str) -> str:
        level = value.strip().lower()
        allowed = {"", "minimal", "low", "medium", "high"}
        if level not in allowed:
            raise ValueError(f"thinking_level must be one of {sorted(allowed)}")
        return level

    @field_validator("fallback_provider")
    @classmethod
    def _check_fallback(cls, value: str) -> str:
        provider = value.strip().lower()
        allowed = {"", "ollama", "gemini", "groq"}
        if provider not in allowed:
            raise ValueError(f"fallback_provider must be one of {sorted(allowed)}")
        return provider

    @field_validator("stt_provider")
    @classmethod
    def _check_stt_provider(cls, value: str) -> str:
        provider = value.strip().lower()
        allowed = {"auto", "groq", "gemini"}
        if provider not in allowed:
            raise ValueError(f"stt_provider must be one of {sorted(allowed)}")
        return provider

    @field_validator("log_level")
    @classmethod
    def _upper_level(cls, value: str) -> str:
        level = value.upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if level not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}")
        return level

    @model_validator(mode="after")
    def _default_workspaces(self) -> Settings:
        if not self.workspaces:
            self.workspaces = [Path.home()]
        resolved: list[Path] = []
        for workspace in self.workspaces:
            path = workspace.expanduser()
            try:
                resolved.append(path.resolve(strict=True))
            except OSError as exc:
                raise ValueError(f"workspace does not exist: {path}") from exc
            if not path.is_dir():
                raise ValueError(f"workspace is not a directory: {path}")
        self.workspaces = resolved
        return self

    @property
    def data_dir(self) -> Path:
        path = user_data_path(APP_NAME, appauthor=False)
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def resolved_log_file(self) -> Path:
        if self.log_file:
            path = self.log_file.expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            return path
        path = user_log_path(APP_NAME, appauthor=False) / "scout.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def resolved_audit_file(self) -> Path:
        """Durable approval/tool ledger, separate from rotating diagnostics."""
        if self.audit_file:
            path = self.audit_file.expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            return path
        return self.data_dir / "audit.jsonl"

    @property
    def resolved_memory_file(self) -> Path:
        """SQLite store for durable notes and conversation recall."""
        if self.memory_file:
            return self.memory_file.expanduser()
        return self.data_dir / "memory.db"

    @property
    def resolved_skills_dir(self) -> Path:
        """Bundled skills first, then the per-user skills directory."""
        if self.skills_dir:
            return self.skills_dir.expanduser()
        bundled = Path(__file__).resolve().parents[3] / "skills"
        if bundled.is_dir():
            return bundled
        return self.data_dir / "skills"

    @property
    def transcription_model(self) -> str:
        return self.voice_model.strip() or self.model

    @property
    def groq_key(self) -> str:
        """Groq's own key. Never reuse the Gemini key for a different vendor."""
        return self.groq_api_key.strip()

    def require_api_key(self) -> str:
        if not self.api_key.strip():
            raise MissingCredentialError(
                "No API key configured. Run `scout init` to store your own Gemini "
                "key in Windows Credential Manager (or the per-user config), or set "
                "SCOUT_API_KEY in the environment."
            )
        return self.api_key.strip()


class ConfigurationError(Exception):
    """Raised for user-facing configuration problems."""


class MissingCredentialError(ConfigurationError):
    """Raised when a required credential is absent. Never carries the value."""


def global_env_file() -> Path:
    """Per-user `.env` (outside the repo) so an installed Scout works from anywhere."""
    return user_config_path(APP_NAME, appauthor=False) / ".env"


def env_files() -> tuple[str, str]:
    """Config files in increasing priority: user config, then project `.env`."""
    return str(global_env_file()), ".env"


def _remove_persisted_key(path: Path) -> None:
    """Drop a plaintext key after it has been moved to Credential Manager."""
    try:
        if not path.exists():
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        kept = [line for line in lines if line.split("=", 1)[0].strip() != "SCOUT_API_KEY"]
        path.write_text("\n".join(kept).rstrip() + "\n", encoding="utf-8")
    except OSError:
        return


def save_api_key(api_key: str, path: Path | None = None) -> Path | None:
    """Store the key securely, returning the file path or None for Credential Manager."""
    key = api_key.strip()
    if not key or any(char.isspace() for char in key):
        raise ConfigurationError("The API key must be a single value without spaces.")
    if path is None:
        from scout.security.credentials import save_credential

        if save_credential(key):
            _remove_persisted_key(global_env_file())
            return None
    target = path or global_env_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
        setting = "SCOUT_API_KEY"
        for index, line in enumerate(lines):
            name = line.split("=", 1)[0].strip()
            if name == setting:
                lines[index] = f"{setting}={key}"
                break
        else:
            lines.append(f"{setting}={key}")
        target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
    except OSError as exc:
        raise ConfigurationError(f"Could not save the API key to {target}: {exc}") from exc
    return target


def load_settings(**overrides: object) -> Settings:
    """Load settings from env, `.env`, then Credential Manager."""
    try:
        settings = Settings(_env_file=env_files(), **overrides)  # type: ignore[arg-type]
    except Exception as exc:  # pydantic ValidationError or ValueError
        raise ConfigurationError(f"Invalid configuration: {exc}") from exc
    if not settings.api_key.strip():
        from scout.security.credentials import load_credential

        stored = load_credential()
        if stored:
            settings = settings.model_copy(update={"api_key": stored})
    return settings
