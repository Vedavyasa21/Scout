"""Image generation through Gemini.

JARVIS reaches image models through MCP servers. Scout has no MCP host, but it
already carries a Gemini key, so `generate_image` uses Gemini's image-capable
model directly. The model name is configurable (`SCOUT_IMAGE_MODEL`) because
those names change between releases.

Generated images land in Scout's own data directory, never in a workspace, and
the tool reports the path so any UI can pick it up.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from scout.security import redact_secrets
from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

MAX_PROMPT_CHARS = 2_000
MAX_IMAGE_BYTES = 25_000_000
_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}


def _generate_image_bytes(prompt: str, *, model: str, api_key: str) -> tuple[bytes, str]:
    """Call Gemini and return (image bytes, mime type).

    Isolated so tests can replace it without importing the SDK.
    """
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(response_modalities=["IMAGE"])
    response = client.models.generate_content(model=model, contents=prompt, config=config)

    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        raise RuntimeError("The image model returned no candidates.")
    parts = getattr(getattr(candidates[0], "content", None), "parts", None) or []
    for part in parts:
        inline = getattr(part, "inline_data", None)
        if inline is not None and getattr(inline, "data", None):
            data = inline.data
            if isinstance(data, str):
                data = base64.b64decode(data)
            return bytes(data), getattr(inline, "mime_type", None) or "image/png"
        as_image = getattr(part, "as_image", None)
        if callable(as_image):
            image = as_image()
            data = getattr(image, "image_bytes", None)
            if data:
                return bytes(data), getattr(image, "mime_type", None) or "image/png"
    raise RuntimeError(
        "The model replied without an image. Try a more concrete prompt or a "
        "different SCOUT_IMAGE_MODEL."
    )


def _image_directory(settings: Any) -> Path:
    directory = settings.data_dir / "images"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _safe_stem(value: str | None) -> str:
    if not value:
        return "image-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-")
    return (cleaned or "image")[:60]


def generate_image(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    prompt = " ".join(str(args["prompt"]).split())
    if not prompt:
        return ToolResult(ok=False, error="Describe the image you want.")
    if len(prompt) > MAX_PROMPT_CHARS:
        return ToolResult(ok=False, error="The prompt is too long; keep it under 2000 characters.")

    provider = getattr(ctx.settings, "provider", "gemini").strip().lower()
    if provider == "ollama":  # chosen to keep everything on this computer
        return ToolResult(
            ok=False,
            error=(
                "Image generation uses Gemini in the cloud, but the active provider is "
                "'ollama'. Set SCOUT_PROVIDER=gemini or groq to use it."
            ),
        )
    try:
        api_key = ctx.settings.require_api_key()
    except Exception as exc:
        return ToolResult(ok=False, error=str(exc))

    model = getattr(ctx.settings, "image_model", "gemini-2.5-flash-image")
    try:
        data, mime_type = _generate_image_bytes(prompt, model=model, api_key=api_key)
    except Exception as exc:
        message = redact_secrets(str(exc), [api_key])
        if "resource_exhausted" in message.lower():
            message = "your Gemini plan has no image quota left right now."
        return ToolResult(ok=False, error=f"Image generation failed: {message}")

    if not data:
        return ToolResult(ok=False, error="The image model returned an empty image.")
    if len(data) > MAX_IMAGE_BYTES:
        return ToolResult(
            ok=False,
            error=f"The image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB; refusing to save it.",
        )
    extension = _EXTENSIONS.get(mime_type.split(";")[0].strip().lower(), ".png")
    try:
        path = _image_directory(ctx.settings) / f"{_safe_stem(args.get('output_name'))}{extension}"
        path.write_bytes(data)
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not save the generated image: {exc}")
    return ToolResult(
        ok=True,
        data={
            "path": str(path),
            "bytes": len(data),
            "mime_type": mime_type,
            "model": model,
            "prompt": prompt,
        },
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="generate_image",
            description=(
                "Generate an image from a text prompt with Gemini and save it as a "
                "PNG/JPEG in Scout's data directory. Returns the file path. Requires "
                "a Gemini API key."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_PROMPT_CHARS,
                        "description": "What the image should show.",
                    },
                    "output_name": {
                        "type": "string",
                        "maxLength": 60,
                        "description": "Optional file stem, e.g. 'mark-vii-suit'.",
                    },
                },
                "required": ["prompt"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=generate_image,
            tags=("media", "image"),
        )
    )
