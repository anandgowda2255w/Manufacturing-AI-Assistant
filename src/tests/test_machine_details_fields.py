"""Machine details: part progress, and spindle speed / feed rate / overrides while the machine is working."""
from dashboard.ui import _machine_details, _part_progress


def _fields(data):
    return {r["Field"]: r["Value"] for r in _machine_details(data)}


def _working(**row):
    base = {"spindlespeed": "1250", "actualfeedrate": "480", "spindleoverride": "100", "feedoverride": "100"}
    return {"state": "WORKING", "program": "O9004", "status_duration": "00:01:40",
            "current_part_count": "16", "target_part_count": "105", "dashboard_row": {**base, **row}}


def test_progress_replaces_the_two_part_rows():
    f = _fields(_working())
    assert f["Progress"] == "16 / 105 (15%)"
    assert "Recorded parts" not in f and "Target parts" not in f


def test_progress_without_a_target_shows_the_count_only():
    assert _part_progress("16", "0") == "16 parts"
    assert _part_progress("16", None) == "16 parts"
    assert _part_progress(None, "105") is None
    assert _part_progress("NA", "105") is None


def test_working_machine_shows_cutting_values():
    f = _fields(_working())
    assert f["Spindle speed"] == "1,250 RPM" and f["Feed rate"] == "480"


def test_overrides_appear_only_when_not_100_percent():
    assert "Spindle override" not in _fields(_working()) and "Feed override" not in _fields(_working())
    f = _fields(_working(spindleoverride="80", feedoverride="120"))
    assert f["Spindle override"] == "80%" and f["Feed override"] == "120%"


def test_cutting_values_are_hidden_when_not_working():
    for state in ("IDLE", "ALARM", "OFFLINE"):
        f = _fields(dict(_working(), state=state))
        assert not {"Spindle speed", "Feed rate", "Spindle override", "Feed override"} & set(f)
        assert f["Progress"] == "16 / 105 (15%)"


def test_missing_or_na_cutting_values_are_left_out():
    f = _fields(_working(spindlespeed="NA", actualfeedrate=None, spindleoverride="NA"))
    assert "Spindle speed" not in f and "Feed rate" not in f and "Spindle override" not in f
    assert "Spindle speed" not in _fields(dict(_working(), dashboard_row=None))
