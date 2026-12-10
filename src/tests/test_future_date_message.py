"""Future periods: the reply says nothing can be forecast and gives the recorded range; the period picked next is
answered as a recorded result for that period, never in the original forecast wording."""
import datetime

from llm import assistant
from llm.date_resolver import validate_date_range


def test_future_message_gives_the_recorded_range():
    msg = validate_date_range("2027-01-01", "2027-01-01", "2023-01-12", "2026-11-17",
                              reference_date=datetime.date(2026, 11, 17))
    assert "future dates" in msg                      # the caller reopens the period picker on this phrase
    assert "I can't forecast" in msg
    assert "Data is available from 12-Jan-2023 to 17-Nov-2026" in msg


def test_before_the_data_starts_gives_the_recorded_range():
    msg = validate_date_range("2019-01-01", "2019-12-31", "2023-01-12", "2026-11-17",
                              reference_date=datetime.date(2026, 11, 17))
    assert msg.startswith("There is no recorded data for that period.")
    assert "Data is available from 12-Jan-2023 to 17-Nov-2026" in msg


def test_the_picked_period_is_answered_without_the_forecast_wording():
    r = assistant._future_date_response("calculate_oee", {"machine_id": "_FACTORY00001D01M13", "start_date": "2027-01-01",
                                                          "end_date": "2027-01-01"}, "That period includes future dates.")
    pending = r["pending_state"]
    assert r["needs_dates"] is True                       # the picker is still offered
    assert "start_date" not in pending["arguments"] and "end_date" not in pending["arguments"]
    assert pending["user_query"] == "What is the OEE for this machine?"
