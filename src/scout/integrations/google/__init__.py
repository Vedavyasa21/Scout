"""Google Workspace bridge."""

from scout.integrations.google.apps_script import (
    WorkspaceBridge,
    WorkspaceError,
    bridge_from_settings,
)

__all__ = ["WorkspaceBridge", "WorkspaceError", "bridge_from_settings"]
