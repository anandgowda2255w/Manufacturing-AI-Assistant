"""Plant-wide shift analytics (combined per shift) and the rerun-cost fixes (cached status, stable chart keys)."""
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from analytics import shift_analytics


def _machine(mid, name, shifts, comparable=True):
    return mid, {"state": "SUCCESS", "data": {"machine_id": mid, "machine_name": name, "comparable": comparable,
                                              "shifts": shifts}}


def _shift(sid, name, **values):
    return dict({"shift_id": sid, "shift": name, "covered": 7, "no_data": 0, "not_started": 0, "outside_history": 0,
                 "failed": 0, "in_progress": False}, **values)


def _run(per_machine, metric):
    svc = SimpleNamespace(repo=SimpleNamespace(list_machines=lambda: []), _now=None)
    with patch("factory_data.production_screen._machine_parts", lambda repo, ids, part: iter(per_machine)):
        return shift_analytics.calculate_plant(svc, [m for m, _ in per_machine], date(2026, 11, 2),
                                               date(2026, 11, 8), metric)


def test_plant_oee_per_shift_is_the_plain_mean_over_machines():
    res = _run([_machine("M1", "A1", [_shift(1, "A", oee=40.0, availability=70.0, performance=60.0, quality=95.0),
                                      _shift(2, "B", oee=50.0, availability=80.0, performance=65.0, quality=96.0)]),
                _machine("M2", "A2", [_shift(1, "A", oee=60.0, availability=90.0, performance=70.0, quality=95.0),
                                      _shift(2, "B", oee=30.0, availability=60.0, performance=55.0, quality=91.0)])],
               "oee")
    shifts = {s["shift"]: s for s in res["data"]["shifts"]}
    assert shifts["A"]["oee"] == 50.0 and shifts["B"]["oee"] == 40.0
    assert shifts["A"]["covered"] == 14 and res["data"]["comparable"] and res["state"] == "SUCCESS"
    assert res["data"]["machine_name"] == "the plant (2 machines)"


def test_plant_downtime_per_shift_is_summed_and_missing_machines_are_not_zero():
    res = _run([_machine("M1", "A1", [_shift(1, "A", downtime_minutes=100.0), _shift(2, "B", downtime_minutes=40.0)]),
                _machine("M2", "A2", [_shift(1, "A", downtime_minutes=20.0), _shift(2, "B", downtime_minutes=None)]),
                _machine("M3", "A3", [_shift(1, "A", downtime_minutes=None), _shift(2, "B", downtime_minutes=None)])],
               "downtime")
    shifts = {s["shift"]: s for s in res["data"]["shifts"]}
    assert shifts["A"]["downtime_minutes"] == 120.0 and shifts["B"]["downtime_minutes"] == 40.0
    assert res["data"]["machines_without_records"] == ["A3"]
    assert not res["data"]["comparable"] and res["state"] == "PARTIAL"     # B lacks M2: not the same machines


def test_plant_shift_range_is_capped():
    svc = SimpleNamespace(repo=SimpleNamespace(list_machines=lambda: []), _now=None)
    res = shift_analytics.calculate_plant(svc, ["M1"], date(2026, 10, 1), date(2026, 10, 31), "oee")
    assert res["reason_code"] == "PLANT_SHIFT_RANGE_TOO_LONG" and "7 days" in res["message"]


@patch("llm.router.ask_llm")
def test_plant_shift_question_runs_plant_wide_instead_of_asking_for_a_machine(mock_llm, monkeypatch):
    from llm import assistant
    from llm.assistant import process_query
    calls = []
    monkeypatch.setattr(assistant, "_execute_and_respond",
                        lambda fn, args, *a, **k: calls.append((fn, dict(args))) or {"reply": "ran", "function_name": fn})
    mock_llm.return_value = json.dumps({"route_type": "FUNCTION_CALL", "function": "get_shift_analytics",
                                        "arguments": {"machine_id": None, "start_date": None, "end_date": None,
                                                      "metric": "oee"},
                                        "missing_parameters": [], "confidence": 0.9, "reason": None})
    process_query("Which shift had the best OEE across the plant in May 2026?")
    assert calls and calls[0][0] == "get_shift_analytics" and calls[0][1]["scope"] == "plant"
    assert not calls[0][1].get("machine_id")


def test_chart_keys_are_stable_across_reruns():
    from dashboard import charts
    keys = []
    for _ in range(2):                       # two reruns drawing the same two charts of one message
        charts.begin_chart_keys("3")
        keys.append((charts._chart_key("oee"), charts._chart_key("oee")))
    assert keys[0] == keys[1] and keys[0][0] != keys[0][1]
