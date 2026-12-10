"""Authorization checks use PostgreSQL fakes and fail closed on errors."""
from backend import authorization


class FakeConnection:
    def __init__(self, user, machines=()):
        self.user = user
        self.machines = machines
        self.closed = False

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, query, params=None):
        if "public.usermanager" in query:
            assert params == ("17",)
            assert "operatormachines" in query and "machineselected" in query
        elif "public.devicesettings" in query:
            assert params is None
        else:
            raise AssertionError(f"Unexpected SQL: {query}")

    def fetchall(self):
        return [(machine,) for machine in self.machines]

    def fetchone(self):
        return self.user

    def close(self):
        self.closed = True


def test_access_is_limited_to_explicit_postgres_assignments(monkeypatch):
    # Exercise the FactoryDB table lookup directly; the global test fixture
    # normally installs a FactoryDB-shaped in-memory source.
    authorization.configure_permission_provider_for_testing(None)
    conn = FakeConnection((3, "_FACTORY00001D01M13&&_FACTORY00001D01M16&&", ""))
    monkeypatch.setattr(authorization, "get_connection", lambda: conn)

    assert authorization.get_authorized_machine_ids("17") == {"_FACTORY00001D01M13", "_FACTORY00001D01M16"}
    assert authorization.is_machine_authorized("17", "_FACTORY00001D01M13")
    assert not authorization.is_machine_authorized("17", "_FACTORY00001D01M18")
    assert conn.closed


def test_permission_provider_failure_denies_access():
    def broken_provider(_user_id):
        raise RuntimeError("permission service unavailable")

    authorization.configure_permission_provider_for_testing(broken_provider)
    try:
        assert authorization.get_authorized_machine_ids("17") == set()
        assert not authorization.is_machine_authorized("17", "_FACTORY00001D01M13")
    finally:
        authorization.configure_permission_provider_for_testing(None)


def test_permission_changes_apply_on_the_next_authorization_check():
    permissions = {"17": {"_FACTORY00001D01M13"}}
    authorization.configure_permission_provider_for_testing(lambda uid: permissions.get(uid, set()))
    try:
        assert authorization.is_machine_authorized("17", "_FACTORY00001D01M13")
        assert not authorization.is_machine_authorized("17", "_FACTORY00001D01M16")
        permissions["17"].clear()
        assert not authorization.is_machine_authorized("17", "_FACTORY00001D01M13")
    finally:
        authorization.configure_permission_provider_for_testing(None)


def test_unknown_inactive_or_unassigned_user_has_no_access(monkeypatch):
    for user in (None, (0, "_FACTORY00001D01M13&&", "_FACTORY00001D01M13&&"), (4, "_FACTORY00001D01M13&&", "_FACTORY00001D01M13&&")):
        monkeypatch.setattr(authorization, "get_connection", lambda user=user: FakeConnection(user))
        assert authorization.get_authorized_machine_ids("17") == set()


def test_admin_and_supervisor_explicit_selection_limits_scope(monkeypatch):
    authorization.configure_permission_provider_for_testing(None)
    for user_type in (1, 2):
        conn = FakeConnection((user_type, "-", "_FACTORY00001D01M16&&_FACTORY00001D01M18&&"), machines=("_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"))
        monkeypatch.setattr(authorization, "get_connection", lambda conn=conn: conn)
        assert authorization.get_authorized_machine_ids("17") == {"_FACTORY00001D01M16", "_FACTORY00001D01M18"}


def test_admin_and_supervisor_blank_selection_means_all_machines_like_factory_data(monkeypatch):
    # Utility.GetUserIDStringQuery: no "&&" in machineselected -> ARRAY(select machineid from devicesettings).
    authorization.configure_permission_provider_for_testing(None)
    for user_type in (1, 2):
        for selected in (None, "", "-", "_FACTORY00001D01M16"):
            conn = FakeConnection((user_type, "", selected), machines=("_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"))
            monkeypatch.setattr(authorization, "get_connection", lambda conn=conn: conn)
            assert authorization.get_authorized_machine_ids("17") == {"_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"}
            assert conn.closed


def test_operator_blank_selection_still_means_no_machines(monkeypatch):
    # FactoryDB gives operators ARRAY[]::text[] when operatormachines has no "&&".
    authorization.configure_permission_provider_for_testing(None)
    for operator_machines in (None, "", "_FACTORY00001D01M13"):
        conn = FakeConnection((3, operator_machines, "_FACTORY00001D01M13&&_FACTORY00001D01M16&&"), machines=("_FACTORY00001D01M13", "_FACTORY00001D01M16"))
        monkeypatch.setattr(authorization, "get_connection", lambda conn=conn: conn)
        assert authorization.get_authorized_machine_ids("17") == set()


def test_postgres_failure_denies_access(monkeypatch):
    authorization.configure_permission_provider_for_testing(None)
    monkeypatch.setattr(authorization, "get_connection", lambda: (_ for _ in ()).throw(RuntimeError("db down")))

    assert authorization.get_authorized_machine_ids("17") == set()
