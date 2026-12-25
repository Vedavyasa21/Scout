"""SSRF-safe outbound HTTP for Scout's own fetches.

`fetch_page` and `web_search` run in Scout, not in the model, so they are the
place where a model-chosen URL could otherwise reach the loopback interface,
the LAN, or a cloud metadata endpoint. Every hop (initial URL and each redirect)
is resolved and checked before a connection is used.

This is a best-effort guard, not a network sandbox: DNS can change between the
check and the connection. It blocks the ordinary SSRF patterns the web tools
would otherwise expose.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443})
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "metadata",
        "metadata.google.internal",
        "instance-data",
    }
)


class UnsafeUrlError(ValueError):
    """Raised when a URL would reach a private, loopback or metadata address."""


@dataclass(frozen=True)
class Fetched:
    """One completed HTTP fetch."""

    url: str
    content_type: str
    body: bytes
    truncated: bool
    charset: str = ""

    def text(self) -> str:
        """The body as text, in the encoding the server or the page itself names."""
        named = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", self.body[:2048], re.I)
        charset = self.charset or (named.group(1).decode("ascii", "ignore") if named else "")
        try:
            return self.body.decode(charset or "utf-8", errors="replace")
        except LookupError:  # an encoding Python does not know
            return self.body.decode("utf-8", errors="replace")


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
        or getattr(address, "is_site_local", False)
    )


def _resolve(host: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise UnsafeUrlError(f"Could not resolve host '{host}'.") from exc
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            addresses.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            continue
    return addresses


def ensure_public_url(url: str) -> str:
    """Return `url` when it is a public http(s) URL, else raise UnsafeUrlError."""
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrlError("Only http:// and https:// URLs can be fetched.")
    if parsed.username or parsed.password:
        raise UnsafeUrlError("URLs with embedded credentials are refused.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UnsafeUrlError("The URL has no host.")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrlError("The URL has an invalid port.") from exc
    if port not in ALLOWED_PORTS:
        raise UnsafeUrlError("Only ports 80 and 443 are allowed.")
    if host in BLOCKED_HOSTNAMES or host.endswith(".localhost"):
        raise UnsafeUrlError(f"'{host}' is a local address and is refused.")

    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        addresses = _resolve(host, port)
    else:
        addresses = [literal]

    if not addresses:
        raise UnsafeUrlError(f"Could not resolve host '{host}'.")
    for address in addresses:
        if not _is_public(address):
            raise UnsafeUrlError(f"'{host}' resolves to the private address {address}; refused.")
    return url


class _SafeRedirectHandler(HTTPRedirectHandler):
    """Validate every redirect target before urllib follows it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        ensure_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_url(
    url: str,
    *,
    max_bytes: int = 2_000_000,
    timeout: float = 20.0,
    headers: dict[str, str] | None = None,
) -> Fetched:
    """Fetch a public URL with redirect validation and a hard size cap."""
    ensure_public_url(url)
    request_headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "en-US,en;q=0.8",
    }
    request_headers.update(headers or {})
    request = Request(url, headers=request_headers)
    opener = build_opener(_SafeRedirectHandler())
    try:
        response = opener.open(request, timeout=timeout)
    except UnsafeUrlError:
        raise
    except Exception as exc:  # urllib raises URLError/HTTPError/socket errors
        raise OSError(f"Request failed: {exc}") from exc

    with response:
        final_url = response.geturl()
        ensure_public_url(final_url)
        body = response.read(max_bytes + 1)
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        charset = response.headers.get_content_charset() or ""

    return Fetched(
        url=final_url,
        content_type=content_type,
        body=body[:max_bytes],
        truncated=len(body) > max_bytes,
        charset=charset,
    )
