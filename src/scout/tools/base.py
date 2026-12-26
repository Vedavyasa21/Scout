"""Tool contract, argument validation and the central registry."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scout.config import Settings
from scout.security.audit import AuditLedger
from scout.security.permissions import PermissionLevel
from scout.security.policy import (
    ApprovalDecision,
    ApprovalRequest,
    Approver,
    PermissionDecision,
    PolicyEngine,
)

if TYPE_CHECKING:
    from scout.agent.plan import PlanTracker
    from scout.memory import MemoryStore
    from scout.skills import SkillRegistry
    from scout.tools.routing import CategoryRouting

__all__ = [
    "PermissionDeniedError",
    "PermissionLevel",
    "Tool",
    "ToolArgumentError",
    "ToolContext",
    "ToolError",
    "ToolNotFoundError",
    "ToolRegistry",
    "ToolResult",
    "build_registry",
    "validate_arguments",
]


class ToolError(Exception):
    """Base class for tool failures safe to show to the user."""


class ToolArgumentError(ToolError):
    """Raised when model-supplied arguments fail local validation."""


class ToolNotFoundError(ToolError):
    """Raised when a tool name is not registered."""


class PermissionDeniedError(ToolError):
    """Raised when the policy engine denies a tool call."""


# Actions that delete, run or send something. They are asked about every time, even
# with full access, because overheard speech can start a task.
_ALWAYS_ASK = frozenset({"delete_path", "run_command", "gmail_send", "calendar_cancel"})
_INPUT_TOOLS = frozenset({"type_text", "press_keys", "click_element"})
_RISKY_BUTTON = re.compile(
    r"\b(send|post|publish|delete|remove|erase|uninstall|format|empty|reset|buy|pay|"
    r"purchase|place order|checkout)\b",
    re.IGNORECASE,
)
# Typing here can run a program ("explorer" is also the Run box and the address bar).
_COMMAND_WINDOW = re.compile(
    r"\b(cmd|command prompt|powershell|pwsh|windowsterminal|terminal|conhost|openconsole|wsl|"
    r"ubuntu|bash|mintty|putty)\b",
    re.IGNORECASE,
)
_MESSAGE_WINDOW = re.compile(
    r"whatsapp|telegram|discord|slack|teams|messenger|instagram|signal|gmail|outlook|\bolk\b|"
    r"\bmail\b",
    re.IGNORECASE,
)


def is_risky(name: str, arguments: dict[str, Any]) -> bool:
    """True when this exact call deletes, overwrites, runs or sends something.

    shortcut: a click at bare x/y coordinates cannot be judged; upgrade by reading
    the element under the pointer first.
    """
    if name in _ALWAYS_ASK or (name in {"write_file", "move_path"} and arguments.get("overwrite")):
        return True
    if name not in _INPUT_TOOLS:
        return False
    if name == "click_element" and _RISKY_BUTTON.search(str(arguments.get("name") or "")):
        return True
    keys = {str(key).strip().lower() for key in arguments.get("keys") or ()}
    if keys & {"delete", "del"}:
        return True
    text = str(arguments.get("text") or "")
    if name == "click_element" and not text and not arguments.get("press_enter"):
        return False

    from scout.perception import active_window_info

    info = active_window_info()
    process, title = str(info.get("process") or ""), str(info.get("title") or "")
    window = f"{process} {title} {arguments.get('window_title') or ''}"
    if _COMMAND_WINDOW.search(window) or (text and process.lower().startswith("explorer")):
        return True
    enter = bool(keys & {"enter", "return"}) or "\n" in text or bool(arguments.get("press_enter"))
    return enter and _MESSAGE_WINDOW.search(window) is not None


@dataclass(frozen=True)
class ToolContext:
    """Runtime dependencies handed to every tool handler."""

    settings: Settings
    workspaces: tuple[Path, ...] = field(default_factory=tuple)
    approver: Approver | None = None
    audit: AuditLedger | None = None
    task_id: str = ""
    plan: PlanTracker | None = None
    routing: CategoryRouting | None = None
    memory: MemoryStore | None = None
    skills: SkillRegistry | None = None
    # What was said, when it came from an open microphone; "" for trusted input.
    heard: str = ""
    request: str = ""  # what the user said or typed

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        approver: Approver | None = None,
        *,
        audit: AuditLedger | None = None,
        task_id: str = "",
        memory: MemoryStore | None = None,
        skills: SkillRegistry | None = None,
    ) -> ToolContext:
        return cls(
            settings=settings,
            workspaces=tuple(settings.workspaces),
            approver=approver,
            audit=audit,
            task_id=task_id,
            memory=memory,
            skills=skills,
        )


_PAGE_OPENERS = frozenset({"open_url", "search_web", "play_youtube", "page_open"})
_ASKS_FOR_PAGE = re.compile(
    r"\b(?:open|launch|start|play|put on|watch|listen|hear|show|see|look up|search|google|find"
    r"|browse|visit|go to|take me|navigate|book|buy|order|download|read|log ?in|sign in"
    r"|web ?sites?|web ?pages?|browser|chrome|edge|you ?tube|gmail|https?)\b|\w\.(?:com|org|net|in|io)\b",
    re.IGNORECASE,
)
# "You can play the video." is someone talking, not a request.
_STATEMENT = re.compile(
    r"^\W*(?:(?:ah|oh|so|and|now|well|yeah|no)\b\W*)*(?:you|he|she|they|we)\b", re.IGNORECASE
)


def asks_for_page(heard: str) -> bool:
    """Whether spoken words ask to be shown a website or video."""
    return bool(_ASKS_FOR_PAGE.search(heard)) and not _STATEMENT.match(heard)


@dataclass
class ToolResult:
    """Outcome of a tool execution."""

    ok: bool
    data: Any = None
    error: str | None = None
    duration_ms: int = 0

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": self.ok}
        if self.ok:
            payload["result"] = self.data
        else:
            payload["error"] = self.error or "unknown error"
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_payload(), ensure_ascii=False, default=str)


Handler = Callable[[dict[str, Any], ToolContext], ToolResult]

_TYPE_CHECKS: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def _validate_value(name: str, value: Any, spec: dict[str, Any]) -> Any:
    expected = spec.get("type")
    if expected in _TYPE_CHECKS:
        # bool is a subclass of int; reject it for numeric types.
        if isinstance(value, bool) and expected in ("integer", "number"):
            raise ToolArgumentError(f"Argument '{name}' must be {expected}, got boolean")
        if not isinstance(value, _TYPE_CHECKS[expected]):
            raise ToolArgumentError(
                f"Argument '{name}' must be {expected}, got {type(value).__name__}"
            )
    if "enum" in spec and value not in spec["enum"]:
        raise ToolArgumentError(f"Argument '{name}' must be one of {spec['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in spec and value < spec["minimum"]:
            raise ToolArgumentError(f"Argument '{name}' must be >= {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:
            raise ToolArgumentError(f"Argument '{name}' must be <= {spec['maximum']}")
    if isinstance(value, str):
        if "minLength" in spec and len(value) < spec["minLength"]:
            raise ToolArgumentError(f"Argument '{name}' is too short")
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            raise ToolArgumentError(f"Argument '{name}' is too long")
    if isinstance(value, list):
        if "minItems" in spec and len(value) < spec["minItems"]:
            raise ToolArgumentError(f"Argument '{name}' needs at least {spec['minItems']} items")
        if "maxItems" in spec and len(value) > spec["maxItems"]:
            raise ToolArgumentError(f"Argument '{name}' allows at most {spec['maxItems']} items")
        item_spec = spec.get("items")
        if isinstance(item_spec, dict):
            return [_validate_value(f"{name}[]", item, item_spec) for item in value]
    return value


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate model-generated arguments against a JSON-schema subset."""
    if not isinstance(arguments, dict):
        raise ToolArgumentError("Tool arguments must be a JSON object")

    properties: dict[str, Any] = schema.get("properties", {})
    required: list[str] = schema.get("required", [])

    missing = [key for key in required if key not in arguments]
    if missing:
        raise ToolArgumentError(f"Missing required argument(s): {', '.join(missing)}")

    if schema.get("additionalProperties") is False:
        unknown = [key for key in arguments if key not in properties]
        if unknown:
            raise ToolArgumentError(f"Unknown argument(s): {', '.join(unknown)}")

    validated: dict[str, Any] = {}
    for key, value in arguments.items():
        spec = properties.get(key)
        if spec is None:
            validated[key] = value
            continue
        validated[key] = _validate_value(key, value, spec)
    return validated


class Tool:
    """A single registered capability."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        parameters: dict[str, Any],
        permission: PermissionLevel,
        handler: Handler,
        requires_confirmation: bool = False,
        timeout: float | None = None,
        tags: tuple[str, ...] = (),
        category: str | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.parameters = parameters
        self.permission = permission
        self.handler = handler
        self.requires_confirmation = requires_confirmation
        self.timeout = timeout
        self.tags = tags
        self.category = category

    @property
    def effective_category(self) -> str:
        """Explicit category, else the first tag, else `general`."""
        value = self.category or (self.tags[0] if self.tags else "general")
        return value.strip().lower()

    def spec(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Tool(name={self.name!r}, permission={self.permission.value!r})"


class ToolRegistry:
    """Central registry of tools, keyed by unique name."""

    def __init__(self, policy: PolicyEngine | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self.policy = policy or PolicyEngine()

    def register(self, tool: Tool) -> None:
        if not tool.name or not tool.name.replace("_", "").isalnum():
            raise ValueError(f"Invalid tool name: {tool.name!r}")
        if tool.name in self._tools:
            raise ValueError(f"Tool already registered: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise ToolNotFoundError(f"Unknown tool: {name}") from exc

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def all(self) -> list[Tool]:
        return [self._tools[name] for name in self.names()]

    def by_tag(self, tag: str) -> list[Tool]:
        return [tool for tool in self.all() if tag in tool.tags]

    def categories(self) -> dict[str, list[str]]:
        """Group tool names by their effective category, sorted for stability."""
        catalog: dict[str, list[str]] = {}
        for tool in self.all():
            catalog.setdefault(tool.effective_category, []).append(tool.name)
        return {name: sorted(catalog[name]) for name in sorted(catalog)}

    def specs(self, categories: Collection[str] | None = None) -> list[dict[str, Any]]:
        if categories is None:
            return [tool.spec() for tool in self.all()]
        wanted = {name.strip().lower() for name in categories}
        return [tool.spec() for tool in self.all() if tool.effective_category in wanted]

    async def execute_async(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        """Run a tool without blocking the event loop.

        Tool handlers are synchronous by contract; the registry's own timeout
        still applies. A running handler cannot be killed, so cancellation is
        observed between tool calls rather than inside one.
        """
        return await asyncio.to_thread(self.execute, name, arguments, context)

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ToolContext,
    ) -> ToolResult:
        """Validate, authorize, run and time a tool call.

        Never raises for ordinary failures: a failed ToolResult is returned so
        the agent can observe the failure and recover.
        """
        started = time.perf_counter()
        try:
            tool = self.get(name)
            validated = validate_arguments(tool.parameters, arguments)
        except ToolError as exc:
            return ToolResult(ok=False, error=str(exc))

        if name in _PAGE_OPENERS and context.heard and not asks_for_page(context.heard):
            return ToolResult(
                ok=False,
                error="Not opened: the user did not ask for a website or video. Answer in text "
                "(web_search finds facts), or tell them to say 'open ...' or 'play ...'.",
            )

        audit = context.audit
        full_access = getattr(context.settings, "full_access", False)
        risky = is_risky(name, validated)
        decision_kind = self.policy.evaluate(tool, full_access, risky=risky)

        if decision_kind is PermissionDecision.DENY:
            if audit is not None:
                audit.record(
                    "tool_denied",
                    task_id=context.task_id,
                    tool=tool.name,
                    permission=tool.permission.value,
                    reason="policy",
                )
            return ToolResult(
                ok=False,
                error=f"Tool '{tool.name}' is blocked by the local permission policy.",
            )

        if decision_kind is PermissionDecision.ASK:
            request = ApprovalRequest(
                tool=tool.name,
                permission=tool.permission,
                arguments=validated,
                description=tool.description,
                risky=risky,
            )
            if audit is not None:
                audit.record(
                    "approval_requested",
                    task_id=context.task_id,
                    tool=tool.name,
                    permission=tool.permission.value,
                    arguments=validated,
                )
            if context.approver is None:
                if audit is not None:
                    audit.record(
                        "approval_denied",
                        task_id=context.task_id,
                        tool=tool.name,
                        permission=tool.permission.value,
                        reason="no_approver",
                    )
                return ToolResult(
                    ok=False,
                    error=(
                        f"Tool '{tool.name}' needs confirmation, but no approval prompt is "
                        "available in this mode."
                    ),
                )
            try:
                decision = context.approver.approve(request)
            except Exception as exc:  # a broken UI must never mean "allow"
                if audit is not None:
                    audit.record(
                        "approval_denied",
                        task_id=context.task_id,
                        tool=tool.name,
                        permission=tool.permission.value,
                        reason="approval_error",
                    )
                return ToolResult(ok=False, error=f"Approval failed: {exc}")
            if audit is not None:
                audit.record(
                    "approval_decision",
                    task_id=context.task_id,
                    tool=tool.name,
                    permission=tool.permission.value,
                    decision=str(getattr(decision, "value", decision)),
                )
            if decision is ApprovalDecision.ALLOW_SESSION:
                self.policy.remember(tool.name)
            elif decision is not ApprovalDecision.ALLOW_ONCE:
                # DENY, None, a bool or any unexpected value fails closed.
                return ToolResult(
                    ok=False,
                    error=f"The user denied permission to run '{tool.name}', so it was not done. "
                    "Say that in one sentence. Do not ask again or try another way.",
                )
            # Do not count time spent deciding as tool execution time.
            started = time.perf_counter()

        timeout = tool.timeout or context.settings.tool_timeout
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(tool.handler, validated, context)
            result = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            result = ToolResult(ok=False, error=f"Tool timed out after {timeout:.0f}s")
        except Exception as exc:  # defensive: handlers should catch their own errors
            result = ToolResult(ok=False, error=f"{type(exc).__name__}: {exc}")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        result.duration_ms = int((time.perf_counter() - started) * 1000)
        if audit is not None:
            audit.record(
                "tool_result",
                task_id=context.task_id,
                tool=tool.name,
                permission=tool.permission.value,
                ok=result.ok,
                duration_ms=result.duration_ms,
                error=result.error,
                arguments=validated,
            )
        return result


def build_registry() -> ToolRegistry:
    """Build the default registry with every built-in tool."""
    from scout.tools import (
        applications,
        browser,
        communication,
        desktop,
        dev,
        editing,
        filesystem,
        media,
        memory_tools,
        planning,
        reminders,
        routing,
        shell,
        skill_tools,
        system,
        web,
        workspace,
    )

    registry = ToolRegistry()
    system.register(registry)
    filesystem.register(registry)
    editing.register(registry)
    applications.register(registry)
    desktop.register(registry)
    planning.register(registry)
    routing.register(registry)
    memory_tools.register(registry)
    reminders.register(registry)
    skill_tools.register(registry)
    workspace.register(registry)
    communication.register(registry)
    shell.register(registry)
    dev.register(registry)
    web.register(registry)
    browser.register(registry)
    media.register(registry)
    return registry
