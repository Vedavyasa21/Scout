"""Proactive background monitor: scoring, cooldowns and sensitive windows."""

from __future__ import annotations

from scout.monitor import BackgroundMonitor


def _monitor(snapshot, *, keywords=("build",), threshold=8, clock=None):
    return BackgroundMonitor(
        keywords=keywords,
        threshold=threshold,
        interval=30,
        sampler=lambda: snapshot,
        clock=clock or (lambda: 0.0),
    )


def test_title_match_is_a_high_importance_alert() -> None:
    monitor = _monitor({"title": "Build failed - CI", "process": "chrome", "text": ""})
    alert = monitor.check_once()
    assert alert is not None
    assert alert.importance == 9
    assert alert.matched == ("build",)
    assert "Build failed" in alert.window


def test_ocr_match_scores_below_a_title_match() -> None:
    monitor = _monitor({"title": "Editor", "process": "code", "text": "the build is broken"})
    alert = monitor.check_once()
    assert alert is not None
    assert alert.importance == 8
    assert "the build is broken" in alert.text


def test_threshold_can_suppress_a_match() -> None:
    monitor = _monitor(
        {"title": "Editor", "process": "code", "text": "build"}, threshold=10
    )
    assert monitor.check_once() is None


def test_no_keywords_means_no_samples() -> None:
    monitor = BackgroundMonitor(keywords=[], sampler=lambda: (_ for _ in ()).throw(AssertionError))
    assert monitor.enabled is False
    assert monitor.check_once() is None


def test_sensitive_window_is_never_read() -> None:
    monitor = _monitor(
        {"title": "1Password", "process": "1password", "text": "build", "blocked": True}
    )
    assert monitor.check_once() is None


def test_repeated_matches_are_cooled_down() -> None:
    now = [0.0]
    monitor = _monitor(
        {"title": "Build failed", "process": "chrome", "text": ""},
        clock=lambda: now[0],
    )
    assert monitor.check_once() is not None
    now[0] = 10.0
    assert monitor.check_once() is None
    now[0] = 400.0
    assert monitor.check_once() is not None
