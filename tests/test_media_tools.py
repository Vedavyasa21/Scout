"""Image generation: provider gate, key redaction and file output."""

from __future__ import annotations

from pathlib import Path

from scout.security.permissions import PermissionLevel
from scout.tools import ToolContext, build_registry
from scout.tools.media import generate_image


def _ctx(settings) -> ToolContext:
    return ToolContext.from_settings(settings)


def test_generate_image_writes_a_file(monkeypatch, tmp_path: Path, settings) -> None:
    directory = tmp_path / "images"
    directory.mkdir()
    monkeypatch.setattr("scout.tools.media._image_directory", lambda _settings: directory)
    monkeypatch.setattr(
        "scout.tools.media._generate_image_bytes",
        lambda prompt, model, api_key: (b"\x89PNG\r\n\x1a\nfake", "image/png"),
    )
    result = generate_image(
        {"prompt": "a red arc reactor", "output_name": "reactor"}, _ctx(settings)
    )
    assert result.ok
    path = Path(result.data["path"])
    assert path.parent == directory
    assert path.name == "reactor.png"
    assert path.read_bytes().startswith(b"\x89PNG")
    assert result.data["model"] == settings.image_model


def test_unsafe_output_name_is_sanitised(monkeypatch, tmp_path: Path, settings) -> None:
    monkeypatch.setattr("scout.tools.media._image_directory", lambda _settings: tmp_path)
    monkeypatch.setattr(
        "scout.tools.media._generate_image_bytes",
        lambda prompt, model, api_key: (b"data", "image/png"),
    )
    result = generate_image(
        {"prompt": "x", "output_name": "../../escape me"}, _ctx(settings)
    )
    assert result.ok
    assert Path(result.data["path"]).parent == tmp_path
    assert ".." not in Path(result.data["path"]).name


def test_non_gemini_provider_is_rejected(settings) -> None:
    ollama = settings.model_copy(update={"provider": "ollama"})
    result = generate_image({"prompt": "x"}, _ctx(ollama))
    assert not result.ok
    assert "SCOUT_PROVIDER=gemini" in (result.error or "")


def test_missing_key_is_reported_without_calling_the_model(settings) -> None:
    blank = settings.model_copy(update={"api_key": ""})
    result = generate_image({"prompt": "x"}, _ctx(blank))
    assert not result.ok
    assert "SCOUT_API_KEY" in (result.error or "")


def test_failure_does_not_leak_the_key(monkeypatch, tmp_path: Path, settings) -> None:
    key = settings.api_key

    def boom(prompt, model, api_key):
        raise RuntimeError(f"rejected credential {api_key}")

    monkeypatch.setattr("scout.tools.media._generate_image_bytes", boom)
    result = generate_image({"prompt": "x"}, _ctx(settings))
    assert not result.ok
    assert key not in (result.error or "")
    assert "redacted" in (result.error or "")


def test_generate_image_is_low_risk() -> None:
    tool = build_registry().get("generate_image")
    assert tool.permission is PermissionLevel.LOW_RISK
