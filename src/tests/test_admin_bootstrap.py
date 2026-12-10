"""The web app has no environment-driven account bootstrap."""
import inspect

import backend.auth as auth


def test_no_public_or_environment_admin_bootstrap_exists():
    assert not hasattr(auth, "create_user")
    assert not hasattr(auth, "bootstrap_admin_from_env")
    assert "ADMIN_USERNAME" not in inspect.getsource(auth)
    assert "ADMIN_PASSWORD" not in inspect.getsource(auth)


def test_documented_factory_data_roles_are_mapped_in_one_layer():
    assert auth.ROLE_BY_FACTORY_TYPE == {1: "admin", 2: "manager", 3: "operator"}
    assert auth.ROLE_BY_FACTORY_TYPE.get(0, "unassigned") == "unassigned"
