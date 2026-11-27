"""Proactive background monitor.

A deterministic, opt-in watcher: it samples the focused window (and optionally
reads the screen with local OCR) and reports when a configured keyword appears.
It never calls the model, never sends screen text off the machine, and skips
sensitive windows entirely.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from scout.config import Settings
from scout.logging import get_logger

logger = get_logger("monitor")

SENSITIVE_COOLDOWN_SECONDS = 300.0

Sampler = Callable[[], dict[str, Any]]
AlertCallback = Callable[["ProactiveAlert"], None]


@dataclass(frozen=True)
class ProactiveAlert:
    """One important screen observation worth interrupting the user for."""

    title: str
    text: str
    importance: int
    reason: str
    window: str = ""
    matched: tuple[str, ...] = ()
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "text": self.text,
            "importance": self.importance,
            "reason": self.reason,
            "window": self.window,
            "matched": list(self.matched),
            "timestamp": self.timestamp,
        }


def _default_sampler(settings: Settings) -> Sampler:
    """Build a sampler that reads the focused window title and optional OCR."""

    def sample() -> dict[str, Any]:
        from scout.perception import (
            PerceptionError,
            active_window_info,
            capture_screen,
            ocr_image,
            save_screenshot,
        )

        try:
            info = active_window_info()
        except PerceptionError as exc:
            return {"title": "", "process": "", "text": "", "error": str(exc)}
        title = str(info.get("title") or "")
        process = str(info.get("process") or "")
        text = ""
        blocked = any(
            fragment.lower() in title.lower()
            for fragment in settings.screenshot_blocked_titles
        )
        if settings.monitor_ocr and title and not blocked:
            folder = settings.data_dir / "monitor"
            path = None
            try:
                image, _masked = capture_screen(settings.screenshot_blocked_titles)
                path = save_screenshot(image, folder, "watch")
                text = ocr_image(path)
            except PerceptionError:
                text = ""
            finally:
                if path is not None:
                    with contextlib.suppress(OSError):
                        path.unlink(missing_ok=True)
        return {
            "title": title,
            "process": process,
            "text": text,
            "blocked": blocked,
        }

    return sample


class BackgroundMonitor:
    """Periodic keyword watcher with cooldowns and an injectable sampler."""

    def __init__(
        self,
        *,
        keywords: Iterable[str],
        threshold: int = 8,
        interval: float = 30.0,
        sampler: Sampler | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.keywords = tuple(
            keyword.strip().lower() for keyword in keywords if keyword and keyword.strip()
        )
        self.threshold = max(1, min(10, int(threshold)))
        self.interval = max(5.0, float(interval))
        self._sampler = sampler
        self._clock = clock
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._seen: dict[tuple[str, str], float] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> BackgroundMonitor:
        return cls(
            keywords=settings.monitor_keywords,
            threshold=settings.monitor_threshold,
            interval=settings.monitor_interval,
            sampler=_default_sampler(settings),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.keywords)

    def check_once(self) -> ProactiveAlert | None:
        """Sample once and return the highest-scoring fresh alert, if any."""
        if not self.keywords or self._sampler is None:
            return None
        snapshot = self._sampler() or {}
        title = str(snapshot.get("title") or "")
        process = str(snapshot.get("process") or "")
        text = str(snapshot.get("text") or "")
        if snapshot.get("blocked"):
            return None

        haystack_title = f"{title} {process}".lower()
        haystack_text = text.lower()
        matches: list[tuple[int, str, str]] = []
        for keyword in self.keywords:
            if keyword in haystack_title:
                matches.append((9, keyword, "title"))
            elif keyword in haystack_text:
                matches.append((8, keyword, "screen"))
        if not matches:
            return None

        importance = max(score for score, _, _ in matches)
        if importance < self.threshold:
            return None
        fresh = [
            item
            for item in matches
            if self._is_fresh(item[1], title)
        ]
        if not fresh:
            return None

        keyword, where = fresh[0][1], fresh[0][2]
        for match in fresh:
            self._seen[(match[1], title)] = self._clock()

        snippet = ""
        if where == "screen":
            index = haystack_text.find(keyword)
            start = max(0, index - 80)
            snippet = " ".join(text[start : index + len(keyword) + 120].split())
        if not snippet:
            snippet = title or process or "a watched window is active"
        return ProactiveAlert(
            title="Scout noticed something",
            text=f"'{keyword}' appeared in {where}. {snippet}".strip()[:400],
            importance=importance,
            reason=f"keyword match in {where}",
            window=title[:200],
            matched=tuple(match[1] for match in fresh[:3]),
        )

    def _is_fresh(self, keyword: str, title: str) -> bool:
        last = self._seen.get((keyword, title))
        return last is None or (self._clock() - last) >= SENSITIVE_COOLDOWN_SECONDS

    def start(self, on_alert: AlertCallback) -> BackgroundMonitor:
        """Start a daemon watcher thread; safe to call once."""
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()

        def loop() -> None:
            while not self._stop.is_set():
                try:
                    alert = self.check_once()
                except Exception:  # a watcher must never crash the app
                    logger.exception("background monitor sample failed")
                    alert = None
                if alert is not None:
                    try:
                        on_alert(alert)
                    except Exception:
                        logger.exception("background monitor callback failed")
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=loop, name="scout-monitor", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None
