"""The parity tooling (scripts/parity). The probe/runner are exercised against the SYNTHETIC PostgreSQL fixture; the comparison
rules are pure logic. NO FactoryDB reference data exists in the repository, so these tests prove the tooling, not parity."""
import csv
import json
from datetime import datetime

import pytest

from scripts.parity import db_probe, parity_compare as pc, parity_runner

psycopg2 = pytest.importorskip("psycopg2")
from factory_data.factory import build_repository_from_env, build_service_from_env
from tests.factory_data_p2 import pg_fixture as fx

DSN = fx.DSN + " options='-c search_path=mfgai_it'"


@pytest.fixture(scope="module")
def env():
    try:
        conn = fx.connect()
    except Exception as exc:
        pytest.skip(f"NOT RUN: local PostgreSQL fixture server unavailable ({type(exc).__name__})")
    fx.load(conn)
    conn.close()
    return {"MFGAI_FACTORY_DSN": DSN, "MFGAI_SETTINGS_REFRESH_SECONDS": "0"}


# ---------------------------------------------------------------- probe
def test_probe_reports_schema_settings_machines_and_orgstatus_population(env):
    r = db_probe.probe(build_repository_from_env(env))
    assert r["tables"]["devicesettings"]["present"] and "machineid" in r["tables"]["devicesettings"]["columns"]
    assert r["tables"]["shiftmanager"]["present"] is False                    # absent in the fixture: reported, not assumed
    assert r["settings"]["frequency_seconds"] == 5 and r["settings"]["oee_perf_calc"] == 0
    assert r["reportable_machines"] == ["M-001", "M-002", "M-003"] and r["enabled_machines_hidden_from_reports"] == ["M-005"]
    assert r["history_type_distribution"] and r["daily_views"]["count"] == 0
    org = r["orgstatus"]
    assert org["rows"] > 0 and 0 < org["populated"] <= org["rows"] and org["rows_where_status_differs_from_orgstatus"] >= 2
    assert {s["name"] if "name" in s else s["shiftname"] for s in r["shifts"]} >= {"A", "B", "C"}
    assert all("totalhours_matches_clock" in s for s in r["shifts"])
    md = db_probe.to_markdown(r)
    assert "Missing tables" in md


def test_probe_output_contains_no_credentials(env):
    text = json.dumps(db_probe.probe(build_repository_from_env(env)), default=str)
    for secret in ("mfgai_test", "password", "MFGAI_FACTORY_DSN"):
        assert secret not in text


# ---------------------------------------------------------------- runner
def test_runner_produces_mfgai_values_for_the_five_categories(env, tmp_path):
    svc = build_service_from_env(env)
    scenarios = [{"id": "S1", "machine_id": "M-001", "start": "2026-10-01T06:00:00", "end": "2026-10-01T14:00:00"},
                 {"id": "S2", "machine_id": "M-002", "start": "2026-10-01T06:00:00", "end": "2026-10-01T06:01:00",
                  "categories": ["alarms", "setup"]}]
    rows = parity_runner.run(svc, scenarios)
    by = {(r["scenario_id"], r["category"], r["metric"]): r for r in rows}
    assert by[("S1", "production", "part_count")]["mfgai_value"] == 27
    assert by[("S1", "downtime", "idle_seconds")]["mfgai_value"] == 750
    # 4 = 101, 101 (separate episodes), 102 (ignored by alarmsettings, but FactoryDB's alarm COUNT does not apply that
    # flag, so the runner includes it for comparability) and 103 (recovered from orgstatus)
    assert by[("S1", "alarms", "alarm_count")]["mfgai_value"] == 4
    assert by[("S1", "setup", "actual_setup_seconds")]["mfgai_value"] == 600
    assert by[("S1", "oee", "oee_pct")]["mfgai_status"] in ("SUCCESS", "PARTIAL")
    assert by[("S2", "setup", "setup_event_count")]["mfgai_value"] == "UNSUPPORTED"      # raw-data machine (U-06)
    p = tmp_path / "out.csv"
    parity_runner.write_csv(rows, str(p))
    assert list(csv.DictReader(open(p)))[0].keys() == set(parity_runner.FIELDS)


# ---------------------------------------------------------------- comparison rules
def cos(metric, value, cat="production", status="SUCCESS", sid="S1"):
    return {"scenario_id": sid, "machine_id": "M1", "start": "a", "end": "b", "category": cat, "metric": metric,
            "mfgai_value": value, "mfgai_status": status, "reason_code": "", "warnings": ""}


def ref(metric, value, cat="production", sid="S1", explanation="", approved=""):
    return {"scenario_id": sid, "category": cat, "metric": metric, "factory_data_value": value,
            "factory_data_source": "FactoryDB report", "explanation": explanation, "approved": approved}


@pytest.mark.parametrize("c,d,expected", [
    ("27", "27", "MATCH"), ("27", "28", "DIFFERENCE-UNEXPLAINED"), ("750", "750.0", "MATCH"),
])
def test_counts_and_seconds_must_match_exactly(c, d, expected):
    assert pc.classify(cos("part_count", c), ref("part_count", d))[0] == expected


@pytest.mark.parametrize("c,d,expected", [("33.33", "33.33", "MATCH"), ("33.33", "33.34", "MATCH"), ("33.33", "33.35", "DIFFERENCE-UNEXPLAINED"),
                                          ("12.3", "12.30", "MATCH"), ("0", "0", "MATCH"), ("95.5", "95.50 %", "MATCH")])
def test_percentages_may_differ_by_the_two_decimal_display_rounding_only(c, d, expected):
    assert pc.classify(cos("oee_pct", c, "oee"), ref("oee_pct", d, "oee"))[0] == expected


def test_a_difference_needs_an_explanation_and_explicit_approval():
    base = (cos("part_count", "27"), ref("part_count", "30"))
    assert pc.classify(*base)[0] == "DIFFERENCE-UNEXPLAINED"
    assert pc.classify(cos("part_count", "27"), ref("part_count", "30", explanation="decrease counted as 1"))[0] == "KNOWN DIFFERENCE - NEEDS APPROVAL"
    assert pc.classify(cos("part_count", "27"), ref("part_count", "30", explanation="x", approved="yes"))[0] == "APPROVED DIFFERENCE"


def test_unsupported_and_unavailable_results_are_kept_apart_from_calculation_failures():
    assert pc.classify(cos("setup_event_count", "UNSUPPORTED", "setup"), None)[0].startswith("NOT COMPARABLE (UNSUPPORTED")
    assert pc.classify(cos("part_count", "", status="NO_DATA"), ref("part_count", "5"))[0].startswith("NOT COMPARABLE (MFGAI NO_DATA")
    assert pc.classify(cos("part_count", "27"), None)[0].startswith("NOT COMPARED")


CATS = ("production", "oee", "downtime", "alarms", "setup")


def _all_match():
    cs = [cos("m", "1", c) for c in CATS]
    rs = [ref("m", "1", c) for c in CATS]
    return cs, rs


def test_parity_is_established_only_when_every_category_matches_with_nothing_unexplained():
    cs, rs = _all_match()
    assert pc.compare(cs, rs)["verdict"] == "PARITY ESTABLISHED"
    rs[1] = ref("m", "2", "oee")                                      # one unexplained oee difference
    res = pc.compare(cs, rs)
    assert res["verdict"] == "PARITY NOT ESTABLISHED" and any("oee" in p for p in res["problems"])


def test_parity_is_not_established_when_a_category_has_no_comparison_at_all():
    cs, rs = _all_match()
    res = pc.compare(cs[:4], rs[:4])
    assert res["verdict"] == "PARITY NOT ESTABLISHED" and "setup: no MATCH recorded" in res["problems"]
    assert pc.compare(cs, [])["verdict"] == "PARITY NOT ESTABLISHED"          # nothing supplied by FactoryDB


def test_the_report_has_every_required_column_and_the_configuration_context():
    cs, rs = _all_match()
    ctx = {"settings": {"oee_perf_calc": 0, "frequency_seconds": 5, "max_diff_part_count": 1000},
           "machines": {"M1": {"history_type": 1, "time_calculation_type": 1, "ignore_alarms": False}}}
    res = pc.compare(cs, rs, ctx)
    row = res["rows"][0]
    for col in ("Machine ID", "Date/time range", "Relevant configuration", "Inputs / query conditions", "FactoryDB result",
                "MFGAI result", "Difference", "Explanation", "Final disposition"):
        assert col in row
    assert "OeePerfCalc=0" in row["Relevant configuration"]
    assert pc.to_markdown(res).startswith("# FactoryDB parity report - PARITY ESTABLISHED")
