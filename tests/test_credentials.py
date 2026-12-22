"""The API key store, against the real Windows Credential Manager but its own entry."""

from __future__ import annotations

import sys
import uuid

import pytest

from scout.security import credentials


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Credential Manager")
def test_key_round_trip(monkeypatch) -> None:
    monkeypatch.setattr(credentials, "TARGET", f"scout-test/{uuid.uuid4()}")
    assert credentials.load_credential() is None
    try:
        assert credentials.save_credential("  first-key ")
        assert credentials.load_credential() == "first-key"
        assert credentials.save_credential("second-key")
        assert credentials.load_credential() == "second-key"
        assert not credentials.save_credential("   ")
    finally:
        assert credentials.delete_credential()
    assert credentials.load_credential() is None
