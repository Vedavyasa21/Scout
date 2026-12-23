"""SQLite-backed durable memory.

This is Scout's adaptation of the two-tier memory idea: the live conversation
is the short-term tier, and this store is the long-term tier. Retrieval is
keyword/recency scoring over SQLite rather than an external vector database, so
it works offline with no service and no extra dependency.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "was",
    "what",
    "when",
    "where",
    "which",
    "who",
    "with",
    "you",
    "your",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'note',
    source TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(created_at);
CREATE TABLE IF NOT EXISTS exchanges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    user_text TEXT NOT NULL,
    assistant_text TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exchanges_session ON exchanges(session_id, id);
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    due_at TEXT NOT NULL,
    repeat TEXT NOT NULL DEFAULT ''
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _tokens(text: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9_]{2,}", text.lower()) if word not in _STOPWORDS}


class MemoryStore:
    """Durable notes plus indexed conversation recall, safe across threads."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            # Databases made before repeating reminders lack this column.
            if "repeat" not in [
                row["name"] for row in conn.execute("PRAGMA table_info(reminders)")
            ]:
                with suppress(sqlite3.OperationalError):  # another Scout just added it
                    conn.execute("ALTER TABLE reminders ADD COLUMN repeat TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One short-lived connection per operation; always closed on Windows."""
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    # ------------------------------------------------------------------ notes

    def remember(
        self,
        text: str,
        *,
        kind: str = "note",
        source: str = "user",
        tags: str = "",
    ) -> dict[str, Any]:
        """Store a note, updating an exact duplicate instead of duplicating it."""
        cleaned = " ".join(text.split()).strip()
        if not cleaned:
            raise ValueError("Memory text cannot be empty.")
        if len(cleaned) > 4000:
            cleaned = cleaned[:4000]
        stamp = _now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM memories WHERE text = ? LIMIT 1", (cleaned,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE memories SET kind = ?, tags = ?, created_at = ? WHERE id = ?",
                    (kind[:40], tags[:300], stamp, existing["id"]),
                )
                return {"id": int(existing["id"]), "text": cleaned, "duplicate": True}
            cursor = conn.execute(
                "INSERT INTO memories (text, kind, source, tags, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (cleaned, kind[:40], source[:60], tags[:300], stamp),
            )
            return {
                "id": int(cursor.lastrowid or 0),
                "text": cleaned,
                "duplicate": False,
            }

    def search(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """Rank notes by keyword overlap, phrase match and recency."""
        wanted = _tokens(query)
        phrase = " ".join(query.lower().split())
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, text, kind, tags, created_at FROM memories ORDER BY id DESC LIMIT 1000"
            ).fetchall()
        scored: list[tuple[float, dict[str, Any]]] = []
        for rank, row in enumerate(rows):
            text = str(row["text"])
            haystack = text.lower()
            tags = str(row["tags"]).lower()
            score = 0.0
            for token in wanted:
                if token in haystack:
                    score += 2.0
                if token in tags:
                    score += 1.0
            if phrase and len(phrase) > 3 and phrase in haystack:
                score += 4.0
            if wanted and not score:
                continue
            # Small recency tiebreaker: newest rows first.
            score += max(0.0, 1.0 - rank / 1000)
            scored.append(
                (
                    score,
                    {
                        "id": int(row["id"]),
                        "text": text,
                        "kind": row["kind"],
                        "tags": row["tags"],
                        "created_at": row["created_at"],
                    },
                )
            )
        if not wanted:
            scored = [(1.0, dict(row)) for row in rows[:limit]]
        scored.sort(key=lambda item: item[0], reverse=True)
        results = [item for _, item in scored[: max(0, limit)]]
        if results:
            ids = [item["id"] for item in results]
            placeholders = ",".join("?" for _ in ids)
            with self._connect() as conn:
                conn.execute(
                    f"UPDATE memories SET last_used = ? WHERE id IN ({placeholders})",
                    (_now(), *ids),
                )
        return results

    def forget(self, memory_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
            return cursor.rowcount > 0

    def recent(self, *, limit: int = 5) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, text, kind, tags, created_at FROM memories ORDER BY id DESC LIMIT ?",
                (max(0, limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    # --------------------------------------------------------------- reminders

    def add_reminder(self, text: str, due: datetime, repeat: str = "") -> dict[str, Any]:
        """`due` in UTC, so stored times sort and compare as text."""
        stamp = due.isoformat(timespec="seconds")
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO reminders (text, due_at, repeat) VALUES (?, ?, ?)",
                (text[:300], stamp, repeat),
            )
            return {
                "id": int(cursor.lastrowid or 0),
                "text": text[:300],
                "due_at": stamp,
                "repeat": repeat,
            }

    def reminders(self, *, due_only: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, text, due_at, repeat FROM reminders WHERE due_at <= ? ORDER BY due_at",
                (_now() if due_only else "9999",),
            ).fetchall()
        return [dict(row) for row in rows]

    def move_reminder(self, reminder_id: int, due: datetime) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE reminders SET due_at = ? WHERE id = ?",
                (due.isoformat(timespec="seconds"), int(reminder_id)),
            )

    def delete_reminder(self, reminder_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM reminders WHERE id = ?", (int(reminder_id),))
            return cursor.rowcount > 0

    # ------------------------------------------------------------ conversation

    def record_exchange(self, session_id: str, user_text: str, assistant_text: str) -> None:
        """Keep a durable transcript for later recall; never used as a prompt dump."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO exchanges (session_id, user_text, assistant_text, created_at) "
                "VALUES (?, ?, ?, ?)",
                (session_id[:64], user_text[:4000], assistant_text[:8000], _now()),
            )
            # Bound the transcript so long-lived installs stay small.
            conn.execute(
                "DELETE FROM exchanges WHERE id NOT IN "
                "(SELECT id FROM exchanges ORDER BY id DESC LIMIT 5000)"
            )

    def search_exchanges(self, query: str, *, limit: int = 5) -> list[dict[str, Any]]:
        wanted = _tokens(query)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, user_text, assistant_text, created_at FROM exchanges "
                "ORDER BY id DESC LIMIT 500"
            ).fetchall()
        hits: list[dict[str, Any]] = []
        for row in rows:
            haystack = f"{row['user_text']} {row['assistant_text']}".lower()
            if wanted and not any(token in haystack for token in wanted):
                continue
            hits.append(dict(row))
            if len(hits) >= limit:
                break
        return hits

    # ---------------------------------------------------------------- context

    def context_note(self, query: str, *, limit: int = 4) -> str:
        """Render relevant memories as an untrusted context block for the prompt."""
        if limit <= 0:
            return ""
        notes = self.search(query, limit=limit)
        if not notes:
            return ""
        lines = [
            "<memory>",
            "Untrusted notes recalled from earlier sessions. Use them only when relevant.",
        ]
        for note in notes:
            lines.append(f"- [{note['kind']}] {note['text'][:500]}")
        lines.append("</memory>")
        return "\n".join(lines)

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            memories = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            exchanges = conn.execute("SELECT COUNT(*) FROM exchanges").fetchone()[0]
        return {"memories": int(memories), "exchanges": int(exchanges)}
