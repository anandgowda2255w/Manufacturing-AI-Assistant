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


STUCK_CHART = """
import subprocess, sys, time
helper = "import sys, time; time.sleep(4); open(sys.argv[1] + '.late', 'w').close()"
subprocess.Popen([sys.executable, "-c", helper, sys.argv[1]])
open(sys.argv[1] + ".started", "w").close()
time.sleep(60)
"""


@pytest.fixture
def chart(monkeypatch):
    import plotly.graph_objects as go
    from dashboard import reports
    figure = go.Figure(go.Bar(x=["M1", "M2"], y=[3, 4]))
    monkeypatch.setattr(reports, "get_chart_figure", lambda name, data: figure)
    return reports


def test_a_stuck_chart_ends_with_its_helpers_and_the_next_one_works(chart, monkeypatch, tmp_path):
    import time
    script = tmp_path / "stuck.py"
    script.write_text(STUCK_CHART, encoding="utf-8")
    real, limit = chart._CHART_WORKER, chart.CHART_TIMEOUT_SECONDS
    monkeypatch.setattr(chart, "_CHART_WORKER", script)
    monkeypatch.setattr(chart, "CHART_TIMEOUT_SECONDS", 2)
    paths = []
    make = chart.tempfile.NamedTemporaryFile

    def named(*args, **kwargs):
        file = make(*args, dir=tmp_path, **kwargs)
        paths.append(pathlib.Path(file.name))
        return file

    monkeypatch.setattr(chart.tempfile, "NamedTemporaryFile", named)
    started = time.monotonic()
    assert chart._export_chart_to_temp_png("x", {}) is None
    assert time.monotonic() - started < 15 and len(paths) == 1          # one try: nobody waits twice
    assert pathlib.Path(f"{paths[0]}.started").exists() and not paths[0].exists()
    time.sleep(4)
    assert not pathlib.Path(f"{paths[0]}.late").exists()                # the helper did not live on

    monkeypatch.setattr(chart, "_CHART_WORKER", real)
    monkeypatch.setattr(chart, "CHART_TIMEOUT_SECONDS", limit)
    image = chart._export_chart_to_temp_png("x", {})
    assert pathlib.Path(image).read_bytes().startswith(b"\x89PNG")


def test_a_failed_chart_says_why(chart, monkeypatch, tmp_path, caplog):
    script = tmp_path / "broken.py"
    script.write_text("raise SystemExit('no renderer here')", encoding="utf-8")
    monkeypatch.setattr(chart, "_CHART_WORKER", script)
    assert chart._export_chart_to_temp_png("x", {}) is None
    assert "no renderer here" in caplog.text


def test_reports_can_be_exported_side_by_side(chart):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(3) as pool:
        images = list(pool.map(lambda _: chart._export_chart_to_temp_png("x", {}), range(3)))
    for image in map(pathlib.Path, images):
        assert image.read_bytes().startswith(b"\x89PNG")
        image.unlink()


def test_the_default_repository_can_look_up_machines():
    """RequestBundledRepository is what a plain installation uses."""
    from factory_data.request_bundles import RequestBundledRepository
    from factory_data.window import TimeWindow
    from datetime import datetime

    class Inner:
        settings = None
        reads = 0

        def get_machine(self, machine_id):
            Inner.reads += 1
            return f"config of {machine_id}"

        def server_now(self):
            return datetime.now()

        def downtime_settings(self):
            return ["Setup"]

        def history_rows_exist(self, machine_id, w):
            return True

    repo = RequestBundledRepository(Inner())
    assert [repo.get_machine("M1"), repo.get_machine("M1")] == ["config of M1"] * 2 and Inner.reads == 1
    assert repo.downtime_settings() == ["Setup"] and repo.server_now()
    assert repo.history_rows_exist("M1", TimeWindow(datetime(2026, 1, 1), datetime(2026, 1, 2)))


class _NoDatabase:
    def __getattr__(self, name):
        raise AssertionError(f"an invalid request reached the data source: {name}")


@pytest.mark.parametrize("path, target", [
    ("/v1/factory/production-orders", {"machine_id": "M1"}),
    ("/v1/factory/production-output", {"machine_ids": ["M1"]})])
@pytest.mark.parametrize("start, end, limit, accepted", [
    ("2025-01-01", "2026-01-01", None, True), ("2025-01-01", "2026-01-02", None, False),
    ("2024-01-01", "2024-12-31", None, True), ("2024-02-29", "2025-02-28", None, True),
    ("2026-02-01", "2026-01-01", None, False), ("2026-01-01", "2026-01-31", "30", False),
    ("2026-01-01", "2026-01-30", "30", True), (None, None, None, True)])
def test_order_routes_share_the_date_limits(monkeypatch, path, target, start, end, limit, accepted):
    from fastapi.testclient import TestClient
    import main
    from backend import p2_routes
    from backend.rest_auth import require_principal
    if limit:
        monkeypatch.setenv("MFGAI_MAX_REST_RANGE_DAYS", limit)
    monkeypatch.setattr(p2_routes, "authorize_machine", lambda principal, machine: machine)
    reached = []
    monkeypatch.setattr(p2_routes, "_safe_call", lambda call: reached.append(call) or {"status": "SUCCESS"})
    monkeypatch.setattr(p2_routes, "get_service", _NoDatabase)
    monkeypatch.setitem(main.app.dependency_overrides, require_principal,
                        lambda: security.Principal("user", "u", "u", "admin"))
    dates = {"start_date": start, "end_date": end, "date_basis": "execution_start"} if start else {}
    reply = TestClient(main.app, raise_server_exceptions=False).post(path, json={**target, **dates})
    assert bool(reached) is accepted
    if not accepted:
        assert reply.status_code == 422
