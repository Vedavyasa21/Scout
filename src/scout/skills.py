"""Reusable markdown skills (playbooks) shipped with Scout or installed by users.

A skill is a markdown file with a tiny frontmatter block:

    ---
    name: daily-briefing
    description: Summarize today's calendar and unread mail.
    keywords: briefing, calendar, inbox
    ---
    Step-by-step instructions for the model.

Skills are untrusted local content: they inform the model but never bypass the
tool registry or the approval gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MAX_SKILL_BYTES = 32_000
MAX_SKILLS = 100
MAX_BODY = 20_000


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    keywords: tuple[str, ...]
    body: str
    path: Path

    def summary(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description}


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse the optional `---` header without a YAML dependency."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    meta: dict[str, str] = {}
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
        key, separator, value = line.partition(":")
        if separator:
            meta[key.strip().lower()] = value.strip().strip("\"'")
    if end is None:
        return {}, text
    return meta, "\n".join(lines[end + 1 :]).strip()


def load_skill(path: Path) -> Skill | None:
    try:
        if path.stat().st_size > MAX_SKILL_BYTES:
            return None
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    meta, body = _frontmatter(raw)
    name = meta.get("name", "").strip()
    if not name:
        name = path.parent.name if path.name.upper() == "SKILL.MD" else path.stem
    if not name or not body:
        return None
    keywords = tuple(
        keyword.strip().lower()
        for keyword in meta.get("keywords", "").replace(";", ",").split(",")
        if keyword.strip()
    )
    return Skill(
        name=name[:80],
        description=meta.get("description", "").strip()[:300],
        keywords=keywords,
        body=body[:MAX_BODY],
        path=path,
    )


class SkillRegistry:
    """Loaded skills with simple keyword matching for the prompt."""

    def __init__(self, skills: list[Skill] | None = None) -> None:
        self._skills: dict[str, Skill] = {}
        for skill in skills or []:
            self._skills.setdefault(skill.name.lower(), skill)

    @classmethod
    def load(cls, directory: Path | str | None) -> SkillRegistry:
        if directory is None:
            return cls()
        root = Path(directory)
        if not root.is_dir():
            return cls()
        skills: list[Skill] = []
        for path in sorted(root.rglob("*.md")):
            if len(skills) >= MAX_SKILLS:
                break
            skill = load_skill(path)
            if skill is not None:
                skills.append(skill)
        return cls(skills)

    def __len__(self) -> int:
        return len(self._skills)

    def all(self) -> list[Skill]:
        return sorted(self._skills.values(), key=lambda skill: skill.name.lower())

    def get(self, name: str) -> Skill | None:
        return self._skills.get(name.strip().lower())

    def list_summaries(self) -> list[dict[str, str]]:
        return [skill.summary() for skill in self.all()]

    def match(self, query: str, *, limit: int = 3) -> list[Skill]:
        """Rank skills by name/keyword/description overlap with the request."""
        lowered = query.lower()
        words = {word for word in lowered.replace(",", " ").split() if len(word) > 2}
        scored: list[tuple[int, Skill]] = []
        for skill in self.all():
            score = 0
            if skill.name.lower().replace("-", " ") in lowered:
                score += 6
            for keyword in skill.keywords:
                if keyword and keyword in lowered:
                    score += 4
            name_words = set(skill.name.lower().replace("-", " ").split())
            score += len(words & name_words) * 2
            description_words = set(skill.description.lower().split())
            score += len(words & description_words)
            if score:
                scored.append((score, skill))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [skill for _, skill in scored[:limit]]

    def prompt_section(self) -> str:
        """Catalog inserted into the system prompt (names + descriptions only)."""
        skills = self.all()
        if not skills:
            return "No skills are installed. Use the tools directly."
        lines = [
            "Installed skills (call `read_skill` before following one):",
        ]
        for skill in skills:
            description = skill.description or "(no description)"
            lines.append(f"- {skill.name}: {description}")
        return "\n".join(lines)
