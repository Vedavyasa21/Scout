"""HTTP client for the Google Workspace Apps Script web app bridge.

No OAuth server, client secret or service account is needed: the user deploys a
small Apps Script web app under their own account and Scout sends it JSON
actions. The bridge is only called when the user has configured a URL.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from scout.config import Settings
from scout.security.egress import EgressDeniedError, EgressPolicy


class WorkspaceError(Exception):
    """Raised for a bridge failure. Never includes the deployment URL or token."""


class WorkspaceBridge:
    """Minimal JSON-over-HTTP client for a deployed Apps Script web app."""

    def __init__(self, url: str, *, token: str = "", timeout: float = 45.0) -> None:
        cleaned = url.strip()
        if not cleaned.lower().startswith("https://"):
            raise WorkspaceError(
                "The Apps Script URL must start with https:// (deploy it as a web app)."
            )
        self.url = cleaned
        self.token = token
        self.timeout = timeout

    def call(self, action: str, params: dict[str, Any] | None = None) -> Any:
        payload: dict[str, Any] = {"action": action}
        if self.token:
            payload["token"] = self.token
        if params:
            payload.update(params)
        request = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise WorkspaceError(
                f"The Apps Script bridge returned HTTP {exc.code}. Re-deploy the web app "
                "and allow access to Anyone."
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise WorkspaceError(f"Could not reach the Apps Script bridge: {exc}") from exc

        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            preview = " ".join(body.split())[:160]
            raise WorkspaceError(
                "The Apps Script bridge returned a non-JSON response. Check that the "
                f"deployment is a web app with access to Anyone ({preview or 'empty'})."
            ) from exc
        if not isinstance(data, dict):
            raise WorkspaceError("The Apps Script bridge returned an unexpected payload.")
        if data.get("ok") is False:
            raise WorkspaceError(str(data.get("error") or "The bridge reported a failure."))
        return data.get("result", data)


def bridge_from_settings(settings: Settings) -> WorkspaceBridge:
    """Build the bridge, enforcing the egress allowlist when one is configured."""
    url = settings.google_script_url.strip()
    if not url:
        raise WorkspaceError(
            "Google Workspace is not configured. Deploy apps_script/workspace_bridge.gs "
            "and set SCOUT_GOOGLE_SCRIPT_URL."
        )
    try:
        EgressPolicy(settings.egress_allowlist).check(url)
    except EgressDeniedError as exc:
        raise WorkspaceError(str(exc)) from exc
    return WorkspaceBridge(
        url,
        token=settings.google_script_token,
        timeout=min(settings.request_timeout, 60.0),
    )
