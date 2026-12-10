"""The 'materialized views were unavailable' source note is logged, never shown in an answer."""
import logging

from llm import answer_builder as ab

NOTE = ("FactoryDB materialized views were unavailable for 2025-01-01 (+365 more; 366 total). MFGAI ran the supplied "
        "FactoryDB CreateMachineView SELECT read-only against machinerealtimehistory for the requested dates; "
        "no manufacturing objects were written.")


def test_source_route_note_is_logged_not_shown(caplog):
    with caplog.at_level(logging.INFO, logger="llm.answer_builder"):
        text = ab.limitations_block([NOTE, "Some machines have records for only part of the period."])
    assert "materialized" not in text and "CreateMachineView" not in text
    assert "only part of the period" in text                       # real limitations still shown
    assert any("materialized views were unavailable" in r.getMessage() for r in caplog.records)


def test_answer_with_only_the_source_note_has_no_details_section():
    oee = {"scope": "plant", "start_date": "2026-10-01", "end_date": "2026-10-31", "oee": 41.0,
           "availability": 73.0, "performance": 68.0, "quality": 82.4, "machines_counted": 37}
    text = ab.plant_oee_answer(oee, {"warnings": [NOTE]}, "plant oee last month", str)
    assert ab.DETAILS not in text and "materialized" not in text
