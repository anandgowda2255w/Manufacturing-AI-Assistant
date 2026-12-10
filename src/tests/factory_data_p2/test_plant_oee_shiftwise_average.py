"""Plant OEE follows FactoryDB OEEController shiftwiseaverage (GetShiftAverage)."""
from factory_data import plant


def ok(oee, a, p, q):
    return {"status": "SUCCESS", "data": {"oee_pct": oee, "availability_pct": a, "performance_pct": p,
                                          "quality_pct": q}}


def test_mean_over_all_machines_with_no_activity_counted_like_factory_data():
    machines = {"M1": ok(60.0, 80.0, 75.0, 100.0),
                "M2": ok(40.0, 50.0, 80.0, 100.0),
                "M3": {"status": "NO_DATA", "data": None}}          # nothing recorded: A=0, P=0, Q=100, OEE=0
    p = plant.oee_shiftwise_average(machines)
    assert p["average_oee_pct"] == round((60 + 40 + 0) / 3, 2)
    assert p["average_availability_pct"] == round((80 + 50 + 0) / 3, 2)
    assert p["average_performance_pct"] == round((75 + 80 + 0) / 3, 2)
    assert p["average_quality_pct"] == 100.0
    assert p["machines_counted"] == 3 and p["machines_without_data_counted_as_no_activity"] == ["M3"]
    assert p["complete"] is True and "shiftwiseaverage" in p["rule"]


def test_failed_machines_are_left_out_and_listed_never_invented():
    machines = {"M1": ok(60.0, 80.0, 75.0, 100.0),
                "M2": {"status": "UNAVAILABLE", "data": None},
                "M3": {"status": "ERROR", "data": None}}
    p = plant.oee_shiftwise_average(machines)
    assert p["average_oee_pct"] == 60.0 and p["machines_counted"] == 1
    assert p["machines_failed"] == ["M2", "M3"] and p["complete"] is False


def test_no_usable_machine_gives_no_figure():
    p = plant.oee_shiftwise_average({"M1": {"status": "ERROR", "data": None}})
    assert p["average_oee_pct"] is None and p["complete"] is False
    p = plant.oee_shiftwise_average({"M1": {"status": "NO_DATA", "data": None}})
    assert p["average_oee_pct"] == 0.0 and p["machines_included"] == [] and p["complete"] is False


def test_success_without_an_oee_value_is_not_averaged_as_zero():
    # e.g. performance undefined: the OEE is unknown, so it must not silently become 0 in the mean
    machines = {"M1": ok(60.0, 80.0, 75.0, 100.0),
                "M2": {"status": "SUCCESS", "data": {"oee_pct": None, "availability_pct": 70.0}}}
    p = plant.oee_shiftwise_average(machines)
    assert p["average_oee_pct"] == 60.0 and p["machines_failed"] == ["M2"]
