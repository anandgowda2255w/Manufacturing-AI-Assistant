import pytest
from datetime import date, datetime

from llm.date_resolver import application_today, resolve_date_range, resolve_dates, validate_date_range


DB = ("2023-01-12", "2026-10-28")
TODAY = date(2026, 10, 28)


def _dates(text, **kwargs):
    result = resolve_date_range(text, *DB, reference_date=TODAY, **kwargs)
    return result.start_date, result.end_date, result.resolution_type, result.validation_status


def test_explicit_named_and_iso_dates():
    for phrase in ("Jan 2 2026", "2nd January 2026", "2026 January 2", "2026 Jan 2", "2026-01-02"):
        assert _dates(phrase)[:2] == ("2026-01-02", "2026-01-02"), phrase


def test_numeric_dates_require_policy_when_ambiguous():
    assert _dates("02/01/2026")[3] == "ambiguous"
    assert _dates("02/01/2026", date_format="DMY")[:2] == ("2026-01-02", "2026-01-02")
    assert _dates("02/01/2026", date_format="MDY")[:2] == ("2026-02-01", "2026-02-01")
    assert _dates("13/02/2026")[0] == "2026-02-13"


def test_broad_scope_language_resolves_full_history_but_explicit_period_wins():
    for phrase in ("all recorded data", "entire production history", "lifetime", "lifetime total",
                   "overall OEE", "total history", "full history", "since records began", "all records"):
        result = resolve_date_range(phrase, *DB, reference_date=TODAY)
        assert (result.start_date, result.end_date, result.resolution_type) == (*DB, "complete_dataset")

    result = resolve_date_range("overall OEE for last month", *DB, reference_date=TODAY)
    assert (result.start_date, result.end_date, result.resolution_type) == (
        "2026-09-01", "2026-09-30", "relative_range")
    result = resolve_date_range("lifetime total, from April 2025 to May 2025", *DB, reference_date=TODAY)
    assert (result.start_date, result.end_date, result.resolution_type) == (
        "2025-04-01", "2025-05-31", "explicit_range")


def test_invalid_calendar_date_is_not_dropped():
    assert _dates("February 30, 2026")[3] == "invalid"


def test_relative_dates_and_calendar_periods_use_reference_date():
    expected = {
        "today": ("2026-10-28", "2026-10-28"),
        "yesterday": ("2026-10-27", "2026-10-27"),
        "day before yesterday": ("2026-10-26", "2026-10-26"),
        "two days ago": ("2026-10-26", "2026-10-26"),
        "last 7 days": ("2026-10-22", "2026-10-28"),
        "last 30 days": ("2026-09-29", "2026-10-28"),
        "last week": ("2026-10-19", "2026-10-25"),
        "this week": ("2026-10-26", "2026-10-28"),
        "last month": ("2026-09-01", "2026-09-30"),
        "this month": ("2026-10-01", "2026-10-28"),
        "last year": ("2025-01-01", "2025-12-31"),
        "this year": ("2026-01-01", "2026-10-28"),
        "current quarter": ("2026-10-01", "2026-10-28"),
        "last quarter": ("2026-07-01", "2026-09-30"),
    }
    for phrase, bounds in expected.items():
        assert _dates(phrase)[:2] == bounds, phrase


def test_relative_ranges_and_future_periods():
    assert _dates("between yesterday and today")[:2] == ("2026-10-27", "2026-10-28")
    assert _dates("from the beginning of last month until today")[:2] == ("2026-09-01", "2026-10-28")
    assert _dates("tomorrow")[3] == "future"
    assert _dates("next month")[3] == "future"


def test_explicit_ranges_inherit_year_and_reject_reverse_order():
    assert _dates("from January 2 to January 10, 2026")[:2] == ("2026-01-02", "2026-01-10")
    assert _dates("between 2026-01-10 and 2026-01-02")[:2] == ("2026-01-10", "2026-01-02")
    assert validate_date_range("2026-01-10", "2026-01-02", *DB, reference_date=TODAY)


def test_future_ranges_are_not_clipped_and_application_timezone_is_used():
    assert _dates("from 2026-10-27 to 2026-11-03")[3] == "future"
    assert resolve_dates("next month", *DB, reference_date=TODAY) == {
        "start_date": "2026-11-01", "end_date": "2026-11-30"}
    assert application_today("Asia/Kolkata", datetime(2026, 10, 27, 20, 0)) == date(2026, 10, 27)


def test_named_calendar_year_and_entire_month_clarification():
    # the current year runs from 1 January up to today (it is not refused as a future period)
    year = resolve_date_range("OEE during 2026", *DB, reference_date=TODAY)
    assert (year.start_date, year.end_date, year.validation_status) == (
        "2026-01-01", "2026-10-28", "valid")
    # a past year is the whole year; a future year is still refused as future
    past = resolve_date_range("OEE during 2025", *DB, reference_date=TODAY)
    assert (past.start_date, past.end_date) == ("2025-01-01", "2025-12-31")
    assert resolve_date_range("OEE during 2027", *DB, reference_date=TODAY).validation_status == "future"
    assert _dates("during April 2026")[:2] == ("2026-04-01", "2026-04-30")
    current_month = resolve_date_range("entire month", *DB, reference_date=TODAY)
    assert (current_month.start_date, current_month.end_date) == ("2026-10-01", "2026-10-31")
    prior_month = resolve_date_range("entire month", *DB, reference_date=TODAY,
                                     context_date="2026-04-12")
    assert (prior_month.start_date, prior_month.end_date) == ("2026-04-01", "2026-04-30")


def test_invalid_named_date_without_year_is_rejected():
    result = resolve_date_range("February 30", *DB, reference_date=TODAY)
    assert result.validation_status == "invalid"


def test_year_qualified_multi_month_ranges_keep_both_months():
    assert _dates("OEE from April 2025 to May 2025")[:2] == ("2025-04-01", "2025-05-31")
    assert _dates("OEE January 2025 to March 2025")[:2] == ("2025-01-01", "2025-03-31")
    assert _dates("OEE from April 2025 to May 2026")[:2] == ("2025-04-01", "2026-05-31")
    # Explicit days are not expanded to whole months.
    assert _dates("OEE from April 5 2025 to May 6 2025")[:2] == ("2025-04-05", "2025-05-06")


def test_a_named_month_that_is_still_running_means_its_first_day_to_today():
    # product decision 2026-11-23: "for November" on 23 November is 1-23 November (as "this month"), not refused as
    # "includes future dates"; past and future months are unchanged
    from llm.date_resolver import resolve_date_range
    def r(q):
        x = resolve_date_range(q, "2023-01-12", "2026-11-23", reference_date="2026-11-23")
        return x.start_date, x.end_date, x.validation_status
    assert r("plant downtime for november") == ("2026-11-01", "2026-11-23", "valid")
    assert r("plant downtime for november 2026") == ("2026-11-01", "2026-11-23", "valid")
    assert r("OEE for october") == ("2026-10-01", "2026-10-31", "valid")
    assert r("OEE for november 2025") == ("2025-11-01", "2025-11-30", "valid")
    assert r("OEE for december 2026")[2] == "future"


@pytest.mark.parametrize("q,start", [
    ("OEE trend for HMC-2 over the last 2 weeks", "2026-11-10"), ("OEE of HMC-2 last two weeks", "2026-11-10"),
    ("downtime past 14 days", "2026-11-10"), ("last fortnight", "2026-11-10"), ("last 7 days", "2026-11-17"),
    ("last 30 days", "2026-10-25"), ("production in the last 90 days", "2026-08-26"),
    ("past 3 months", "2026-08-24"), ("previous 2 months", "2026-09-24"), ("last couple of days", "2026-11-22"),
])
def test_last_n_days_weeks_months_end_today(q, start):
    # 2026-11-23: only "last 7 days" / "last 30 days" were understood; "last 2 weeks" asked for the period
    from llm.date_resolver import resolve_date_range
    x = resolve_date_range(q, "2023-01-12", "2026-11-23", reference_date="2026-11-23")
    assert (x.start_date, x.end_date, x.validation_status) == (start, "2026-11-23", "valid"), q


def test_last_n_with_a_named_month_keeps_the_month_rule():
    from llm.date_resolver import resolve_date_range
    x = resolve_date_range("last 2 weeks of october", "2023-01-12", "2026-11-23", reference_date="2026-11-23")
    assert (x.start_date, x.end_date) == ("2026-10-01", "2026-10-31")
    assert resolve_date_range("last week", "2023-01-12", "2026-11-23", reference_date="2026-11-23").start_date == \
        "2026-11-16"                                     # the calendar week, unchanged
