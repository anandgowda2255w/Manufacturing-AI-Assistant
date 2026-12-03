"""A year inside a full date ("for 2026-11-12") is that day, never the whole year."""
import pytest

from llm.date_resolver import resolve_date_range

DB = ("2023-01-12", "2026-11-17")


@pytest.mark.parametrize("query,expected", [
    ("Compare HMC-2 and TC-28 for 2026-11-12.", ("2026-11-12", "2026-11-12")),
    ("OEE of VC-9 for 2026-11-12", ("2026-11-12", "2026-11-12")),
    ("downtime in 2026-11-01", ("2026-11-01", "2026-11-01")),
    ("OEE for 2025", ("2025-01-01", "2025-12-31")),          # a year on its own is still the whole year
    ("OEE during 2024", ("2024-01-01", "2024-12-31")),
])
def test_year_word_rule_does_not_swallow_a_full_date(query, expected):
    r = resolve_date_range(query, *DB)
    assert (r.start_date, r.end_date) == expected
