"""Web search and readable page fetching.

`search_web` only opens the user's browser. These two tools actually bring the
web into the conversation: `web_search` asks DuckDuckGo's HTML endpoint (no API
key) and `fetch_page` downloads a public page and reduces it to readable text.

Both reuse `security.net`, so loopback/LAN/metadata addresses and non-80/443
ports are refused, redirects are re-checked, and responses are size-capped.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

from scout.security.egress import EgressDeniedError, EgressPolicy
from scout.security.net import UnsafeUrlError, fetch_url
from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

SEARCH_URL = "https://html.duckduckgo.com/html/?q={query}"
MAX_PAGE_BYTES = 2_000_000
FETCH_TIMEOUT = 20.0
TEXT_CONTENT_TYPES = frozenset(
    {
        "text/html",
        "application/xhtml+xml",
        "text/plain",
        "application/json",
        "text/xml",
        "application/xml",
        "application/rss+xml",
        "application/atom+xml",
    }
)


class _DuckDuckGoParser(HTMLParser):
    """Pull result titles, decoded URLs and snippets out of DDG's HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self.anchors: list[str] = []
        self._mode: str | None = None
        self._href = ""
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        attributes = {key: value or "" for key, value in attrs}
        href = attributes.get("href", "")
        classes = attributes.get("class", "").split()
        self.anchors.append(href)
        if "result__a" in classes:
            self._mode = "title"
            self._href = href
            self._text = []
        elif "result__snippet" in classes and self.results:
            self._mode = "snippet"
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._mode:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a" or self._mode is None:
            return
        text = " ".join("".join(self._text).split())
        if self._mode == "title" and text:
            self.results.append(
                {"title": text, "url": _clean_search_url(self._href), "snippet": ""}
            )
        elif self._mode == "snippet" and text and self.results:
            self.results[-1]["snippet"] = text[:300]
        self._mode = None
        self._text = []


class _ReadableParser(HTMLParser):
    """Reduce HTML to visible text while keeping a usable title."""

    SKIP_TAGS = frozenset(
        {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "form"}
    )
    BLOCK_TAGS = frozenset(
        {
            "p",
            "div",
            "br",
            "li",
            "tr",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "section",
            "article",
            "header",
            "footer",
            "nav",
            "blockquote",
            "pre",
            "table",
            "ul",
            "ol",
            "hr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self._chunks: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
            return
        if tag in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "title":
            self._in_title = False
        elif tag in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
        else:
            self._chunks.append(data)


def _clean_search_url(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    try:
        parsed = urlparse(href)
    except ValueError:
        return href
    target = parse_qs(parsed.query).get("uddg")
    if target:
        return unquote(target[0])
    return href


def _external_anchor_results(parser: _DuckDuckGoParser, limit: int) -> list[dict[str, str]]:
    """Fallback for DDG markup changes: keep external anchors with useful text."""
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for href in parser.anchors:
        url = _clean_search_url(href)
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            continue
        host = (parsed.hostname or "").lower()
        if not host or host.endswith("duckduckgo.com"):
            continue
        if url in seen:
            continue
        seen.add(url)
        results.append({"title": url, "url": url, "snippet": ""})
        if len(results) >= limit:
            break
    return results


def _normalise_text(html: str, max_chars: int) -> tuple[str, str, bool]:
    parser = _ReadableParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed markup must not fail the fetch
        pass
    title = " ".join(parser.title.split())
    text = "".join(parser._chunks)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    content = "\n".join(line for line in lines if line)
    if len(content) > max_chars:
        return title, content[:max_chars] + "\n[content truncated]", True
    return title, content, False


def _groq_search(query: str, ctx: ToolContext) -> ToolResult | None:
    """Search through Groq's hosted tool; None means: try the keyless engine instead."""
    from scout.providers import ProviderError
    from scout.providers.groq import GroqProvider

    settings = ctx.settings
    try:
        EgressPolicy(settings.egress_allowlist).check(settings.groq_base_url)
        answer, sources = GroqProvider(
            model=settings.groq_model,
            api_key=settings.groq_key,
            base_url=settings.groq_base_url,
            request_timeout=min(settings.request_timeout, 30.0),
            max_retries=1,
        ).search_web(query)
    except (EgressDeniedError, ProviderError):
        return None
    return ToolResult(
        ok=True,
        data={"query": query, "answer": answer, "sources": sources, "source": "Groq web search"},
    )


def web_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = str(args["query"]).strip()
    max_results = int(args.get("max_results", 5))
    if ctx.settings.groq_key:
        found = _groq_search(query, ctx)
        if found is not None:
            return found
    url = SEARCH_URL.format(query=quote_plus(query))
    try:
        EgressPolicy(ctx.settings.egress_allowlist).check(url)
        fetched = fetch_url(url, max_bytes=1_500_000, timeout=FETCH_TIMEOUT)
    except EgressDeniedError as exc:
        return ToolResult(ok=False, error=str(exc))
    except UnsafeUrlError as exc:
        return ToolResult(ok=False, error=str(exc))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Web search failed: {exc}")

    parser = _DuckDuckGoParser()
    try:
        parser.feed(fetched.body.decode("utf-8", errors="replace"))
        parser.close()
    except Exception as exc:
        return ToolResult(ok=False, error=f"Could not parse search results: {exc}")

    results = [item for item in parser.results if item["url"].startswith("http")][:max_results]
    if not results:
        results = _external_anchor_results(parser, max_results)
    if not results:
        return ToolResult(
            ok=False,
            error=(
                "The search endpoint returned no parseable results. It may be rate "
                "limiting Scout; retry later or use fetch_page with a known URL."
            ),
        )
    return ToolResult(
        ok=True,
        data={
            "query": query,
            "results": results,
            "count": len(results),
            "source": "DuckDuckGo HTML",
            "note": "Call fetch_page to read any result in full.",
        },
    )


def fetch_page(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    url = str(args["url"]).strip()
    max_chars = int(args.get("max_chars", 8_000))
    egress = EgressPolicy(ctx.settings.egress_allowlist)
    try:
        egress.check(url)
        fetched = fetch_url(url, max_bytes=MAX_PAGE_BYTES, timeout=FETCH_TIMEOUT)
        egress.check(fetched.url)
    except EgressDeniedError as exc:
        return ToolResult(ok=False, error=str(exc))
    except UnsafeUrlError as exc:
        return ToolResult(ok=False, error=str(exc))
    except OSError as exc:
        return ToolResult(ok=False, error=f"Could not fetch the page: {exc}")

    content_type = fetched.content_type
    if content_type and content_type not in TEXT_CONTENT_TYPES:
        return ToolResult(
            ok=False,
            error=(
                f"The page is '{content_type}', not readable text. Scout refuses to "
                "download images, archives or other binary content."
            ),
        )

    raw = fetched.body.decode("utf-8", errors="replace")
    if content_type in {"text/html", "application/xhtml+xml"}:
        title, content, truncated = _normalise_text(raw, max_chars)
    else:
        title = ""
        content = raw.strip()
        truncated = len(content) > max_chars
        if truncated:
            content = content[:max_chars] + "\n[content truncated]"

    if not content:
        return ToolResult(
            ok=False,
            error="The page loaded but contained no readable text (it may need JavaScript).",
        )
    return ToolResult(
        ok=True,
        data={
            "url": fetched.url,
            "title": title,
            "content_type": content_type or "unknown",
            "content": content,
            "truncated": truncated or fetched.truncated,
        },
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="web_search",
            description=(
                "Look something up on the web and get the facts back (weather, news, prices, "
                "scores, people). Use this to answer a question yourself."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 400,
                        "description": "Search terms.",
                    },
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "Results to return (default 5).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=web_search,
            tags=("web", "search"),
            category="web",
        )
    )
    registry.register(
        Tool(
            name="fetch_page",
            description=(
                "Download a public web page and return its readable text plus title. "
                "Use it after web_search, or for any documentation URL. Private and "
                "loopback addresses are refused."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "minLength": 8,
                        "maxLength": 2_000,
                        "description": "Public http(s) URL.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1_000,
                        "maximum": 40_000,
                        "description": "Maximum characters of text to return (default 8000).",
                    },
                },
                "required": ["url"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=fetch_page,
            tags=("web", "research"),
            category="web",
        )
    )
