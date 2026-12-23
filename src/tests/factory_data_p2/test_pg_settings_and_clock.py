"""U-14 snapshots/reload/audit and U-17/U-20 clock, against the local throw-away PostgreSQL fixture server
(synthetic data; NOT the FactoryDB server)."""
import threading
from datetime import datetime, timedelta

import pytest

psycopg2 = pytest.importorskip("psycopg2")
from factory_data import audit
from factory_data.errors import SourceInvalidConfiguration
from factory_data.factory import build_repository_from_env
from factory_data.service import ManufacturingService
from tests.factory_data_p2 import pg_fixture as fx

DSN = fx.DSN + " options='-c search_path=mfgai_it'"


@pytest.fixture(scope="module")
def admin():
    try:
        conn = fx.connect()
    except Exception as exc:
        pytest.skip(f"NOT RUN: local PostgreSQL fixture server unavailable ({type(exc).__name__})")
    fx.load(conn)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SET search_path TO mfgai_it")
    undo = fx.accept_test_database()
    yield cur
    undo()
    conn.close()


@pytest.fixture(autouse=True)
def _reset_settings(admin):
    admin.execute("UPDATE mqttserversettings SET frequencyinseconds = 5")
    admin.execute("UPDATE scriptsettings SET oeeperfcalc = 0, defaultmsginseconds = 60")
    sink = audit.MemoryAuditSink()
    original = audit.get_sinks()
    audit.set_sinks(sink)
    yield sink
    audit.set_sinks(*original)


def repo_(refresh="0", **extra):
    return build_repository_from_env({"MFGAI_FACTORY_DSN": DSN, "MFGAI_SETTINGS_REFRESH_SECONDS": refresh, **extra})


def test_a_changed_setting_applies_to_the_next_calculation_and_is_audited(admin, _reset_settings):
    repo = repo_()
    with repo.snapshot():
        assert repo.settings.oee_perf_calc == 0
    admin.execute("UPDATE scriptsettings SET oeeperfcalc = 1")
    with repo.snapshot():
        assert repo.settings.oee_perf_calc == 1
    ev = [e for e in _reset_settings.events if e.kind == "config_change" and e.outcome == "applied"]
    assert len(ev) == 1
    d = ev[0].details
    assert (d["setting"], d["previous_value"], d["new_value"]) == ("oee_perf_calc", 0, 1)
    assert ev[0].actor.startswith("factory-database") and ev[0].timestamp and ev[0].correlation_id


def test_one_calculation_uses_one_consistent_snapshot(admin):
    repo = repo_()
    with repo.snapshot():
        first = repo.settings.oee_perf_calc
        admin.execute("UPDATE scriptsettings SET oeeperfcalc = 1")      # changed while the calculation runs
        assert repo.settings.oee_perf_calc == first                      # still the same snapshot
        with repo.snapshot():                                            # nested block keeps the outer snapshot
            assert repo.settings.oee_perf_calc == first
    with repo.snapshot():
        assert repo.settings.oee_perf_calc == 1                          # applies to the NEXT calculation


def test_snapshots_are_per_thread(admin):
    repo = repo_()
    seen = {}
    with repo.snapshot():
        admin.execute("UPDATE scriptsettings SET oeeperfcalc = 1")

        def other():
            with repo.snapshot():
                seen["other"] = repo.settings.oee_perf_calc
        t = threading.Thread(target=other)
        t.start()
        t.join()
        assert repo.settings.oee_perf_calc == 0
    assert seen["other"] == 1


def test_invalid_new_values_are_rejected_audited_and_the_last_valid_snapshot_is_kept(admin, _reset_settings):
    repo = repo_()
    admin.execute("UPDATE mqttserversettings SET frequencyinseconds = 0")
    with repo.snapshot():
        assert repo.settings.frequency_seconds == 5                      # not 0
    assert repo.settings_error and "frequencyinseconds" in repo.settings_error
    rej = [e for e in _reset_settings.events if e.outcome == "rejected"]
    assert rej and rej[0].kind == "config_change" and rej[0].details["reason"] == "SOURCE_INVALID_CONFIGURATION"
    admin.execute("UPDATE mqttserversettings SET frequencyinseconds = 10")
    with repo.snapshot():
        assert repo.settings.frequency_seconds == 10
    assert repo.settings_error is None


def test_refresh_interval_limits_how_often_settings_are_re_read(admin):
    repo = repo_(refresh="30")
    now = [1000.0]
    repo._clock = lambda: now[0]
    repo._loaded_at = now[0]
    admin.execute("UPDATE scriptsettings SET oeeperfcalc = 1")
    with repo.snapshot():
        assert repo.settings.oee_perf_calc == 0                         # within the interval: no reload
    now[0] += 31
    with repo.snapshot():
        assert repo.settings.oee_perf_calc == 1


def test_start_up_fails_clearly_when_a_required_setting_is_missing(admin):
    admin.execute("UPDATE scriptsettings SET oeeperfcalc = NULL")
    with pytest.raises(SourceInvalidConfiguration, match="oeeperfcalc is not populated"):
        repo_()
    admin.execute("UPDATE scriptsettings SET oeeperfcalc = 0")


def test_service_runs_each_public_calculation_in_a_snapshot(admin):
    repo = repo_()
    svc = ManufacturingService(repo)
    seen = []
    original = repo.shift_rows
    repo.shift_rows = lambda: (seen.append(getattr(repo._tls, "snapshot", None) is not None), original())[1]
    svc.production_day(datetime(2026, 10, 1).date())
    assert seen == [True]


# ---- clock and plant timezone (U-17, U-20) -----------------------------------------------------------------
def test_server_now_comes_from_the_database_clock(admin):
    repo = repo_()
    db = admin.connection.cursor()
    db.execute("SELECT localtimestamp")
    expected = db.fetchone()[0]
    assert abs((repo.server_now() - expected).total_seconds()) < 5


def test_plant_timezone_defines_the_naive_reference_time():
    tokyo = repo_(MFGAI_PLANT_TIMEZONE="Asia/Tokyo").server_now()
    utc = repo_(MFGAI_PLANT_TIMEZONE="UTC").server_now()
    assert abs((tokyo - utc) - timedelta(hours=9)) < timedelta(minutes=2)
    assert tokyo.tzinfo is None                                         # naive plant-local timestamp, no UTC conversion


def test_an_unknown_timezone_is_rejected_and_never_guessed():
    with pytest.raises(SourceInvalidConfiguration, match="MFGAI_PLANT_TIMEZONE"):
        repo_(MFGAI_PLANT_TIMEZONE="Mars/Olympus")
    assert repo_().plant_timezone is None                               # unset stays unset


def test_invalid_refresh_setting_is_rejected():
    with pytest.raises(SourceInvalidConfiguration):
        repo_(refresh="-1")
    with pytest.raises(SourceInvalidConfiguration):
        repo_(refresh="soon")
