"""U-09 (rounding) and U-08 (OEE setup/load downtime source) as approved: reproduce FactoryDB."""
import math
from datetime import datetime

import pytest
from factory_data import oee
from factory_data.dotnet_compat import convert_to_long, dotnet_round, get_double_value, to_int64
from factory_data.repository import DowntimeSetting, TimePartCount
from factory_data.results import Status
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
AFTER = lambda: datetime(2026, 10, 2, 9)


@pytest.mark.parametrize("raw,expected", [(0.5, 0), (1.5, 2), (2.5, 2), (3.5, 4), (-0.5, 0), (-1.5, -2), (12.5, 12),
                                          (13.5, 14), (19.4, 19), (19.6, 20)])
def test_convert_to_int64_is_midpoint_to_even(raw, expected):
    assert to_int64(raw) == expected


def test_convert_to_int64_overflows_on_nan_and_infinity_like_dotnet():
    for bad in (float("nan"), float("inf"), None):
        with pytest.raises(OverflowError):
            to_int64(bad)


def test_convert_to_long_turns_null_and_failures_into_zero_exactly_like_utility_convert_to_long():
    assert convert_to_long(None) == 0 and convert_to_long(float("nan")) == 0 and convert_to_long("abc") == 0
    assert convert_to_long(2.5) == 2 and convert_to_long(3.5) == 4 and convert_to_long("7") == 7


@pytest.mark.parametrize("x,expected", [
    (0.125, 0.12), (0.375, 0.38), (0.625, 0.62), (0.875, 0.88),          # exact midpoints -> to even
    (2.675, 2.68), (1.115, 1.12),                                         # .NET scales by 100 first (Python round gives 2.67 / 1.11)
    (1.005, 1.0), (0.285, 0.28), (99.995, 100.0), (50.0, 50.0), (0.0, 0.0), (-0.125, -0.12)])
def test_math_round_two_digits_matches_the_dotnet_core_algorithm(x, expected):
    assert dotnet_round(x, 2) == pytest.approx(expected, abs=1e-12)


def test_dotnet_round_differs_from_python_round_where_the_algorithms_differ():
    assert dotnet_round(2.675, 2) == 2.68 and round(2.675, 2) == 2.67
    assert dotnet_round(1.115, 2) == 1.12 and round(1.115, 2) == 1.11


def test_get_double_value_display_rules():
    assert get_double_value(0.0) == "0" and get_double_value(float("nan")) == "0" and get_double_value(None) == "0"
    assert get_double_value(12.3) == "12.30" and get_double_value(1.115) == "1.12" and get_double_value(100) == "100.00"
    assert get_double_value(0.125) == "0.12"


def test_oee_percentages_use_the_dotnet_rounding():
    repo = FakeRepo()
    repo.tpc = TimePartCount("M1", 3, 3, 1, 10)       # utilisation = OT/PT*100 = 33.333...
    repo.code_secs = {}
    d = oee.get_oee(repo, "M1", W, now=AFTER).data
    assert d["utilisation_pct"] == dotnet_round(1 / 3 * 100.0, 2) == 33.33


# ---- U-08: the OEE setup/load-unload seconds come from the DAILY VIEWS, never another source --------------------
def test_setup_and_load_seconds_are_requested_with_history_type_1_even_for_raw_data_machines():
    repo = FakeRepo()
    repo.machines["M1"] = machine("M1", history_type=2)
    calls = []

    def spy(m, w, code, history_type=1):
        calls.append((code, history_type))
        return 0
    repo.downtime_seconds_for_code = spy
    repo.tpc = TimePartCount("M1", 100, 50, 60, 5)
    oee.get_oee(repo, "M1", W, now=AFTER)
    assert sorted(calls) == [("2", 1), ("3", 1)]


def test_without_daily_views_capacity_utilisation_is_unavailable_not_zero_and_nothing_is_substituted():
    repo = FakeRepo()
    repo.machines["M1"] = machine("M1", history_type=2)
    repo.tpc = TimePartCount("M1", 1000, 500, 600, 5)

    def no_views(m, w, code, history_type=1):
        raise LookupError("no daily view exists for the requested period")
    repo.downtime_seconds_for_code = no_views
    r = oee.get_oee(repo, "M1", W, now=AFTER)
    assert r.status == Status.SUCCESS                                   # A/P/Q/OEE do not depend on these inputs
    assert r.data["capacity_utilisation_pct"] is None
    assert r.data["utilisation_pct"] == 60.0
    assert any("capacity utilisation is unavailable" in w for w in r.warnings)
