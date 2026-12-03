"""The midnight part-count note is left out of a combined OEE + Production answer when both counts are equal."""
from llm import measure_plans as mp
from llm.answer_builder import KEEP, part_count_note

S, E = "2026-05-13", "2026-05-13"
DAILY, SHIFT = part_count_note(S, E, "daily"), part_count_note(S, E, "shift")


def _responses(oee_count, prod_count, prod_end=E):
    oee = {"function_name": "calculate_oee", "reply": f"The OEE is 38.46%.\n\n{KEEP}{DAILY}\n\nNo rejections.",
           "raw_data": {"data": {"machine_id": "M", "start_date": S, "end_date": E, "production_count": oee_count}}}
    prod = {"function_name": "get_machine_production_summary", "reply": f"9 parts.\n\n{SHIFT}",
            "raw_data": {"data": {"machine_id": "M", "start_date": S, "end_date": prod_end,
                                  "total_production": prod_count}}}
    return [("oee", oee), ("production", prod)]


def test_note_removed_when_counts_equal():
    out = dict(mp._drop_equal_count_notes(_responses(9.0, 9)))
    assert "midnight" not in out["oee"]["reply"] and "midnight" not in out["production"]["reply"]
    assert out["oee"]["reply"] == "The OEE is 38.46%.\n\nNo rejections."
    assert out["production"]["reply"] == "9 parts."


def test_note_kept_when_counts_differ():
    out = dict(mp._drop_equal_count_notes(_responses(383.0, 384)))
    assert DAILY in out["oee"]["reply"] and SHIFT in out["production"]["reply"]


def test_note_kept_when_periods_differ():
    out = dict(mp._drop_equal_count_notes(_responses(9.0, 9, prod_end="2026-05-14")))
    assert DAILY in out["oee"]["reply"]


def test_single_measure_untouched():
    oee_only = _responses(9.0, 9)[:1]
    assert mp._drop_equal_count_notes(oee_only) == oee_only
