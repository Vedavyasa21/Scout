"""Markdown skills: parsing, matching and tools."""

from __future__ import annotations

from pathlib import Path

from scout.skills import SkillRegistry, load_skill
from scout.tools import ToolContext
from scout.tools.skill_tools import list_skills, read_skill

SAMPLE = """\
---
name: inbox-triage
description: Review unread mail and draft replies.
keywords: email, inbox, unread
---
# Steps
1. Search unread mail.
2. Draft replies, do not send.
"""


def _write_skill(root: Path, folder: str, body: str = SAMPLE) -> Path:
    path = root / folder / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def test_load_parses_frontmatter(tmp_path: Path) -> None:
    path = _write_skill(tmp_path, "inbox")
    skill = load_skill(path)
    assert skill is not None
    assert skill.name == "inbox-triage"
    assert skill.description.startswith("Review unread")
    assert skill.keywords == ("email", "inbox", "unread")
    assert "Search unread mail" in skill.body


def test_missing_frontmatter_uses_folder_name(tmp_path: Path) -> None:
    skill = load_skill(_write_skill(tmp_path, "focus-mode", "# Focus\nDo one thing."))
    assert skill is not None
    assert skill.name == "focus-mode"


def test_registry_matches_relevant_skill(tmp_path: Path) -> None:
    _write_skill(tmp_path, "inbox")
    _write_skill(
        tmp_path,
        "deploy",
        "---\nname: deploy-check\ndescription: Verify a deployment.\n"
        "keywords: deploy, release\n---\nCheck the build.\n",
    )
    registry = SkillRegistry.load(tmp_path)
    assert len(registry) == 2
    matches = registry.match("please triage my unread email")
    assert matches and matches[0].name == "inbox-triage"
    assert "inbox-triage" in registry.prompt_section()
    assert registry.get("DEPLOY-CHECK") is not None


def test_missing_directory_is_empty(tmp_path: Path) -> None:
    registry = SkillRegistry.load(tmp_path / "absent")
    assert len(registry) == 0
    assert "No skills" in registry.prompt_section()


def test_skill_tools_round_trip(settings, tmp_path: Path) -> None:
    _write_skill(tmp_path, "inbox")
    registry = SkillRegistry.load(tmp_path)
    context = ToolContext.from_settings(settings, skills=registry)

    listed = list_skills({}, context)
    assert listed.ok
    assert listed.data["skills"][0]["name"] == "inbox-triage"

    read = read_skill({"name": "inbox-triage"}, context)
    assert read.ok
    assert "Draft replies" in read.data["instructions"]

    missing = read_skill({"name": "ghost"}, context)
    assert missing.ok is False
    assert "Unknown skill" in (missing.error or "")
