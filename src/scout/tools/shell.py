"""Protected command execution.

There is no shell string here: a command is a program name plus an argument
array, so pipes, redirection and `&&` are ordinary arguments rather than new
capabilities. Programs must be on PATH, inside the configured allowlist, and
every call is EXECUTE level, so it asks first unless the user explicitly
pre-allowed it.

JARVIS does this with Bash behind a tool gate. Scout keeps the gate and drops
the shell.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from scout.security import PathAccessError, ensure_existing_directory
from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

MAX_OUTPUT_CHARS = 20_000
MAX_ARGS = 40
MAX_ARG_CHARS = 1_000

# A conservative developer set. Empty SCOUT_SHELL_ALLOWED_COMMANDS uses this;
# a single "*" is an explicit "any program on PATH" opt-in.
DEFAULT_COMMANDS: tuple[str, ...] = (
    "git",
    "python",
    "python3",
    "py",
    "pip",
    "pip3",
    "uv",
    "poetry",
    "pytest",
    "ruff",
    "mypy",
    "node",
    "npm",
    "npx",
    "pnpm",
    "yarn",
    "bun",
    "deno",
    "tsc",
    "eslint",
    "prettier",
    "cargo",
    "rustc",
    "go",
    "dotnet",
    "java",
    "javac",
    "mvn",
    "gradle",
    "gradlew",
    "make",
    "cmake",
    "ninja",
    "docker",
    "kubectl",
    "terraform",
)

ENV_SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL")


def _allowlist(ctx: ToolContext) -> list[str]:
    configured = [
        item.strip().lower()
        for item in getattr(ctx.settings, "shell_allowed_commands", [])
        if item.strip()
    ]
    return configured or list(DEFAULT_COMMANDS)


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n[output truncated]", True


def _clean_env() -> dict[str, str]:
    """Pass the environment without obvious credentials or Scout settings."""
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        upper = name.upper()
        if upper.startswith("SCOUT_"):
            continue
        if any(marker in upper for marker in ENV_SECRET_MARKERS):
            continue
        env[name] = value
    env.update(
        {
            "GIT_PAGER": "cat",
            "PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "NO_COLOR": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _resolve_program(command: str) -> tuple[str | None, str | None]:
    if any(separator in command for separator in ("/", "\\")):
        return None, "Pass a program name (found on PATH), not a file path."
    resolved = shutil.which(command)
    if resolved is None:
        return None, f"'{command}' is not installed or not on PATH."
    return resolved, None


def run_command(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    command = str(args["command"]).strip()
    if not command:
        return ToolResult(ok=False, error="Provide a program name, e.g. 'git'.")
    resolved, problem = _resolve_program(command)
    if problem:
        return ToolResult(ok=False, error=problem)

    allowed = _allowlist(ctx)
    program = Path(resolved or command).stem.lower()
    if "*" not in allowed and program not in allowed and command.lower() not in allowed:
        return ToolResult(
            ok=False,
            error=(
                f"'{command}' is not in SCOUT_SHELL_ALLOWED_COMMANDS. Allowed: "
                f"{', '.join(sorted(allowed))}. Set the variable (or '*') to change this."
            ),
        )

    raw_args = args.get("args") or []
    if len(raw_args) > MAX_ARGS:
        return ToolResult(ok=False, error=f"At most {MAX_ARGS} arguments are allowed.")
    command_args: list[str] = []
    for item in raw_args:
        value = str(item)
        if "\x00" in value:
            return ToolResult(ok=False, error="Arguments may not contain NUL bytes.")
        if len(value) > MAX_ARG_CHARS:
            return ToolResult(ok=False, error="One argument is too long.")
        command_args.append(value)

    if not ctx.workspaces:
        return ToolResult(
            ok=False,
            error="No workspaces are configured, so there is no working directory.",
        )
    try:
        cwd = ensure_existing_directory(
            args.get("cwd") or ctx.workspaces[0], list(ctx.workspaces)
        )
    except (PathAccessError, FileNotFoundError, NotADirectoryError) as exc:
        return ToolResult(ok=False, error=str(exc))

    timeout = float(args.get("timeout_seconds") or getattr(ctx.settings, "shell_timeout", 120.0))
    timeout = min(max(timeout, 1.0), 600.0)
    argv = [resolved or command, *command_args]
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_clean_env(),
            shell=False,
            creationflags=creation,
        )
    except subprocess.TimeoutExpired:
        return ToolResult(
            ok=False,
            error=f"Command timed out after {timeout:.0f}s and was stopped.",
        )
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not start '{command}': {exc}")

    stdout, out_truncated = _truncate(completed.stdout or "")
    stderr, err_truncated = _truncate(completed.stderr or "")
    return ToolResult(
        ok=True,
        data={
            "command": " ".join(argv),
            "program": program,
            "cwd": str(cwd),
            "exit_code": completed.returncode,
            "success": completed.returncode == 0,
            "stdout": stdout,
            "stderr": stderr,
            "truncated": out_truncated or err_truncated,
            "note": "success is true only when exit_code is 0.",
        },
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="run_command",
            description=(
                "Run a program with arguments inside a workspace (no shell: pipes, "
                "redirection and && are not interpreted). The program must be on "
                "PATH and in the allowlist. Returns exit_code, stdout and stderr; "
                "treat success=false or a non-zero exit_code as a failure."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 120,
                        "description": "Program name on PATH, e.g. 'git' or 'python'.",
                    },
                    "args": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": MAX_ARG_CHARS},
                        "maxItems": MAX_ARGS,
                        "description": "Arguments as separate strings, in order.",
                    },
                    "cwd": {
                        "type": "string",
                        "description": "Working directory inside a workspace. Defaults to the first workspace.",
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Maximum run time (default 120, max 600).",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.EXECUTE,
            handler=run_command,
            requires_confirmation=True,
            tags=("developer", "shell"),
        )
    )
