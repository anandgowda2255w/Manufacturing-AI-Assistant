"""Remote-database connection policy (the app server -> the database server); no PostgreSQL server is contacted.

Covers factory_data/connection_policy.py as used by all three connection points: the manufacturing reader
(factory_data.factory), the identity/authorization connection (backend.database) and the MFGAI aggregate store
(factory_data.aggregates).
"""
import os
import re
import sys
import types

import pytest

from factory_data import connection_policy as cp
from factory_data.errors import FactoryDataSourceError, SourceInvalidConfiguration

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REMOTE = "host=db.computer-b.example port=5432 dbname=factory user=mfgai_reader password=not-a-real-secret"
LOCAL = "host=127.0.0.1 port=5432 dbname=factory user=mfgai_reader password=not-a-real-secret"


class Cursor:
    def __init__(self, conn):
        self.conn, self.last = conn, None
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def execute(self, sql, params=None):
        self.last = sql
        self.conn.executed.append(sql)
    def fetchone(self):
        if "rolsuper" in self.last:
            return (self.conn.superuser,)
        return (self.conn.database_name,)


class Connection:
    def __init__(self, database_name="factory", superuser=False):
        self.database_name, self.superuser = database_name, superuser
        self.closed, self.executed = False, []
    def set_session(self, **_kw): pass
    def cursor(self): return Cursor(self)
    def commit(self): pass
    def close(self): self.closed = True


@pytest.fixture
def driver(monkeypatch):
    """A fake psycopg2 that records the connect() arguments."""
    state = types.SimpleNamespace(calls=[], conn=Connection())

    def connect(dsn, **kw):
        state.calls.append((dsn, kw))
        return state.conn
    monkeypatch.setitem(sys.modules, "psycopg2", types.SimpleNamespace(connect=connect))
    return state


# ---- DSN parsing -----------------------------------------------------------------------------------------
def test_dsn_parts_reads_key_value_and_uri_forms():
    assert cp.dsn_parts(REMOTE)["host"] == "db.computer-b.example"
    assert cp.dsn_parts("host='10.0.0.5' sslmode=require")["sslmode"] == "require"
    uri = cp.dsn_parts("postgresql://mfgai_reader:pw@10.0.0.5:6432/factory?sslmode=verify-full")
    assert (uri["host"], uri["port"], uri["dbname"], uri["sslmode"]) == ("10.0.0.5", "6432", "factory", "verify-full")


@pytest.mark.parametrize("host,expected", [(None, True), ("localhost", True), ("127.0.0.1", True), ("::1", True),
                                           ("/var/run/postgresql", True), ("10.0.0.5", False),
                                           ("127.0.0.1,10.0.0.5", False), ("computer-b", False)])
def test_loopback_detection(host, expected):
    assert cp.is_loopback(host) is expected


# ---- transport security ------------------------------------------------------------------------------------
def test_remote_host_without_tls_is_refused_before_connecting(driver):
    from factory_data.factory import _connector
    with pytest.raises(SourceInvalidConfiguration, match="MFGAI_FACTORY_SSLMODE=require") as exc:
        _connector({"MFGAI_FACTORY_DSN": REMOTE})
    assert driver.calls == []
    assert "computer-b" not in str(exc.value) and "not-a-real-secret" not in str(exc.value)


@pytest.mark.parametrize("env", [{"MFGAI_FACTORY_SSLMODE": "verify-full"},
                                 {"MFGAI_DB_ALLOW_UNENCRYPTED_REMOTE": "true"}])
def test_remote_host_with_tls_or_explicit_private_network_is_allowed(driver, env):
    from factory_data.factory import _connector
    _connector({"MFGAI_FACTORY_DSN": REMOTE, **env})()
    assert len(driver.calls) == 1


def test_sslmode_inside_the_dsn_is_honoured(driver):
    from factory_data.factory import _connector
    _connector({"MFGAI_FACTORY_DSN": REMOTE + " sslmode=require"})()
    assert len(driver.calls) == 1


def test_tls_and_timeout_settings_reach_the_driver(driver):
    from factory_data.factory import _connector
    _connector({"MFGAI_FACTORY_DSN": REMOTE, "MFGAI_FACTORY_SSLMODE": "verify-full",
                "MFGAI_FACTORY_SSLROOTCERT": "ca.pem", "MFGAI_FACTORY_CONNECT_TIMEOUT": "12"})()
    dsn, kw = driver.calls[0]
    assert dsn == REMOTE
    assert kw == {"connect_timeout": 12, "sslmode": "verify-full", "sslrootcert": "ca.pem"}


@pytest.mark.parametrize("name,value", [("MFGAI_FACTORY_SSLMODE", "on"), ("MFGAI_FACTORY_CONNECT_TIMEOUT", "0"),
                                        ("MFGAI_FACTORY_CONNECT_TIMEOUT", "five")])
def test_invalid_settings_fail_clearly_and_name_the_setting(driver, name, value):
    from factory_data.factory import _connector
    with pytest.raises(SourceInvalidConfiguration, match=name):
        _connector({"MFGAI_FACTORY_DSN": LOCAL, name: value})


def test_local_development_database_still_works_without_tls(driver):
    from factory_data.factory import _connector
    _connector({"MFGAI_FACTORY_DSN": LOCAL})()
    assert driver.calls[0][1] == {"connect_timeout": 5}


# ---- role policy ---------------------------------------------------------------------------------------------
def test_superuser_is_refused_for_a_remote_database(driver):
    from factory_data.factory import _connector
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        _connector({"MFGAI_FACTORY_DSN": REMOTE, "MFGAI_FACTORY_SSLMODE": "require",
                    "MFGAI_ENV": "development"})()
    assert driver.conn.closed


def test_superuser_is_refused_outside_development_even_locally(driver):
    from factory_data.factory import _connector
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        _connector({"MFGAI_FACTORY_DSN": LOCAL, "MFGAI_ENV": "production"})()


@pytest.fixture(autouse=True)
def _reset_superuser_warning():
    cp._superuser_warned.clear()
    yield
    cp._superuser_warned.clear()


def test_superuser_only_warns_for_local_development(driver, caplog):
    from factory_data.factory import _connector
    driver.conn = Connection(superuser=True)
    _connector({"MFGAI_FACTORY_DSN": LOCAL, "MFGAI_ENV": "development"})()
    assert not driver.conn.closed
    assert "superuser" in caplog.text


def test_development_superuser_warning_is_logged_once_per_process(driver, caplog):
    from factory_data.factory import _connector
    connect = _connector({"MFGAI_FACTORY_DSN": LOCAL, "MFGAI_ENV": "development"})
    for _ in range(3):
        driver.conn = Connection(superuser=True)
        connect()
        assert not driver.conn.closed
    assert caplog.text.count("uses a PostgreSQL superuser") == 1


# ---- the other two connection points use the same policy -----------------------------------------------------
def test_identity_connection_uses_the_configured_timeout_and_policy(driver, monkeypatch):
    from backend import database
    monkeypatch.setenv("MFGAI_FACTORY_DSN", REMOTE)
    monkeypatch.delenv("MFGAI_DB_ALLOW_UNENCRYPTED_REMOTE", raising=False)
    monkeypatch.delenv("MFGAI_FACTORY_SSLMODE", raising=False)
    with pytest.raises(SourceInvalidConfiguration):
        database.get_connection()
    monkeypatch.setenv("MFGAI_FACTORY_SSLMODE", "require")
    monkeypatch.setenv("MFGAI_FACTORY_CONNECT_TIMEOUT", "9")
    database.get_connection()
    assert driver.calls[-1][1] == {"connect_timeout": 9, "sslmode": "require"}


def test_identity_connection_refuses_a_superuser(driver, monkeypatch):
    from backend import database
    monkeypatch.setenv("MFGAI_FACTORY_DSN", LOCAL)
    monkeypatch.setenv("MFGAI_ENV", "test")
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        database.get_connection()
    assert driver.conn.closed


def _store_connect(env):
    from factory_data.aggregates import build_store_from_env
    store = build_store_from_env(env)
    return store._connect


def test_aggregate_store_requires_tls_for_a_remote_host(driver):
    with pytest.raises(SourceInvalidConfiguration, match="MFGAI_APP_SSLMODE"):
        _store_connect({"MFGAI_APP_DSN": REMOTE.replace("mfgai_reader", "mfgai_aggregator")})
    connect = _store_connect({"MFGAI_APP_DSN": REMOTE, "MFGAI_APP_SSLMODE": "verify-ca"})
    connect()
    assert driver.calls[-1][1]["sslmode"] == "verify-ca"


def test_aggregate_store_refuses_another_database_with_a_sanitised_error(driver):
    driver.conn = Connection(database_name="postgres")
    connect = _store_connect({"MFGAI_APP_DSN": LOCAL})
    with pytest.raises(FactoryDataSourceError) as exc:
        connect()
    assert driver.conn.closed
    assert "not-a-real-secret" not in str(exc.value) and "127.0.0.1" not in str(exc.value)


def test_aggregate_store_rejects_an_invalid_statement_timeout():
    from factory_data.aggregates import build_store_from_env
    with pytest.raises(SourceInvalidConfiguration, match="MFGAI_APP_STATEMENT_TIMEOUT_MS"):
        build_store_from_env({"MFGAI_APP_DSN": LOCAL, "MFGAI_APP_STATEMENT_TIMEOUT_MS": "abc"})


# ---- no hardcoded database location --------------------------------------------------------------------------
def test_connection_code_names_no_database_host_or_port():
    for rel in (("factory_data", "factory.py"), ("backend", "database.py"), ("factory_data", "aggregates.py")):
        code = open(os.path.join(ROOT, *rel), encoding="utf-8").read()
        code = re.sub(r'"""[\s\S]*?"""', "", code)                       # docstrings may show templates
        code = "\n".join(ln.split("#", 1)[0] for ln in code.splitlines())
        assert not re.search(r"localhost|127\.0\.0\.1|:5432|port\s*=\s*5432", code), rel


# ---- development-only superuser override on a private LAN ------------------------------------------------------
LAN = "host=10.0.0.50 port=5432 dbname=factory user=postgres password=not-a-real-secret"


@pytest.mark.parametrize("host,expected", [("10.0.0.50", True), ("10.0.0.5", True), ("172.16.4.2", True),
                                           ("92.168.1.66", False), ("8.8.8.8", False), ("127.0.0.1", False),
                                           ("computer-b", False), (None, False), ("10.0.0.50,8.8.8.8", False)])
def test_private_lan_detection(host, expected):
    assert cp.is_private_lan(host) is expected


def test_superuser_on_a_private_lan_is_allowed_only_with_development_and_the_explicit_flag(driver, caplog):
    from factory_data.factory import _connector
    base = {"MFGAI_FACTORY_DSN": LAN, "MFGAI_DB_ALLOW_UNENCRYPTED_REMOTE": "true"}
    driver.conn = Connection(superuser=True)
    _connector({**base, "MFGAI_ENV": "development", "MFGAI_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT": "true"})()
    assert not driver.conn.closed and "superuser" in caplog.text
    for env in ({**base, "MFGAI_ENV": "development"},                                           # flag missing
                {**base, "MFGAI_ENV": "production", "MFGAI_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT": "true"}):  # not dev
        driver.conn = Connection(superuser=True)
        with pytest.raises(SourceInvalidConfiguration, match="superuser"):
            _connector(env)()


def test_superuser_flag_never_applies_to_a_public_address(driver):
    from factory_data.factory import _connector
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        _connector({"MFGAI_FACTORY_DSN": LAN.replace("10.0.0.50", "92.168.1.66"), "MFGAI_DB_ALLOW_UNENCRYPTED_REMOTE": "true",
                    "MFGAI_ENV": "development", "MFGAI_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT": "true"})()
