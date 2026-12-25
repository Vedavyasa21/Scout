"""Web tools: SSRF guard, readable text and search parsing (no network)."""

from __future__ import annotations

import ipaddress

import pytest

from scout.security.net import Fetched, UnsafeUrlError, ensure_public_url
from scout.tools import ToolContext
from scout.tools.web import (
    _clean_search_url,
    _DuckDuckGoParser,
    _normalise_text,
    fetch_page,
    web_search,
)


def _ctx(settings) -> ToolContext:
    return ToolContext.from_settings(settings)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/admin",
        "http://127.0.0.1:80/",
        "https://10.0.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://metadata.google.internal/",
        "ftp://example.com/file",
        "https://example.com:8080/",
        "https://user:pass@example.com/",
    ],
)
def test_private_and_unsupported_urls_are_refused(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        ensure_public_url(url)


def test_public_https_url_is_accepted(monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.security.net._resolve",
        lambda host, port: [ipaddress.ip_address("93.184.216.34")],
    )
    assert ensure_public_url("https://example.com/docs") == "https://example.com/docs"


def test_html_is_reduced_to_readable_text() -> None:
    html = """
    <html><head><title>  Hello  World </title><style>.x{color:red}</style></head>
    <body><script>alert('x')</script><h1>Heading</h1><p>First   paragraph.</p>
    <p>Second&nbsp;line.</p></body></html>
    """
    title, text, truncated = _normalise_text(html, 10_000)
    assert title == "Hello World"
    assert "Heading" in text
    assert "First paragraph." in text
    assert "alert" not in text
    assert "color:red" not in text
    assert truncated is False


def test_text_is_truncated() -> None:
    _title, text, truncated = _normalise_text("<p>" + "word " * 100 + "</p>", 20)
    assert truncated is True
    assert text.endswith("[content truncated]")


def test_search_redirect_url_is_decoded() -> None:
    href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1&rut=x"
    assert _clean_search_url(href) == "https://example.com/a?b=1"


def test_duckduckgo_results_are_parsed() -> None:
    html = """
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fone">
      First <b>result</b>
    </a>
    <a class="result__snippet" href="#">A useful snippet.</a>
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Ftwo">
      Second result
    </a>
    """
    parser = _DuckDuckGoParser()
    parser.feed(html)
    parser.close()
    assert [item["url"] for item in parser.results] == [
        "https://example.com/one",
        "https://example.com/two",
    ]
    assert parser.results[0]["snippet"] == "A useful snippet."


def test_fetch_page_refuses_localhost(settings) -> None:
    result = fetch_page({"url": "http://localhost/"}, _ctx(settings))
    assert not result.ok
    assert "refused" in (result.error or "").lower()


def test_fetch_page_extracts_text(monkeypatch, settings) -> None:
    monkeypatch.setattr(
        "scout.tools.web.fetch_url",
        lambda *a, **k: Fetched(
            url="https://example.com/",
            content_type="text/html",
            body=b"<html><title>Doc</title><body><p>Hello page.</p></body></html>",
            truncated=False,
        ),
    )
    result = fetch_page({"url": "https://example.com/"}, _ctx(settings))
    assert result.ok
    assert result.data["title"] == "Doc"
    assert "Hello page." in result.data["content"]


def test_fetch_page_refuses_binary_content(monkeypatch, settings) -> None:
    monkeypatch.setattr(
        "scout.tools.web.fetch_url",
        lambda *a, **k: Fetched(
            url="https://example.com/a.pdf",
            content_type="application/pdf",
            body=b"%PDF",
            truncated=False,
        ),
    )
    result = fetch_page({"url": "https://example.com/a.pdf"}, _ctx(settings))
    assert not result.ok
    assert "not readable text" in (result.error or "")


def test_fetch_page_respects_egress_allowlist(monkeypatch, settings) -> None:
    settings.egress_allowlist = ["docs.example.com"]
    result = fetch_page({"url": "https://other.example.org/"}, _ctx(settings))
    assert not result.ok
    assert "Egress blocked" in (result.error or "")


def test_web_search_returns_results(monkeypatch, settings) -> None:
    body = b"""
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa">A</a>
    <a class="result__snippet">Snippet A.</a>
    <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fb">B</a>
    """
    monkeypatch.setattr(
        "scout.tools.web.fetch_url",
        lambda *a, **k: Fetched(
            url="https://html.duckduckgo.com/html/",
            content_type="text/html",
            body=body,
            truncated=False,
        ),
    )
    result = web_search({"query": "scout agent", "max_results": 5}, _ctx(settings))
    assert result.ok
    assert result.data["count"] == 2
    assert result.data["results"][0]["title"] == "A"
    assert result.data["results"][0]["snippet"] == "Snippet A."


def test_web_search_reports_unparseable_results(monkeypatch, settings) -> None:
    monkeypatch.setattr(
        "scout.tools.web.fetch_url",
        lambda *a, **k: Fetched(
            url="https://html.duckduckgo.com/html/",
            content_type="text/html",
            body=b"<html><body>blocked</body></html>",
            truncated=False,
        ),
    )
    result = web_search({"query": "x"}, _ctx(settings))
    assert not result.ok
    assert "no parseable results" in (result.error or "").lower()


def test_result_links_keep_their_own_escapes() -> None:
    from urllib.parse import quote

    from scout.tools.web import _clean_search_url

    page = "https://example.com/wiki/C%23?q=50%25"
    assert _clean_search_url(f"//duckduckgo.com/l/?uddg={quote(page, safe='')}") == page


def test_a_page_wrapped_in_a_form_is_still_readable() -> None:
    from scout.tools.web import _normalise_text

    html = "<body><form><h1>Results</h1><select><option>x</option></select></form></body>"
    assert _normalise_text(html, 100)[1] == "Results"


def test_pages_in_older_encodings_are_readable() -> None:
    page = '<meta charset="windows-1252"><p>caf\u00e9</p>'.encode("cp1252")

    assert "caf\u00e9" in Fetched("u", "text/html", page, False).text()
    assert (
        "caf\u00e9"
        in Fetched("u", "text/html", "caf\u00e9".encode("cp1252"), False, "cp1252").text()
    )
    assert "caf\u00e9" in Fetched("u", "text/html", "caf\u00e9".encode(), False, "no-such").text()
