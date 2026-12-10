from datetime import date, datetime, time
from factory_data import shifts
from factory_data.results import Status
from tests.factory_data_p2.fake_repo import FakeRepo

D = date(2026, 10, 1)


def rows(*specs):
    return [{"slno": i + 1, "name": n, "start": datetime(2000, 1, 1, *s), "end": datetime(2000, 1, 1, *e),
             "total_hours": 8} for i, (n, s, e) in enumerate(specs)]


def three_shift_repo(first_night=False):
    r = FakeRepo()
    if first_night:
        r.shift_rows_data = rows(("Night", (22, 0), (6, 0)), ("Day", (6, 0), (14, 0)), ("Eve", (14, 0), (22, 0)))
    else:
        r.shift_rows_data = rows(("A", (6, 0), (14, 0)), ("B", (14, 0), (22, 0)), ("C", (22, 0), (6, 0)))
    return r


def test_cross_midnight_last_shift():
    w = shifts.get_shift_windows(three_shift_repo(), D).windows
    assert (w[2].start, w[2].end) == (datetime(2026, 10, 1, 22), datetime(2026, 10, 2, 6))
    assert (w[0].start, w[0].end) == (datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
    assert [x.shift_id for x in w] == [1, 2, 3]


def test_cross_midnight_first_shift_pushes_later_shifts_to_next_day():
    r = shifts.get_shift_windows(three_shift_repo(True), D)
    w = r.windows
    assert (w[0].start, w[0].end) == (datetime(2026, 10, 1, 22), datetime(2026, 10, 2, 6))
    assert (w[1].start, w[1].end) == (datetime(2026, 10, 2, 6), datetime(2026, 10, 2, 14))
    assert (w[2].start, w[2].end) == (datetime(2026, 10, 2, 14), datetime(2026, 10, 2, 22))
    assert r.warnings == []                       # contiguous, non-overlapping


def test_no_shift_configuration_is_unavailable_and_never_defaulted():
    r = shifts.get_shift_windows(FakeRepo(), D)
    assert r.status == Status.UNAVAILABLE and r.reason_code == "NO_SHIFT_CONFIGURATION"


def test_gaps_overlaps_and_duplicate_names_are_reported_not_repaired():
    repo = FakeRepo()
    repo.shift_rows_data = rows(("A", (6, 0), (13, 0)), ("A", (14, 0), (22, 30)), ("C", (22, 0), (23, 0)))
    w = shifts.get_shift_windows(repo, D).warnings
    assert any("used more than once" in x for x in w) and any("gap" in x for x in w) and any("overlap" in x for x in w)


def test_production_day_starts_at_first_shift():
    from factory_data.service import ManufacturingService
    day = ManufacturingService(three_shift_repo()).production_day(D)
    assert day.data["start"] == datetime(2026, 10, 1, 6) and day.data["end"] == datetime(2026, 10, 2, 6)


def test_select_shift_by_name_slno_and_errors():
    w = shifts.get_shift_windows(three_shift_repo(), D).windows
    assert shifts.select_shift(w, "b").data["shift"].shift_id == 2
    assert shifts.select_shift(w, "3").data["shift"].name == "C"
    assert shifts.select_shift(w, "Z").reason_code == "UNKNOWN_SHIFT"


def test_comparison_is_complete_for_finished_day():
    r = shifts.compare_shifts(three_shift_repo(), "M1", D, metrics=("production", "downtime"),
                              now=lambda: datetime(2026, 10, 5))
    assert r.status in (Status.SUCCESS, Status.PARTIAL)
    assert [s["shift"] for s in r.data["shifts"]] == ["A", "B", "C"]
    assert all(s["state"] == "COMPLETE" for s in r.data["shifts"])
    assert any("both adjacent shifts" in w for w in r.warnings)


def test_comparison_flags_not_started_and_in_progress_shifts():
    r = shifts.compare_shifts(three_shift_repo(), "M1", D, metrics=("production",),
                              now=lambda: datetime(2026, 10, 1, 15, 0))
    states = {s["shift"]: s["state"] for s in r.data["shifts"]}
    assert states == {"A": "COMPLETE", "B": "IN_PROGRESS", "C": "NOT_STARTED"}
    assert r.status == Status.PARTIAL and not r.is_final


def test_comparison_input_validation():
    repo = three_shift_repo()
    assert shifts.compare_shifts(repo, "M1", D, metrics=("bogus",)).reason_code == "INVALID_METRIC"
    assert shifts.compare_shifts(repo, "M1", D, shifts=["A"], now=lambda: datetime(2026, 10, 5)).reason_code == "TOO_FEW_SHIFTS"
    assert shifts.compare_shifts(repo, "M1", D, shifts=["A", "Q"]).reason_code == "UNKNOWN_SHIFT"


def test_same_shift_across_days():
    r = shifts.compare_shift_across_days(three_shift_repo(), "M1", "A", [D, date(2026, 10, 2)],
                                         now=lambda: datetime(2026, 10, 5))
    assert [d["date"] for d in r.data["days"]] == ["2026-10-01", "2026-10-02"]
    assert shifts.compare_shift_across_days(three_shift_repo(), "M1", "A", [D]).reason_code == "TOO_FEW_DATES"
