"""Connection configuration and failure modes, against a LOCAL throw-away PostgreSQL server (the fixture server).

IMPORTANT: this is NOT the remote FactoryDB database. It proves the connection code, the error handling and the
read-only behaviour. Connecting to the real remote server has not been tested (it was unreachable/unavailable).
"""
import time
import traceback
import os
import secrets

import pytest

psycopg2 = pytest.importorskip("psycopg2")
from factory_data import diagnose
from factory_data.errors import (FactoryConfigurationError, SourceAuthenticationFailed, SourceDatabaseNotFound,
                            SourceInvalidConfiguration, SourceNotConfigured, SourcePermissionDenied,
                            SourceQueryFailed, SourceSchemaMismatch, SourceTimeout, SourceUnreachable, classify)
from factory_data.factory import build_repository_from_env, build_service_from_env
from factory_data.results import Status
from tests.factory_data_p2 import pg_fixture as fx

SECRETS = ("wrong_pw_123",)
OPTS = "options='-c search_path=mfgai_it,public'"
_suffix = secrets.token_hex(5)
_ro_user = f"mfgai_ro_{_suffix}"
_ro_password = secrets.token_urlsafe(16)
_no_priv_user = f"mfgai_np_{_suffix}"
_no_priv_password = secrets.token_urlsafe(16)


def dsn(user=None, pw=None, host=None, port=None, db=None, opts=OPTS):
    """Derive connection variants from the caller's verified test target."""
    if not fx.DSN or not fx.EXPECTED_DATABASE:
        pytest.skip("An explicitly named isolated PostgreSQL test target is required.")
    from psycopg2.extensions import make_dsn, parse_dsn
    values = parse_dsn(fx.DSN)
    values["dbname"] = fx.EXPECTED_DATABASE
    if user is not None:
        values["user"] = user
    if pw is not None:
        values["password"] = pw
    if host is not None:
        values["host"] = host
    if port is not None:
        values["port"] = port
    if db is not None:
        values["dbname"] = db
    values["options"] = "-c search_path=mfgai_it,public"
    return make_dsn(**values)


@pytest.fixture(scope="module", autouse=True)
def server():
    if os.environ.get("MFGAI_TEST_PG_ALLOW_ROLE_DDL") != "1":
        pytest.skip("Role-changing connectivity checks need explicit opt-in and an isolated test target.")
    try:
        conn = fx.connect()
    except Exception as exc:
        pytest.skip(f"NOT RUN: local PostgreSQL fixture server unavailable ({type(exc).__name__})")
    fx.load(conn)
    conn.autocommit = True
    cur = conn.cursor()
    for role, pw in ((_ro_user, _ro_password), (_no_priv_user, _no_priv_password)):
        from psycopg2 import sql as psql
        cur.execute(psql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(psql.Identifier(role), psql.Literal(pw)))
        cur.execute(psql.SQL("GRANT {} TO CURRENT_USER").format(psql.Identifier(role)))      # to clean up as a non-superuser
        cur.execute(f'GRANT CONNECT ON DATABASE "{fx.EXPECTED_DATABASE}" TO "{role}"')
    cur.execute(f'GRANT USAGE ON SCHEMA mfgai_it TO "{_ro_user}"')
    cur.execute(f'GRANT USAGE ON SCHEMA mfgai_it TO "{_no_priv_user}"')
    cur.execute(f'GRANT SELECT ON ALL TABLES IN SCHEMA mfgai_it, public TO "{_ro_user}"')
    undo = fx.accept_test_database()
    yield conn
    undo()
    cur.execute(f'DROP OWNED BY "{_ro_user}"')
    cur.execute(f'DROP OWNED BY "{_no_priv_user}"')
    cur.execute(f'DROP ROLE "{_ro_user}"')
    cur.execute(f'DROP ROLE "{_no_priv_user}"')
    conn.close()


def _assert_sanitised(exc):
    """The error text must not contain host, user, password or database name, and the original driver
    exception must be neither chained (__cause__) nor displayed (__suppress_context__)."""
    text = " ".join([str(exc), repr(exc), "".join(traceback.format_exception_only(type(exc), exc))])
    for s in SECRETS + (_ro_user, _ro_password, _no_priv_user, _no_priv_password):
        assert s not in text, f"{s!r} leaked in an error"
    assert exc.__cause__ is None
    assert exc.__context__ is None or exc.__suppress_context__ is True


def test_valid_configuration_connects_with_a_read_only_account():
    repo = build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(user=_ro_user, pw=_ro_password)})
    assert len(repo.list_machines()) == 3 and repo.settings.frequency_seconds == 5


def test_service_runs_end_to_end_over_the_configured_connection():
    svc = build_service_from_env({"MFGAI_FACTORY_DSN": dsn(), "MFGAI_LIVE_STATUS": "disabled"})
    assert len(svc.repo.list_machines()) == 3
    assert svc.machine_status("M-001").reason_code == "LIVE_SOURCE_NOT_CONNECTED"


@pytest.mark.parametrize("env", [{}, {"MFGAI_FACTORY_DSN": ""}, {"MFGAI_FACTORY_DSN": "   "}])
def test_missing_configuration(env):
    with pytest.raises(SourceNotConfigured) as e:
        build_repository_from_env(env)
    assert isinstance(e.value, FactoryConfigurationError)


@pytest.mark.parametrize("bad", [("MFGAI_FACTORY_CONNECT_TIMEOUT", "abc"), ("MFGAI_FACTORY_CONNECT_TIMEOUT", "0"),
                                 ("MFGAI_FACTORY_CONNECT_TIMEOUT", "999"), ("MFGAI_FACTORY_STATEMENT_TIMEOUT_MS", "5")])
def test_invalid_timeouts_are_rejected_before_connecting(bad):
    with pytest.raises(SourceInvalidConfiguration):
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(), bad[0]: bad[1]})


def test_unreachable_server_is_a_sanitised_unreachable_error():
    with pytest.raises(SourceUnreachable) as e:
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(port="1"), "MFGAI_FACTORY_CONNECT_TIMEOUT": "8"})
    _assert_sanitised(e.value)
    assert "network" in e.value.public_message


def test_connect_timeout_is_bounded():
    t = time.monotonic()
    with pytest.raises((SourceTimeout, SourceUnreachable)) as e:
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(host="10.255.255.1"),
                                   "MFGAI_DB_ALLOW_UNENCRYPTED_REMOTE": "true",      # only the time limit is tested
                                   "MFGAI_FACTORY_CONNECT_TIMEOUT": "1"})
    assert time.monotonic() - t < 6
    _assert_sanitised(e.value)


@pytest.mark.parametrize("user,pw", [(_ro_user, "wrong_pw_123"), ("mfgai_missing_" + _suffix, "wrong_pw_123")],
                         ids=["wrong-password", "missing-user"])     # stable names, so the suite can run in parallel
def test_authentication_failure(user, pw):
    with pytest.raises(SourceAuthenticationFailed) as e:
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(user=user, pw=pw)})
    _assert_sanitised(e.value)


def test_database_not_found():
    with pytest.raises((SourceDatabaseNotFound, SourceAuthenticationFailed)) as e:
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(db="no_such_database")})
    _assert_sanitised(e.value)


def test_any_other_database_is_refused():
    with pytest.raises(SourceInvalidConfiguration, match="existing factory database") as e:
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(db="postgres", opts="")})
    _assert_sanitised(e.value)


def test_the_test_database_is_refused_without_the_test_override(monkeypatch):
    from factory_data import factory
    monkeypatch.setattr(factory, "FACTORY_DATABASE", "factory")
    monkeypatch.setenv("FACTORY_DATABASE", fx.EXPECTED_DATABASE)            # the environment cannot change the name
    with pytest.raises(SourceInvalidConfiguration, match="existing factory database"):
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(), "FACTORY_DATABASE": fx.EXPECTED_DATABASE})


def test_account_without_privileges_gets_permission_denied():
    with pytest.raises(SourcePermissionDenied) as e:
        build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(user=_no_priv_user, pw=_no_priv_password)})
    _assert_sanitised(e.value)


def test_query_failure_is_sanitised_and_classified():
    repo = build_repository_from_env({"MFGAI_FACTORY_DSN": dsn()})
    with pytest.raises(SourceSchemaMismatch) as e:
        repo._q("SELECT * FROM table_that_does_not_exist")
    # What users see names no object. The driver error stays chained on purpose, for the protected server log.
    assert "table_that_does_not_exist" not in str(e.value) + repr(e.value)
    with pytest.raises(SourceQueryFailed):
        repo._q("SELECT 1/0")
    assert repo.list_machines()                                  # the connection is still usable afterwards


def test_statement_timeout_applies():
    repo = build_repository_from_env({"MFGAI_FACTORY_DSN": dsn(), "MFGAI_FACTORY_STATEMENT_TIMEOUT_MS": "200"})
    t = time.monotonic()
    with pytest.raises(SourceTimeout):
        repo._q("SELECT pg_sleep(3)")
    assert time.monotonic() - t < 2.5


def test_the_connection_is_read_only():
    repo = build_repository_from_env({"MFGAI_FACTORY_DSN": dsn()})
    with pytest.raises(SourceQueryFailed):
        repo._q("DELETE FROM devicesettings")
    with pytest.raises(SourceQueryFailed):
        repo._q("CREATE TABLE should_not_exist(x int)")
    assert len(repo.list_machines(include_disabled=True)) == 5   # nothing was deleted


def test_a_dropped_connection_is_re_established_once(server):
    repo = build_repository_from_env({"MFGAI_FACTORY_DSN": dsn()})
    pid = repo._conn.get_backend_pid()
    server.cursor().execute("SELECT pg_terminate_backend(%s)", (pid,))
    assert len(repo.list_machines()) == 3                        # transparent reconnect


def test_provider_and_analytics_report_a_dropped_server_as_a_controlled_error():
    repo = build_repository_from_env({"MFGAI_FACTORY_DSN": dsn()})
    repo._connect = None                                          # no reconnect available
    repo._conn.close()
    from factory_data.service import ManufacturingService
    from datetime import datetime
    from factory_data.window import TimeWindow
    r = ManufacturingService(repo).production(["M-001"], TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14)))
    assert r.status == Status.ERROR and r.reason_code == "SERVER_UNREACHABLE"
    assert "127.0.0.1" not in r.message and "password" not in r.message.lower()


# ---- diagnostics ---------------------------------------------------------------------------------------
def _render(rows):
    return "\n".join(f"{r['check']} {r['status']} {r['detail']} {r['hint']}" for r in rows)


def test_diagnostics_for_a_working_read_only_account():
    rows = diagnose.diagnose({"MFGAI_FACTORY_DSN": dsn(user=_ro_user, pw=_ro_password)})
    by = {r["check"]: r for r in rows}
    assert by["connection"]["status"] == "OK" and by["required tables"]["status"] == "OK"
    assert by["select privilege"]["status"] == "OK" and by["account is read-only"]["status"] == "OK"
    assert by["configuration"]["status"] == "WARN"               # loopback host is flagged
    assert by["calculation settings"]["status"] == "OK" and by["daily report views"]["status"] == "WARN"
    for s in SECRETS + (_ro_user, _ro_password, _no_priv_user, _no_priv_password):
        assert s not in _render(rows)


def test_diagnostics_flag_a_writable_account():
    rows = diagnose.diagnose({"MFGAI_FACTORY_DSN": fx.DSN + " " + OPTS})
    assert {r["check"]: r["status"] for r in rows}["account is read-only"] == "WARN"


@pytest.mark.parametrize("variant,category", [("unreachable", "SERVER_UNREACHABLE"),
                                              ("bad_password", "AUTHENTICATION_FAILED")])
def test_diagnostics_report_failures_with_hints_and_no_secrets(variant, category):
    # Build DSNs at test time: dsn() intentionally skips when no isolated PG
    # target is configured, and pytest cannot skip while collecting parameters.
    d = dsn(port="1") if variant == "unreachable" else dsn(pw="wrong_pw_123")
    rows = diagnose.diagnose({"MFGAI_FACTORY_DSN": d, "MFGAI_FACTORY_CONNECT_TIMEOUT": "8"})
    conn = next(r for r in rows if r["check"] == "connection")
    assert conn["status"] == "FAIL" and category in conn["detail"] and conn["hint"]
    for s in SECRETS:
        assert s not in _render(rows)


def test_diagnostics_without_configuration_or_with_an_invalid_dsn():
    assert diagnose.diagnose({})[0]["status"] == "FAIL"
    assert diagnose.diagnose({"MFGAI_FACTORY_DSN": "not a dsn ==="})[0]["status"] == "FAIL"


def test_classifier_covers_the_known_error_shapes():
    assert isinstance(classify(psycopg2.OperationalError("connection refused")), SourceUnreachable)
    assert isinstance(classify(psycopg2.OperationalError('FATAL: password authentication failed for user "x"')),
                      SourceAuthenticationFailed)
    assert isinstance(classify(psycopg2.OperationalError("timeout expired")), SourceTimeout)
    assert isinstance(classify(psycopg2.OperationalError('no pg_hba.conf entry for host "1.2.3.4"')),
                      __import__("factory_data.errors", fromlist=["x"]).SourceHostNotAllowed)
