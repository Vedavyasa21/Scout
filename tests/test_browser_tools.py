"""Browser tool guards, tested with a fake page so CI needs no Chromium."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from scout.security.policy import ApprovalDecision
from scout.tools import ToolContext, browser, build_registry


class FakeElement:
    def __init__(
        self, label: str, kind: str = "", name: str = "", *, search: bool = False, form: str = ""
    ) -> None:
        self.label, self.kind, self.name, self.clicked, self.filled = label, kind, name, 0, None
        self.search, self.form, self.pressed = search, form, []

    def evaluate(self, _js: str) -> dict[str, Any]:
        return {
            "label": self.label,
            "form_label": self.form,
            "type": self.kind,
            "search": self.search,
            "name": self.name,
            "autocomplete": "",
        }

    def count(self) -> int:
        return 1

    def get_attribute(self, attr: str) -> str | None:
        return {"type": self.kind, "name": self.name}.get(attr)

    def inner_text(self, timeout: int = 0) -> str:
        return self.label

    def click(self, timeout: int = 0) -> None:
        self.clicked += 1

    def fill(self, text: str, timeout: int = 0) -> None:
        self.filled = text

    def press(self, key: str) -> None:
        self.pressed.append(key)


class FakePage:
    url = "https://example.com/"

    def __init__(self, element: FakeElement) -> None:
        self.element = element
        self.keyboard = SimpleNamespace(press=lambda key: element.pressed.append(key))

    @property
    def first(self) -> FakeElement:
        return self.element

    def locator(self, _selector: str) -> SimpleNamespace:  # also serves ":focus"
        return SimpleNamespace(first=self.element)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch):
    holder: dict[str, Any] = {}

    def fake_call(fn, _ctx):
        return fn(SimpleNamespace(page=holder["page"]))

    monkeypatch.setattr(browser._BROWSER, "call", fake_call)
    monkeypatch.setattr(browser, "_snapshot", lambda page: {"url": page.url})
    monkeypatch.setattr(browser, "_after_check", lambda page, ctx: None)
    return holder


def _ctx(settings, approver=None) -> ToolContext:
    return ToolContext.from_settings(settings, approver)


class Approve:
    def __init__(self, decision: ApprovalDecision) -> None:
        self.decision, self.asked = decision, 0

    def approve(self, request) -> ApprovalDecision:
        self.asked += 1
        return self.decision


def test_tools_are_registered_in_browser_category() -> None:
    catalog = build_registry().categories()
    assert {"page_open", "page_click", "page_type", "page_read"} <= set(catalog["browser"])


def test_open_refuses_private_addresses(settings) -> None:
    result = browser.page_open({"url": "http://127.0.0.1:8080/admin"}, _ctx(settings))
    assert not result.ok


def test_password_fields_are_never_typed(run, settings) -> None:
    element = FakeElement("", kind="password")
    run["page"] = FakePage(element)
    result = browser.page_type({"ref": 1, "text": "hunter2"}, _ctx(settings))
    assert not result.ok and element.filled is None


def test_plain_click_needs_no_approval(run, settings) -> None:
    element = FakeElement("Read more")
    run["page"] = FakePage(element)
    assert browser.page_click({"ref": 1}, _ctx(settings)).ok
    assert element.clicked == 1


def test_committing_click_is_refused_without_approver(run, settings) -> None:
    element = FakeElement("Place order")
    run["page"] = FakePage(element)
    result = browser.page_click({"ref": 1}, _ctx(settings))
    assert not result.ok and element.clicked == 0


def test_committing_click_follows_the_user_decision(run, settings) -> None:
    element = FakeElement("Delete account")
    run["page"] = FakePage(element)
    denied = Approve(ApprovalDecision.DENY)
    assert not browser.page_click({"ref": 1}, _ctx(settings, denied)).ok
    assert element.clicked == 0 and denied.asked == 1
    allowed = Approve(ApprovalDecision.ALLOW_ONCE)
    assert browser.page_click({"ref": 1}, _ctx(settings, allowed)).ok
    assert element.clicked == 1


def test_slow_approval_does_not_time_out_the_click(run, settings, monkeypatch) -> None:
    """The prompt runs outside the browser job, so a late Allow still clicks once."""
    import concurrent.futures
    import time

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    page = FakePage(FakeElement("Send message"))
    run["page"] = page
    monkeypatch.setattr(  # same semantics as the real call(): a short job timeout
        browser._BROWSER,
        "call",
        lambda fn, _ctx: pool.submit(fn, SimpleNamespace(page=page)).result(timeout=0.05),
    )

    class Slow:
        def approve(self, request) -> ApprovalDecision:
            time.sleep(0.2)
            return ApprovalDecision.ALLOW_ONCE

    assert browser.page_click({"ref": 1}, _ctx(settings, Slow())).ok
    assert page.element.clicked == 1


def test_changed_element_is_not_clicked(run, settings) -> None:
    element = FakeElement("Read more")
    page = FakePage(element)
    run["page"] = page
    calls = iter(["Read more", "Pay now"])  # label differs between inspect and act
    element.evaluate = lambda _js: {**FakeElement(next(calls)).evaluate(_js)}
    result = browser.page_click({"ref": 1}, _ctx(settings))
    assert not result.ok and element.clicked == 0


def test_search_enter_needs_no_approval_but_form_submit_does(run, settings) -> None:
    searchbox = FakeElement("Search", kind="search", search=True, form="Submit")
    page = FakePage(searchbox)
    run["page"] = page
    page.locator = lambda _s: SimpleNamespace(first=searchbox)
    searchbox.count = lambda: 1
    assert browser.page_press({"key": "Enter"}, _ctx(settings)).ok  # no approver needed

    checkout = FakeElement("Card holder", search=False, form="Place order")
    page.locator = lambda _s: SimpleNamespace(first=checkout)
    assert not browser.page_press({"key": "Enter"}, _ctx(settings)).ok
    assert checkout.pressed == []
