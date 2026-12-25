"""Category dispatch: load a small set of tool groups instead of every schema.

The registry still owns validation and the permission gate. This layer only
controls what the model sees on each turn. A small set of stable categories keep the tool
list small, and `use_category` loads one group's definitions on demand.
"""

from __future__ import annotations

import re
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
    "browser": "Autonomous browsing: open pages, click, type, fill forms, finish web tasks.",
    "applications": "Launching apps, checking installs, opening folders.",
    "communication": "Sending messages through WhatsApp Web.",
    "desktop": "Windows, screenshots, OCR, typing, clicking, volume and URLs.",
    "developer": "Running allowlisted programs and inspecting Git repositories.",
    "filesystem": "Searching, reading, writing, editing, moving and deleting files.",
    "media": "Generating images from a prompt.",
    "memory": "Saving and recalling durable notes and past conversations.",
    "planning": "Declaring and updating a short task plan.",
    "reminders": "Setting, listing and cancelling reminders, timers and alarms.",
    "routing": "Loading another tool category (this dispatcher).",
    "skills": "Listing and reading reusable markdown playbooks.",
    "system": "OS, CPU/memory/disk/network, battery and process inspection.",
    "web": "Searching the web, reading pages, and opening a URL in the browser.",
    "workspace": "Gmail, Calendar, Drive, Docs and Sheets through Apps Script.",
}


# Words that make a category near-certain. Preloading it saves the extra model call
# that `use_category` costs, and the general tools can stay out of the request.
_HINTS: dict[str, re.Pattern[str]] = {
    name: re.compile(rf"\b(?:{words})\b", re.IGNORECASE)
    for name, words in {
        "desktop": (
            r"apps?|windows?|tabs?|click|press|type|scroll|play|pause|songs?|music|videos?"
            r"|youtube|volume|sound|bright\w*|loud\w*|quiet\w*|mute|screen\w*|clipboard|copy|paste|close|minimi[sz]e|maximi[sz]e"
            r"|switch|chrome|edge|settings|open|launch|button|wi-?fi|bluetooth|lock"
        ),
        "browser": r"book|flights?|tickets?|fill|forms?|sign up|buy|order|add to cart|prices?",
        "filesystem": r"files?|folders?|documents?|downloads?|rename|delete|move|pdf|resume",
        "developer": r"git|commit|branch|run|build|tests?|code|script|python|npm|repo\w*",
        "workspace": (
            r"gmail|e-?mails?|mails?|inbox|unread|calendar|meetings?|appointments?|agenda|drive"
            r"|docs?|sheets?|spreadsheet|my schedule|schedule an?|events? (?:today|tomorrow)"
            r"|(?:my|any) (?:\w+ )?events?"
        ),
        "communication": r"whatsapp",
        "system": r"battery|cpu|ram|memory|disk|storage|process\w*|network|ip",
        "memory": r"remember|recall|forget|last time|earlier|yesterday",
        "reminders": r"remind(?:ers?)?|timers?|alarms?|wake me",
        "media": r"(?:generate|draw|create|make) (?:an? |the )?(?:image|picture|logo|photo)",
        "web": r"search|google|weather|news|latest|who|website|site|look up|find out|prices?",
    }.items()
}


def likely_categories(message: str) -> set[str]:
    """Tool categories the request obviously needs; empty when it is unclear."""
    return {name for name, hint in _HINTS.items() if hint.search(message)}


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
    """Load one or more tool categories and report the tools they contain."""
    from scout.tools.base import ToolResult

    routing = ctx.routing
    if routing is None:
        return ToolResult(ok=False, error="Category routing is not available in this run.")

    requested: list[str] = []
    raw_single = str(args.get("category") or "").strip()
    if raw_single:
        requested.extend(part.strip().lower() for part in raw_single.split(",") if part.strip())
    raw_many = args.get("categories") or []
    if isinstance(raw_many, list):
        requested.extend(str(item).strip().lower() for item in raw_many if str(item).strip())
    if not requested:
        return ToolResult(ok=False, error="Provide a category name.")

    loaded_tools: list[str] = []
    tools: list[dict[str, str]] = []
    seen_tools: set[str] = set()
    activated: list[str] = []
    for cat in requested:
        try:
            names = routing.activate(cat)
        except ValueError as exc:
            return ToolResult(ok=False, error=str(exc))
        activated.append(cat)
        for name in names:
            if name in seen_tools:
                continue
            seen_tools.add(name)
            loaded_tools.append(name)
            tool = routing.registry.get(name)
            tools.append({"name": tool.name, "description": tool.description})

    return ToolResult(
        ok=True,
        data={
            "category": activated[0] if len(activated) == 1 else ", ".join(activated),
            "categories": activated,
            "loaded_tools": loaded_tools,
            "tools": tools,
            "note": "These tools are now available with full schemas on your next step.",
        },
    )


def search_tools(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Search registered tools by keyword and optionally unlock their categories."""
    from scout.tools.base import ToolResult

    routing = ctx.routing
    if routing is None:
        return ToolResult(ok=False, error="Tool registry is not available in this run.")

    query = str(args.get("query") or "").strip().lower()
    activate = bool(args.get("activate", True))
    tokens = [tok for tok in query.split() if tok]
    matches: list[dict[str, Any]] = []
    categories_to_activate: set[str] = set()

    for tool in routing.registry.all():
        haystack = " ".join(
            [tool.name, tool.description, tool.effective_category, " ".join(tool.tags)]
        ).lower()
        if tokens and not all(tok in haystack for tok in tokens):
            continue
        cat = tool.effective_category
        categories_to_activate.add(cat)
        matches.append(
            {
                "name": tool.name,
                "category": cat,
                "permission": tool.permission.value,
                "description": tool.description,
            }
        )

    unlocked: list[str] = []
    if activate and routing.enabled:
        for cat in sorted(categories_to_activate):
            routing.activate(cat)
            unlocked.append(cat)

    return ToolResult(
        ok=True,
        data={
            "query": query,
            "matches": matches[:25],
            "count": len(matches),
            "activated_categories": unlocked,
        },
    )


def register(registry: ToolRegistry) -> None:
    from scout.tools.base import PermissionLevel, Tool

    registry.register(
        Tool(
            name="use_category",
            description=(
                "Load one or more tool categories when a capability is not in the "
                "current tool list. Accepts 'category' (or comma-separated names) or "
                "'categories' list."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 120,
                        "description": "Category name(s), e.g. 'desktop' or 'desktop, applications'.",
                    },
                    "categories": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 40},
                        "maxItems": 8,
                        "description": "Optional list of categories to load in one step.",
                    },
                },
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=use_category,
            tags=("routing",),
            category="routing",
        )
    )
    registry.register(
        Tool(
            name="search_tools",
            description=(
                "Search all registered Scout tools by keyword (e.g. 'tab', 'click', "
                "'youtube', 'app', 'clipboard') and unlock matching categories."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "maxLength": 100,
                        "description": "Keywords to match against tool names, descriptions and tags.",
                    },
                    "activate": {
                        "type": "boolean",
                        "description": "Unlock matching categories when category routing is active (default true).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=search_tools,
            tags=("routing",),
            category="routing",
        )
    )
