"""Audit file, per-client sign-in limit, session binding, request size and MCP exposure."""
import json
import pathlib
import subprocess
import sys

import pytest
from fastapi import HTTPException

from backend import security
from backend.login_guard import LoginLocked, LoginThrottle
from backend.validators import validate_date_range
from factory_data import audit


@pytest.fixture
def restore_sinks():
    original = audit.get_sinks()
    yield
    audit.set_sinks(*original)


def test_access_is_saved_to_a_file_without_secrets(tmp_path, monkeypatch, restore_sinks):
    monkeypatch.setenv("MFGAI_AUDIT_DIR", str(tmp_path / "trail"))
    security.install_audit_sinks()
    security.audit_access("user:op1 (op1)", "M1", "allowed", "rest", password="hunter2")
    security.audit_access("user:op1 (op1)", "M2", "denied", "rest", reason="line\nbreak")
    (path,) = (tmp_path / "trail").glob("audit-*.jsonl")
    text = path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert [(e["actor"], e["details"]["machine_id"], e["outcome"]) for e in events] == [
        ("user:op1 (op1)", "M1", "allowed"), ("user:op1 (op1)", "M2", "denied")]
    assert "hunter2" not in text


def test_audit_can_only_be_switched_off_explicitly(monkeypatch, restore_sinks, caplog, tmp_path):
    monkeypatch.setattr(security, "DEFAULT_AUDIT_DIR", tmp_path / "default")
    monkeypatch.setenv("MFGAI_AUDIT_DIR", "")
    security.install_audit_sinks()
    assert isinstance(audit.get_sinks()[0], audit.FileAuditSink)
    monkeypatch.setenv("MFGAI_AUDIT_DIR", "off")
    security.install_audit_sinks()
    assert audit.get_sinks() == [] and "switched off" in caplog.text


def test_people_behind_one_address_do_not_lock_each_other_out():
    guard = LoginThrottle(3, 900, 600, max_client_failures=10)
    for _ in range(3):
        guard.record_failure("user:a", "client:office")
    guard.check("user:b", "client:office")
    with pytest.raises(LoginLocked):
        guard.check("user:a", "client:office")
    for n in range(7):
        guard.record_failure(f"user:x{n}", "client:office")
    with pytest.raises(LoginLocked):
        guard.check("user:b", "client:office")


def test_invented_user_ids_do_not_fill_memory(monkeypatch):
    monkeypatch.setattr(LoginThrottle, "MAX_TRACKED", 100)
    guard = LoginThrottle(3, 900, 600)
    for _ in range(3):
        guard.record_failure("user:real")
    for n in range(1000):
        guard.record_failure(f"user:{n}")
    assert len(guard._failures) <= 101
    with pytest.raises(LoginLocked):
        guard.check("user:real")


def _copied_link():
    import streamlit as st
    from dashboard import auth_ui
    auth_ui._browser = lambda: st.session_state["browser"]
    if st.session_state.get("sign_in"):
        auth_ui._login_user({"user_id": "u1", "username": "demo", "role": "admin", "active": True})
    else:
        st.write("restored", auth_ui._restore_session())


def test_a_copied_page_address_does_not_open_the_session_elsewhere():
    from streamlit.testing.v1 import AppTest
    from dashboard import auth_ui
    original = auth_ui._browser
    try:
        first = AppTest.from_function(_copied_link)
        first.session_state["sign_in"], first.session_state["browser"] = True, "browser-a"
        first.run()
        for browser, expected in (("browser-b", "False"), ("browser-a", "True")):
            tab = AppTest.from_function(_copied_link)
            tab.query_params["s"] = first.session_state["_session_key"]
            tab.session_state["browser"] = browser
            tab.run()
            assert not tab.exception and expected in tab.markdown[0].value
    finally:
        auth_ui._browser = original


def test_expired_sign_ins_are_forgotten():
    from datetime import datetime, timezone
    from dashboard import auth_ui
    now = datetime.now(timezone.utc).timestamp()
    store = {"old": {"last_activity": now - auth_ui.SESSION_IDLE_SECONDS - 1, "login_at": now},
             "live": {"last_activity": now, "login_at": now}}
    auth_ui._purge_sessions(store)
    assert list(store) == ["live"]


def test_a_request_cannot_ask_for_decades():
    from datetime import date
    validate_date_range(date(2025, 1, 1), date(2025, 12, 31))
    with pytest.raises(HTTPException) as exc:
        validate_date_range(date(1990, 1, 1), date(2025, 12, 31))
    assert exc.value.status_code == 400


def test_mcp_server_without_login_stays_on_this_computer():
    pytest.importorskip("mcp")
    script = pathlib.Path(__file__).resolve().parents[2] / "mcp_server" / "factory_data_mcp.py"
    done = subprocess.run([sys.executable, str(script), "--http", "--host", "0.0.0.0", "--port", "0"],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode != 0 and "only listens on this computer" in done.stderr


def test_a_stuck_chart_does_not_freeze_the_report(monkeypatch):
    import threading
    import time
    from dashboard import reports

    release = threading.Event()

    class Stuck:
        calls = 0

        def write_image(self, *args, **kwargs):
            Stuck.calls += 1
            release.wait(20)

    monkeypatch.setattr(reports, "CHART_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(reports, "get_chart_figure", lambda name, data: Stuck())
    monkeypatch.setattr(reports, "_stop_chart_helper", release.set)
    started = time.monotonic()
    assert reports._export_chart_to_temp_png("x", {}) is None
    assert time.monotonic() - started < 10 and Stuck.calls == 1
