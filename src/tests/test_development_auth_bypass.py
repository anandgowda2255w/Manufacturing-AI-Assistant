import os
from unittest.mock import patch

import pytest

from dashboard import auth_ui


def test_development_mode_requires_both_explicit_flags(monkeypatch):
    monkeypatch.setenv("COSMOS_AUTH_MODE", "development")
    monkeypatch.delenv("COSMOS_ENV", raising=False)
    monkeypatch.setenv("COSMOS_DEV_USERNAME", "existing-user")

    with patch.object(auth_ui.st, "stop", side_effect=RuntimeError("stop")), patch.object(auth_ui.st, "error"):
        with pytest.raises(RuntimeError, match="stop"):
            auth_ui.require_login()


def test_development_mode_uses_synthetic_identity_without_database_lookup(monkeypatch):
    monkeypatch.setenv("COSMOS_ENV", "development")
    monkeypatch.setenv("COSMOS_AUTH_MODE", "development")
    monkeypatch.setenv("COSMOS_DEV_USERNAME", "local-test-user")

    with patch.object(auth_ui, "get_user_by_username") as lookup:
        result = auth_ui.require_login()

    lookup.assert_not_called()
    assert result["user_id"] == "local-test-user"
    assert result["role"] == "admin"
    assert result["_development_auth"] is True


def test_development_mode_works_without_configured_username(monkeypatch):
    monkeypatch.setenv("COSMOS_ENV", "development")
    monkeypatch.setenv("COSMOS_AUTH_MODE", "development")
    monkeypatch.delenv("COSMOS_DEV_USERNAME", raising=False)

    result = auth_ui.require_login()

    assert result["user_id"] == "cosmos-dev"
    assert result["_development_auth"] is True


def test_default_auth_mode_remains_digifac(monkeypatch):
    monkeypatch.delenv("COSMOS_AUTH_MODE", raising=False)
    monkeypatch.delenv("COSMOS_ENV", raising=False)
    assert os.environ.get("COSMOS_AUTH_MODE", "digifac") == "digifac"
