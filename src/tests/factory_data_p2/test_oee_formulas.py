import math
import pytest
from factory_data.oee import OeeInputs, compute_oee, parse_std_cycle_seconds, _sop_and_parts
from factory_data.repository import SopRow


def inp(**kw):
    base = dict(at=28800, pt=27000, ct=15000, ot=21600, tgit=1800, tsit=0, sop=18900,
                parts_for_quality=100, rejected=5, oee_perf_calc=0,
                downtime_total=3000, setup_seconds=600, load_unload_seconds=300)
    base.update(kw)
    return OeeInputs(**base)


def test_hand_calculated_example():
    c = compute_oee(inp())
    # MOT=1800; temp=28800-1800-0-1800=25200; A=25200/27000
    assert c.mot == 1800
    assert c.availability == pytest.approx(25200 / 27000)
    assert c.performance == pytest.approx(18900 / 25200)          # 0.75
    assert c.quality == pytest.approx(0.95)
    assert c.oee == pytest.approx((25200 / 27000) * 0.75 * 0.95)
    assert c.uptime == pytest.approx(1.0)
    assert c.utilisation == pytest.approx(80.0)
    assert c.effective_utilisation == pytest.approx(15000 / 27000 * 100)
    # capacity: min(600+300, 3000)=900
    assert c.capacity_utilisation == pytest.approx((21600 + 900) / 27000 * 100)


def test_capacity_uses_downtime_cap():
    c = compute_oee(inp(downtime_total=200))
    assert c.capacity_utilisation == pytest.approx((21600 + 200) / 27000 * 100)


def test_part_count_zero_gives_quality_one_not_zero():
    assert compute_oee(inp(parts_for_quality=0, rejected=0)).quality == 1.0


def test_quality_negative_is_clamped_to_zero():
    assert compute_oee(inp(parts_for_quality=10, rejected=15)).quality == 0.0


def test_zero_power_time_zero_denominator_availability_and_utilisation():
    c = compute_oee(inp(pt=0, ct=0, ot=0, tgit=0, tsit=0, sop=0))
    assert c.availability == 0.0            # temp=0, denominator 0 -> NaN -> 0
    assert c.utilisation == 0.0 and c.effective_utilisation == 0.0 and c.capacity_utilisation == 0.0
    assert "POWER_TIME_ZERO" in c.flags


def test_negative_availability_clamped():
    c = compute_oee(inp(tgit=40000))
    assert c.availability == 0.0
    assert c.oee == 0.0


def test_values_above_available_time_are_capped():
    c = compute_oee(inp(pt=40000, ct=50000, ot=60000, tgit=0))
    assert c.mot == 0                       # PT capped at AT
    assert c.utilisation == pytest.approx(100.0)   # OT capped to AT / PT capped to AT


def test_perf_calc_1_uses_operation_over_power():
    c = compute_oee(inp(oee_perf_calc=1))
    assert c.performance == pytest.approx(21600 / 27000)


def test_perf_calc_1_with_zero_power_time_is_undefined_not_zero():
    c = compute_oee(inp(oee_perf_calc=1, pt=0, ct=0, ot=0))
    assert c.performance is None and c.oee is None
    assert "PERFORMANCE_UNDEFINED" in c.flags


def test_performance_zero_denominator_gives_zero_for_sop_branch():
    # temp == 0 -> NaN/Inf -> 0 (FactoryDB convention)
    c = compute_oee(inp(at=1000, pt=500, tgit=500, tsit=0, sop=100))
    assert c.performance == 0.0


def test_special_invalid_time_reduces_denominator_and_uptime():
    c = compute_oee(inp(tsit=2880))
    assert c.uptime == pytest.approx((28800 - 2880) / 28800)
    assert c.availability == pytest.approx((28800 - 1800 - 2880 - 1800) / (28800 - 2880 - 1800))


@pytest.mark.parametrize("text,secs", [("1H2M30S", 3750), ("45S", 45), ("2M", 120), ("1H", 3600),
                                       ("", 0), ("00:30", 0)])
def test_std_cycle_time_parsing(text, secs):
    assert parse_std_cycle_seconds(text) == secs


def test_sop_loop_matches_factory_data_rules():
    rows = [SopRow("P1", "A", "W1", "30S", 10, 1.0),       # 30*10 = 300, parts 10
            SopRow("P2", "B", "W2", "1M", 4, 0.5),         # 60*4 = 240, parts ceil(2.0)=2
            SopRow("P3", "C", "W3", "NA", 6, 1.0)]         # skipped for SOP, parts 6
    w = []
    sop, parts = _sop_and_parts(rows, 999, 0, w)
    assert sop == 540 and parts == 18
    assert len(w) == 1 and "P3" in w[0] and "as in FactoryDB" in w[0]     # the 'NA' program is named, not hidden


def test_sop_not_used_when_perf_calc_is_1_or_no_rows():
    assert _sop_and_parts([SopRow("P", "A", "W", "1M", 4, 1.0)], 77, 1, []) == (0.0, 77)
    assert _sop_and_parts([], 77, 0, []) == (0.0, 77)


def test_unparseable_cycle_time_is_flagged():
    w = []
    sop, _ = _sop_and_parts([SopRow("P", "A", "W", "00:30", 5, 1.0)], 5, 0, w)
    assert sop == 0 and w and "could not be parsed" in w[0]
