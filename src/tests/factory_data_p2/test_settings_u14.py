"""U-14 configuration handling: validation, no guessing, one snapshot per calculation, dynamic reload, audit."""
import threading
from datetime import datetime

import pytest

from factory_data import alarms, audit, oee
from factory_data.errors import SourceInvalidConfiguration
from factory_data.repository import TimePartCount
from factory_data.results import Status
from factory_data.settings import FactorySettings, parse_settings, read_settings
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
AFTER = lambda: datetime(2026, 10, 2, 9)


def good(**kw):
    base = dict(freq=5, freq_raw=1, max_diff=1000, perf=0, default_msg=60)
    base.update(kw)
    return parse_settings(base["freq"], base["freq_raw"], base["max_diff"], base["perf"], base["default_msg"])


def test_valid_settings_parse_with_their_documented_types():
    s = good()
    assert (s.frequency_seconds, s.max_diff_part_count, s.oee_perf_calc, s.frequency_seconds_raw, s.default_msg_seconds) == (5, 1000, 0, 1, 60)
    assert good(perf=1).oee_perf_calc == 1 and good(freq="5").frequency_seconds == 5


@pytest.mark.parametrize("kw,fragment", [
    (dict(freq=None), "mqttserversettings.frequencyinseconds is not populated"),
    (dict(max_diff=None), "othersettings.maxdiffpartcount is not populated"),
    (dict(perf=None), "scriptsettings.oeeperfcalc is not populated"),
    (dict(freq=0), "must be at least 1"), (dict(freq=-5), "must be at least 1"),
    (dict(max_diff=0), "must be at least 1"), (dict(perf=-1), "must be at least 0"),
    (dict(freq=2.5), "not a whole number"), (dict(max_diff="abc"), "not a whole number"),
    (dict(freq_raw=0), "must be at least 1"), (dict(default_msg=0), "must be at least 1")])
def test_missing_or_invalid_required_settings_fail_clearly_and_name_the_setting(kw, fragment):
    with pytest.raises(SourceInvalidConfiguration) as e:
        good(**kw)
    assert fragment in str(e.value)


def test_optional_settings_may_be_absent_without_a_guessed_value():
    s = good(freq_raw=None, default_msg=None)
    assert s.frequency_seconds_raw is None and s.default_msg_seconds is None and s.effective_stale_after_seconds() is None
    with pytest.raises(SourceInvalidConfiguration, match="devicerawdatasettings.frequencyinseconds is not populated"):
        s.require_raw_frequency()


def test_a_raw_data_machine_without_a_raw_frequency_is_a_clear_error_not_the_history_frequency():
    repo = FakeRepo(FactorySettings(frequency_seconds=5, max_diff_part_count=1000, oee_perf_calc=0))
    repo.machines["M1"] = machine("M1", history_type=2)
    r = alarms.get_alarm_history(repo, "M1", W)
    assert r.status == Status.ERROR and r.reason_code == "SOURCE_INVALID_CONFIGURATION"
    assert "devicerawdatasettings.frequencyinseconds" in r.message


def test_missing_oeeperfcalc_stops_oee_instead_of_defaulting_to_zero():
    repo = FakeRepo(FactorySettings(frequency_seconds=5, max_diff_part_count=1000, oee_perf_calc=None))
    repo.tpc = TimePartCount("M1", 100, 50, 60, 5)
    r = oee.get_oee(repo, "M1", W, now=AFTER)
    assert r.status == Status.ERROR and "oeeperfcalc is not populated" in r.message


def test_read_settings_works_from_any_query_function():
    rows = {"mqttserversettings": [(5,)], "devicerawdatasettings": [(1,)], "othersettings": [(1000,)],
            "scriptsettings": [(1, 60)]}
    q = lambda sql: next(v for k, v in rows.items() if k in sql)
    s = read_settings(q)
    assert s.oee_perf_calc == 1 and s.default_msg_seconds == 60
    rows["scriptsettings"] = []
    with pytest.raises(SourceInvalidConfiguration):
        read_settings(q)                                   # no scriptsettings row -> oeeperfcalc missing


# ---- audit module ------------------------------------------------------------------------------------------
def test_audit_events_carry_the_required_fields_and_never_secrets():
    sink = audit.MemoryAuditSink()
    original = audit.get_sinks()
    audit.set_sinks(sink)
    try:
        ev = audit.record("config_change", "applied", "someone", setting="oee_perf_calc", previous_value=0,
                          new_value=1, password="hunter2", api_key="k", Authorization="Bearer x", dsn="host=h password=p")
    finally:
        audit.set_sinks(*original)
    assert sink.events == [ev] and ev.actor == "someone" and ev.outcome == "applied" and ev.timestamp and ev.correlation_id
    assert ev.details == {"setting": "oee_perf_calc", "previous_value": 0, "new_value": 1}
