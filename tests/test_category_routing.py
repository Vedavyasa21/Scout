"""Category dispatch: registry grouping, activation and the agent loop."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from scout.agent import Agent
from scout.providers import ModelProvider, ProviderReply, ToolCall, Turn
from scout.tools import AllowAllApprover, ToolContext, build_registry
from scout.tools.routing import CategoryRouting, likely_categories, use_category


def test_registry_groups_tools_into_stable_categories() -> None:
    registry = build_registry()
    catalog = registry.categories()
    assert len(catalog) >= 11
    assert {"system", "desktop", "web", "filesystem", "applications", "workspace"} <= set(catalog)
    assert set(catalog["web"]) == {"open_url", "search_web", "web_search", "fetch_page"}
    assert {"developer", "media", "browser"} <= set(catalog)
    assert "delete_path" in catalog["filesystem"]
    assert "run_command" in catalog["developer"]
    assert "list_windows" in catalog["desktop"]
    assert "gmail_search" in catalog["workspace"]
    assert "use_category" in catalog["routing"]
    # No tool is duplicated across categories.
    all_names = [name for names in catalog.values() for name in names]
    assert len(all_names) == len(set(all_names)) == len(registry)


def test_routing_hides_categories_until_loaded() -> None:
    registry = build_registry()
    routing = CategoryRouting(registry, enabled=True)
    visible = routing.visible_names()
    assert "use_category" in visible
    assert "get_os_info" in visible
    assert "open_url" in visible
    assert "launch_application" not in visible
    assert "gmail_search" not in visible

    names = routing.activate("desktop")
    assert "list_windows" in names
    assert "list_windows" in routing.visible_names()
    assert "gmail_search" not in routing.visible_names()


def test_unknown_category_is_rejected() -> None:
    routing = CategoryRouting(build_registry(), enabled=True)
    with pytest.raises(ValueError, match="Unknown category"):
        routing.activate("telepathy")


def test_disabled_routing_exposes_everything() -> None:
    registry = build_registry()
    routing = CategoryRouting(registry, enabled=False)
    assert routing.visible_names() == registry.names()
    assert len(routing.visible_specs()) == len(registry)


def test_use_category_reports_loaded_tools() -> None:
    registry = build_registry()
    context = ToolContext(
        settings=SimpleNamespace(),
        routing=CategoryRouting(registry),  # type: ignore[arg-type]
    )
    result = use_category({"category": "workspace"}, context)
    assert result.ok
    assert result.data["category"] == "workspace"
    assert "gmail_search" in result.data["loaded_tools"]
    assert result.data["tools"][0]["description"]


class RecordingProvider(ModelProvider):
    def __init__(self, replies: list[ProviderReply]) -> None:
        super().__init__(model="fake")
        self.replies = replies
        self.tools_seen: list[list[str]] = []

    def complete(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> ProviderReply:
        self.tools_seen.append([spec["name"] for spec in tools])
        return self.replies.pop(0)


def test_agent_loads_a_category_mid_run(settings) -> None:
    provider = RecordingProvider(
        [
            ProviderReply(
                text=None,
                tool_calls=[ToolCall(name="use_category", arguments={"category": "desktop"})],
            ),
            ProviderReply(text="Desktop tools are ready."),
        ]
    )
    agent = Agent(
        provider=provider,
        registry=build_registry(),
        settings=settings,
        approver=AllowAllApprover(),
    )
    result = agent.run("help me with this")

    assert result.completed
    assert result.steps[0].ok
    assert "list_windows" not in provider.tools_seen[0]
    assert "list_windows" in provider.tools_seen[1]
    assert "list_windows" in provider.tools_seen[1]


def test_prompt_lists_categories_and_dispatcher(settings) -> None:
    from scout.agent.prompt import build_system_prompt

    registry = build_registry()
    prompt = build_system_prompt(settings, registry.all(), categories=registry.categories())
    assert "use_category" in prompt
    assert "workspace" in prompt
    assert "- desktop:" in prompt


def test_agent_with_routing_disabled_sees_every_tool(settings) -> None:
    settings.category_routing = False
    provider = RecordingProvider([ProviderReply(text="ok")])
    agent = Agent(provider=provider, registry=build_registry(), settings=settings)
    agent.run("hello")
    assert "list_windows" in provider.tools_seen[0]
    assert "gmail_search" in provider.tools_seen[0]


def test_use_category_loads_multiple_categories_at_once() -> None:
    registry = build_registry()
    context = ToolContext(
        settings=SimpleNamespace(),
        routing=CategoryRouting(registry),  # type: ignore[arg-type]
    )
    result = use_category({"categories": ["desktop", "applications"]}, context)
    assert result.ok
    assert set(result.data["categories"]) == {"desktop", "applications"}
    assert "click_element" in result.data["loaded_tools"]
    assert "open_file" in result.data["loaded_tools"]


def test_search_tools_finds_and_unlocks_matching_categories() -> None:
    from scout.tools.routing import search_tools

    registry = build_registry()
    routing = CategoryRouting(registry, enabled=True)
    context = ToolContext(settings=SimpleNamespace(), routing=routing)  # type: ignore[arg-type]
    result = search_tools({"query": "tab"}, context)
    assert result.ok
    names = {item["name"] for item in result.data["matches"]}
    assert {"browser_list_tabs", "browser_control"} <= names
    assert "desktop" in result.data["activated_categories"]
    assert "browser_control" in routing.visible_names()


@pytest.mark.parametrize(
    ("said", "google"),
    [
        ("any new mail in my inbox", True),
        ("what's on my schedule tomorrow", True),
        ("do I have any events today", True),
        ("train schedule to Delhi", False),
        ("biggest events in world history", False),
    ],
)
def test_everyday_words_load_the_google_tools(said, google) -> None:
    assert ("workspace" in likely_categories(said)) is google
