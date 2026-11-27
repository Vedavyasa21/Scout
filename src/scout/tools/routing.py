"""Category dispatch: load a small set of tool groups instead of every schema.

The registry still owns validation and the permission gate. This layer only
controls what the model sees on each turn. Ten stable categories keep the tool
list small, and `use_category` loads one group's definitions on demand.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scout.tools.base import ToolContext, ToolRegistry, ToolResult

# Always visible: planning, memory, skills, the dispatcher itself and the
# cheap read-only system checks that almost every request starts with.
DEFAULT_CATEGORIES: tuple[str, ...] = (
    "planning",
    "memory",
    "skills",
    "routing",
    "system",
    # Opening a URL is the most common quick action; keep it a single step.
    "web",
)

CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "applications": "Launching apps, checking installs, opening folders.",
    "communication": "Sending messages through WhatsApp Web.",
    "desktop": "Windows, screenshots, OCR, typing, clicking, volume and URLs.",
    "developer": "Running allowlisted programs and inspecting Git repositories.",
    "filesystem": "Searching, reading, writing, editing, moving and deleting files.",
    "media": "Generating images from a prompt.",
    "memory": "Saving and recalling durable notes and past conversations.",
    "planning": "Declaring and updating a short task plan.",
    "routing": "Loading another tool category (this dispatcher).",
    "skills": "Listing and reading reusable markdown playbooks.",
    "system": "OS, CPU/memory/disk/network, battery and process inspection.",
    "web": "Searching the web, reading pages, and opening a URL in the browser.",
    "workspace": "Gmail, Calendar, Drive, Docs and Sheets through Apps Script.",
}


class CategoryRouting:
    """Per-run view of which tool categories the model may see."""

    def __init__(
        self,
        registry: ToolRegistry,
        *,
        enabled: bool = True,
        unlocked: Collection[str] | None = None,
    ) -> None:
        self.registry = registry
        self.enabled = enabled
        self.unlocked: set[str] = set(unlocked or DEFAULT_CATEGORIES)

    def catalog(self) -> dict[str, list[str]]:
        return self.registry.categories()

    def category_names(self) -> list[str]:
        return sorted(self.catalog())

    def activate(self, category: str) -> list[str]:
        """Unlock a category; raises ValueError for an unknown one."""
        name = category.strip().lower()
        catalog = self.catalog()
        if name not in catalog:
            raise ValueError(
                f"Unknown category '{category}'. Available: {', '.join(sorted(catalog))}"
            )
        self.unlocked.add(name)
        return sorted(catalog[name])

    def visible_specs(self) -> list[dict[str, Any]]:
        if not self.enabled:
            return self.registry.specs()
        return self.registry.specs(self.unlocked | {"routing"})

    def visible_names(self) -> list[str]:
        if not self.enabled:
            return self.registry.names()
        return [spec["name"] for spec in self.visible_specs()]


def use_category(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Load one tool category and report the tools it contains."""
    from scout.tools.base import ToolResult

    routing = ctx.routing
    if routing is None:
        return ToolResult(ok=False, error="Category routing is not available in this run.")
    raw = str(args.get("category", "")).strip().lower()
    if not raw:
        return ToolResult(ok=False, error="Provide a category name.")
    try:
        names = routing.activate(raw)
    except ValueError as exc:
        return ToolResult(ok=False, error=str(exc))

    tools = []
    for name in names:
        tool = routing.registry.get(name)
        tools.append({"name": tool.name, "description": tool.description})
    return ToolResult(
        ok=True,
        data={
            "category": raw,
            "loaded_tools": names,
            "tools": tools,
            "note": "These tools are now available with full schemas on your next step.",
        },
    )


def register(registry: ToolRegistry) -> None:
    from scout.tools.base import PermissionLevel, Tool

    registry.register(
        Tool(
            name="use_category",
            description=(
                "Load one tool category when the capability you need is not in the "
                "current tool list. Categories and their tools are listed in the "
                "system prompt. Returns the tools that are now available."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 40,
                        "description": "Category name, e.g. 'workspace' or 'desktop'.",
                    }
                },
                "required": ["category"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=use_category,
            tags=("routing",),
            category="routing",
        )
    )
