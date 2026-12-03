"""Remote-database connection policy (the app server -> the database server); no PostgreSQL server is contacted.

Covers digifac/connection_policy.py as used by all three connection points: the manufacturing reader
(digifac.factory), the identity/authorization connection (backend.database) and the COSMOS aggregate store
(digifac.aggregates).
"""
import os
import re
import sys
import types

import pytest

from digifac import connection_policy as cp
from digifac.errors import DigiFacDataSourceError, SourceInvalidConfiguration

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REMOTE = "host=db.computer-b.example port=5432 dbname=DigiFac user=cosmos_reader password=not-a-real-secret"
LOCAL = "host=127.0.0.1 port=5432 dbname=DigiFac user=cosmos_reader password=not-a-real-secret"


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
    def __init__(self, database_name="DigiFac", superuser=False):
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
    uri = cp.dsn_parts("postgresql://cosmos_reader:pw@10.0.0.5:6432/DigiFac?sslmode=verify-full")
    assert (uri["host"], uri["port"], uri["dbname"], uri["sslmode"]) == ("10.0.0.5", "6432", "DigiFac", "verify-full")


@pytest.mark.parametrize("host,expected", [(None, True), ("localhost", True), ("127.0.0.1", True), ("::1", True),
                                           ("/var/run/postgresql", True), ("10.0.0.5", False),
                                           ("127.0.0.1,10.0.0.5", False), ("computer-b", False)])
def test_loopback_detection(host, expected):
    assert cp.is_loopback(host) is expected


# ---- transport security ------------------------------------------------------------------------------------
def test_remote_host_without_tls_is_refused_before_connecting(driver):
    from digifac.factory import _connector
    with pytest.raises(SourceInvalidConfiguration, match="COSMOS_DIGIFAC_SSLMODE=require") as exc:
        _connector({"COSMOS_DIGIFAC_DSN": REMOTE})
    assert driver.calls == []
    assert "computer-b" not in str(exc.value) and "not-a-real-secret" not in str(exc.value)


@pytest.mark.parametrize("env", [{"COSMOS_DIGIFAC_SSLMODE": "verify-full"},
                                 {"COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE": "true"}])
def test_remote_host_with_tls_or_explicit_private_network_is_allowed(driver, env):
    from digifac.factory import _connector
    _connector({"COSMOS_DIGIFAC_DSN": REMOTE, **env})()
    assert len(driver.calls) == 1


def test_sslmode_inside_the_dsn_is_honoured(driver):
    from digifac.factory import _connector
    _connector({"COSMOS_DIGIFAC_DSN": REMOTE + " sslmode=require"})()
    assert len(driver.calls) == 1


def test_tls_and_timeout_settings_reach_the_driver(driver):
    from digifac.factory import _connector
    _connector({"COSMOS_DIGIFAC_DSN": REMOTE, "COSMOS_DIGIFAC_SSLMODE": "verify-full",
                "COSMOS_DIGIFAC_SSLROOTCERT": "ca.pem", "COSMOS_DIGIFAC_CONNECT_TIMEOUT": "12"})()
    dsn, kw = driver.calls[0]
    assert dsn == REMOTE
    assert kw == {"connect_timeout": 12, "sslmode": "verify-full", "sslrootcert": "ca.pem"}


@pytest.mark.parametrize("name,value", [("COSMOS_DIGIFAC_SSLMODE", "on"), ("COSMOS_DIGIFAC_CONNECT_TIMEOUT", "0"),
                                        ("COSMOS_DIGIFAC_CONNECT_TIMEOUT", "five")])
def test_invalid_settings_fail_clearly_and_name_the_setting(driver, name, value):
    from digifac.factory import _connector
    with pytest.raises(SourceInvalidConfiguration, match=name):
        _connector({"COSMOS_DIGIFAC_DSN": LOCAL, name: value})


def test_local_development_database_still_works_without_tls(driver):
    from digifac.factory import _connector
    _connector({"COSMOS_DIGIFAC_DSN": LOCAL})()
    assert driver.calls[0][1] == {"connect_timeout": 5}


# ---- role policy ---------------------------------------------------------------------------------------------
def test_superuser_is_refused_for_a_remote_database(driver):
    from digifac.factory import _connector
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        _connector({"COSMOS_DIGIFAC_DSN": REMOTE, "COSMOS_DIGIFAC_SSLMODE": "require",
                    "COSMOS_ENV": "development"})()
    assert driver.conn.closed


def test_superuser_is_refused_outside_development_even_locally(driver):
    from digifac.factory import _connector
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        _connector({"COSMOS_DIGIFAC_DSN": LOCAL, "COSMOS_ENV": "production"})()


@pytest.fixture(autouse=True)
def _reset_superuser_warning():
    cp._superuser_warned.clear()
    yield
    cp._superuser_warned.clear()


def test_superuser_only_warns_for_local_development(driver, caplog):
    from digifac.factory import _connector
    driver.conn = Connection(superuser=True)
    _connector({"COSMOS_DIGIFAC_DSN": LOCAL, "COSMOS_ENV": "development"})()
    assert not driver.conn.closed
    assert "superuser" in caplog.text


def test_development_superuser_warning_is_logged_once_per_process(driver, caplog):
    from digifac.factory import _connector
    connect = _connector({"COSMOS_DIGIFAC_DSN": LOCAL, "COSMOS_ENV": "development"})
    for _ in range(3):
        driver.conn = Connection(superuser=True)
        connect()
        assert not driver.conn.closed
    assert caplog.text.count("uses a PostgreSQL superuser") == 1


# ---- the other two connection points use the same policy -----------------------------------------------------
def test_identity_connection_uses_the_configured_timeout_and_policy(driver, monkeypatch):
    from backend import database
    monkeypatch.setenv("COSMOS_DIGIFAC_DSN", REMOTE)
    monkeypatch.delenv("COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE", raising=False)
    monkeypatch.delenv("COSMOS_DIGIFAC_SSLMODE", raising=False)
    with pytest.raises(SourceInvalidConfiguration):
        database.get_connection()
    monkeypatch.setenv("COSMOS_DIGIFAC_SSLMODE", "require")
    monkeypatch.setenv("COSMOS_DIGIFAC_CONNECT_TIMEOUT", "9")
    database.get_connection()
    assert driver.calls[-1][1] == {"connect_timeout": 9, "sslmode": "require"}


def test_identity_connection_refuses_a_superuser(driver, monkeypatch):
    from backend import database
    monkeypatch.setenv("COSMOS_DIGIFAC_DSN", LOCAL)
    monkeypatch.setenv("COSMOS_ENV", "test")
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        database.get_connection()
    assert driver.conn.closed


def _store_connect(env):
    from digifac.aggregates import build_store_from_env
    store = build_store_from_env(env)
    return store._connect


def test_aggregate_store_requires_tls_for_a_remote_host(driver):
    with pytest.raises(SourceInvalidConfiguration, match="COSMOS_APP_SSLMODE"):
        _store_connect({"COSMOS_APP_DSN": REMOTE.replace("cosmos_reader", "cosmos_aggregator")})
    connect = _store_connect({"COSMOS_APP_DSN": REMOTE, "COSMOS_APP_SSLMODE": "verify-ca"})
    connect()
    assert driver.calls[-1][1]["sslmode"] == "verify-ca"


def test_aggregate_store_refuses_another_database_with_a_sanitised_error(driver):
    driver.conn = Connection(database_name="postgres")
    connect = _store_connect({"COSMOS_APP_DSN": LOCAL})
    with pytest.raises(DigiFacDataSourceError) as exc:
        connect()
    assert driver.conn.closed
    assert "not-a-real-secret" not in str(exc.value) and "127.0.0.1" not in str(exc.value)


def test_aggregate_store_rejects_an_invalid_statement_timeout():
    from digifac.aggregates import build_store_from_env
    with pytest.raises(SourceInvalidConfiguration, match="COSMOS_APP_STATEMENT_TIMEOUT_MS"):
        build_store_from_env({"COSMOS_APP_DSN": LOCAL, "COSMOS_APP_STATEMENT_TIMEOUT_MS": "abc"})


# ---- no hardcoded database location --------------------------------------------------------------------------
def test_connection_code_names_no_database_host_or_port():
    for rel in (("digifac", "factory.py"), ("backend", "database.py"), ("digifac", "aggregates.py")):
        code = open(os.path.join(ROOT, *rel), encoding="utf-8").read()
        code = re.sub(r'"""[\s\S]*?"""', "", code)                       # docstrings may show templates
        code = "\n".join(ln.split("#", 1)[0] for ln in code.splitlines())
        assert not re.search(r"localhost|127\.0\.0\.1|:5432|port\s*=\s*5432", code), rel


# ---- development-only superuser override on a private LAN ------------------------------------------------------
LAN = "host=192.168.1.50 port=5432 dbname=DigiFac user=postgres password=not-a-real-secret"


@pytest.mark.parametrize("host,expected", [("192.168.1.50", True), ("10.0.0.5", True), ("172.16.4.2", True),
                                           ("92.168.1.66", False), ("8.8.8.8", False), ("127.0.0.1", False),
                                           ("computer-b", False), (None, False), ("192.168.1.50,8.8.8.8", False)])
def test_private_lan_detection(host, expected):
    assert cp.is_private_lan(host) is expected


def test_superuser_on_a_private_lan_is_allowed_only_with_development_and_the_explicit_flag(driver, caplog):
    from digifac.factory import _connector
    base = {"COSMOS_DIGIFAC_DSN": LAN, "COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE": "true"}
    driver.conn = Connection(superuser=True)
    _connector({**base, "COSMOS_ENV": "development", "COSMOS_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT": "true"})()
    assert not driver.conn.closed and "superuser" in caplog.text
    for env in ({**base, "COSMOS_ENV": "development"},                                           # flag missing
                {**base, "COSMOS_ENV": "production", "COSMOS_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT": "true"}):  # not dev
        driver.conn = Connection(superuser=True)
        with pytest.raises(SourceInvalidConfiguration, match="superuser"):
            _connector(env)()


def test_superuser_flag_never_applies_to_a_public_address(driver):
    from digifac.factory import _connector
    driver.conn = Connection(superuser=True)
    with pytest.raises(SourceInvalidConfiguration, match="superuser"):
        _connector({"COSMOS_DIGIFAC_DSN": LAN.replace("192.168.1.50", "92.168.1.66"), "COSMOS_DB_ALLOW_UNENCRYPTED_REMOTE": "true",
                    "COSMOS_ENV": "development", "COSMOS_DB_ALLOW_SUPERUSER_IN_DEVELOPMENT": "true"})()
