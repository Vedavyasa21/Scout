"""Tools for discovering and reading markdown skills."""

from __future__ import annotations

from typing import Any

from scout.tools.base import (
    PermissionLevel,
    Tool,
    ToolContext,
    ToolRegistry,
    ToolResult,
)

MAX_RETURN = 12_000


def list_skills(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    registry = ctx.skills
    if registry is None:
        return ToolResult(ok=False, error="Skills are disabled for this run.")
    return ToolResult(
        ok=True,
        data={"skills": registry.list_summaries(), "count": len(registry)},
    )


def read_skill(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    registry = ctx.skills
    if registry is None:
        return ToolResult(ok=False, error="Skills are disabled for this run.")
    name = str(args["name"]).strip()
    skill = registry.get(name)
    if skill is None:
        return ToolResult(
            ok=False,
            error=f"Unknown skill '{name}'. Use list_skills to see installed skills.",
        )
    return ToolResult(
        ok=True,
        data={
            "name": skill.name,
            "description": skill.description,
            "instructions": skill.body[:MAX_RETURN],
            "truncated": len(skill.body) > MAX_RETURN,
        },
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="list_skills",
            description="List installed markdown skills (name and description).",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            permission=PermissionLevel.READ,
            handler=list_skills,
            tags=("skills",),
            category="skills",
        )
    )
    registry.register(
        Tool(
            name="read_skill",
            description=(
                "Read one installed skill's full instructions. Read the matching skill "
                "before starting a multi-step task it covers."
            ),
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 80}},
                "required": ["name"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=read_skill,
            tags=("skills",),
            category="skills",
        )
    )
