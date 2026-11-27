"""Online/offline detection for the hybrid brain.

The probe is a short TCP connect to the provider host. It is deliberately
cheap and cached: the agent must not pay a network round trip on every model
turn, and a transient DNS hiccup should not permanently pin it offline.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Callable

Probe = Callable[[str, int, float], bool]


def tcp_probe(host: str, port: int, timeout: float = 2.0) -> bool:
    """Return True when a TCP connection to host:port can be established."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ConnectivityMonitor:
    """Cached online/offline state with an injectable probe for tests."""

    def __init__(
        self,
        *,
        host: str = "generativelanguage.googleapis.com",
        port: int = 443,
        interval: float = 30.0,
        probe: Probe | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.host = host
        self.port = port
        self.interval = interval
        self._probe = probe or tcp_probe
        self._clock = clock
        self._last_check = float("-inf")
        self._online = True

    def is_online(self, *, force: bool = False) -> bool:
        """Check connectivity, reusing the cached result inside the interval."""
        now = self._clock()
        if force or now - self._last_check >= self.interval:
            self._online = bool(self._probe(self.host, self.port, 2.0))
            self._last_check = now
        return self._online

    def mark_offline(self) -> None:
        """Record a provider failure immediately so the next call falls back."""
        self._online = False
        self._last_check = self._clock()

    @property
    def mode(self) -> str:
        return "online" if self._online else "offline"
