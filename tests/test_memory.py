"""Durable memory store and its tools."""

from __future__ import annotations

from pathlib import Path

from scout.memory import MemoryStore
from scout.tools import ToolContext
from scout.tools.memory_tools import forget_memory, recall, remember


def _store(tmp_path: Path) -> MemoryStore:
    return MemoryStore(tmp_path / "memory.db")


def test_remember_and_search_by_keyword(tmp_path: Path) -> None:
    store = _store(tmp_path)
    saved = store.remember("The user prefers dark mode in VS Code", tags="editor, theme")
    assert saved["id"] > 0
    assert saved["duplicate"] is False

    hits = store.search("dark theme")
    assert hits
    assert "dark mode" in hits[0]["text"]


def test_duplicate_note_is_updated_not_repeated(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.remember("Project deadline is Friday")
    second = store.remember("Project deadline is Friday")
    assert second["id"] == first["id"]
    assert second["duplicate"] is True
    assert store.stats()["memories"] == 1


def test_search_ranks_exact_phrase_first(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("Weekly review every Monday morning")
    store.remember("The Monday deploy failed once")
    hits = store.search("weekly review")
    assert hits[0]["text"].startswith("Weekly review")


def test_forget_removes_a_note(tmp_path: Path) -> None:
    store = _store(tmp_path)
    saved = store.remember("Temporary note")
    assert store.forget(saved["id"]) is True
    assert store.forget(saved["id"]) is False
    assert store.stats()["memories"] == 0


def test_conversation_recall_and_pruning_shape(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.record_exchange("s1", "How is the scraper?", "It is healthy.")
    hits = store.search_exchanges("scraper")
    assert hits and hits[0]["assistant_text"] == "It is healthy."
    assert store.stats()["exchanges"] == 1


def test_context_note_is_labelled_untrusted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.remember("The user's timezone is Europe/London")
    note = store.context_note("timezone")
    assert "<memory>" in note
    assert "untrusted" in note.lower()
    assert "Europe/London" in note


def test_context_note_is_empty_without_matches(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.context_note("nothing stored yet") == ""


def test_memory_tools_report_disabled_store(settings) -> None:
    context = ToolContext.from_settings(settings)
    assert remember({"text": "x"}, context).ok is False
    assert recall({"query": "x"}, context).ok is False
    assert forget_memory({"memory_id": 1}, context).ok is False


def test_memory_tools_round_trip(settings, tmp_path: Path) -> None:
    store = _store(tmp_path)
    context = ToolContext.from_settings(settings, memory=store)
    saved = remember({"text": "Ship on Thursdays", "kind": "preference"}, context)
    assert saved.ok and saved.data["id"] > 0

    found = recall({"query": "Thursdays"}, context)
    assert found.ok
    assert found.data["count"] == 1
    assert found.data["notes"][0]["text"] == "Ship on Thursdays"

    removed = forget_memory({"memory_id": saved.data["id"]}, context)
    assert removed.ok
    assert store.stats()["memories"] == 0
