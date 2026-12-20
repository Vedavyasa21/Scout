"""Read-only Git inspection tools.

`git_status`, `git_diff` and `git_log` cover the everyday "what changed?" loop
without a shell. They use `git -C <repo>` with an argument array, never a shell
string, and stay inside the approved workspaces. Anything that writes history is
still done through `run_command`, where the policy gate applies.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from scout.security import PathAccessError, ensure_existing_directory, ensure_within_workspaces
from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

MAX_GIT_OUTPUT = 20_000


def _repo(args: dict[str, Any], ctx: ToolContext) -> Path:
    if not ctx.workspaces:
        raise PathAccessError("No workspaces are configured.")
    return ensure_existing_directory(args.get("repo") or ctx.workspaces[0], list(ctx.workspaces))


def _repo_relative(raw_path: str, repo: Path) -> Path:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = repo / candidate
    return ensure_within_workspaces(candidate, [repo])


def _run_git(repo: Path, arguments: list[str], timeout: float = 30.0) -> ToolResult:
    executable = shutil.which("git")
    if executable is None:
        return ToolResult(ok=False, error="Git is not installed or not on PATH.")
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        completed = subprocess.run(
            [executable, "-C", str(repo), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            creationflags=creation,
        )
    except subprocess.TimeoutExpired:
        return ToolResult(ok=False, error=f"git {arguments[0]} timed out after {timeout:.0f}s.")
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not run git: {exc}")

    output = (completed.stdout or "").strip()
    error = (completed.stderr or "").strip()
    truncated = len(output) > MAX_GIT_OUTPUT
    if truncated:
        output = output[:MAX_GIT_OUTPUT] + "\n[output truncated]"
    if completed.returncode != 0 and not output:
        return ToolResult(
            ok=False,
            error=error or f"git {arguments[0]} failed with exit code {completed.returncode}.",
        )
    return ToolResult(
        ok=True,
        data={
            "repo": str(repo),
            "output": output,
            "warning": error or None,
            "exit_code": completed.returncode,
            "truncated": truncated,
        },
    )


def git_status(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        repo = _repo(args, ctx)
    except (PathAccessError, FileNotFoundError, NotADirectoryError) as exc:
        return ToolResult(ok=False, error=str(exc))
    return _run_git(repo, ["status", "--short", "--branch"])


def git_diff(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        repo = _repo(args, ctx)
    except (PathAccessError, FileNotFoundError, NotADirectoryError) as exc:
        return ToolResult(ok=False, error=str(exc))
    arguments = ["diff", "--stat", "--patch"]
    if bool(args.get("staged", False)):
        arguments.append("--staged")
    raw_path = args.get("path")
    if raw_path:
        try:
            relative = _repo_relative(str(raw_path), repo).relative_to(repo.resolve())
        except (PathAccessError, ValueError) as exc:
            return ToolResult(ok=False, error=f"'{raw_path}' is outside the repository: {exc}")
        arguments.extend(["--", relative.as_posix()])
    return _run_git(repo, arguments)


def git_log(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        repo = _repo(args, ctx)
    except (PathAccessError, FileNotFoundError, NotADirectoryError) as exc:
        return ToolResult(ok=False, error=str(exc))
    limit = int(args.get("limit", 10))
    arguments = [
        "log",
        f"-n{limit}",
        "--date=short",
        "--pretty=format:%h %ad %an %s",
    ]
    raw_path = args.get("path")
    if raw_path:
        try:
            relative = _repo_relative(str(raw_path), repo).relative_to(repo.resolve())
        except (PathAccessError, ValueError) as exc:
            return ToolResult(ok=False, error=f"'{raw_path}' is outside the repository: {exc}")
        arguments.extend(["--", relative.as_posix()])
    return _run_git(repo, arguments)


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="git_status",
            description=(
                "Show the working-tree status of a Git repository inside a workspace "
                "(branch and changed files)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "Repository path inside a workspace. Defaults to the first workspace.",
                    }
                },
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=git_status,
            tags=("developer", "git"),
        )
    )
    registry.register(
        Tool(
            name="git_diff",
            description=(
                "Show the current Git diff with a per-file summary. Set staged=true "
                "for the index, and path to narrow it to one file."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "path": {
                        "type": "string",
                        "description": "Optional file path inside the repo.",
                    },
                    "staged": {"type": "boolean", "description": "Diff the staged changes."},
                },
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=git_diff,
            tags=("developer", "git"),
        )
    )
    registry.register(
        Tool(
            name="git_log",
            description="Show recent commits (hash, date, author, subject).",
            parameters={
                "type": "object",
                "properties": {
                    "repo": {"type": "string"},
                    "path": {
                        "type": "string",
                        "description": "Optional file path inside the repo.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "Commits to return (default 10).",
                    },
                },
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=git_log,
            tags=("developer", "git"),
        )
    )
