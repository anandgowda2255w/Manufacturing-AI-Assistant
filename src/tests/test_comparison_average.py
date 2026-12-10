"""Review 24 Nov 2026: "What was the average OEE of NOVA-02, HMC-2 and VC-9 on 13 May 2026?" listed each machine's
OEE but not the average. FactoryDB's Average OEE is the plain mean of each machine's OEE (97.77, 38.46, 0 -> 45.41)."""
from llm.answer_builder import comparison_answer, comparison_average_text

ROWS = [{"machine_id": "M02", "machine_name": "NOVA-02(SR-32)", "oee": 97.77, "utilization": 76.41, "production": 384},
        {"machine_id": "M01", "machine_name": "HMC -2", "oee": 38.46, "utilization": 59.62, "production": 9},
        {"machine_id": "M04", "machine_name": "VC-9", "oee": 0.0, "utilization": 0.0, "production": None}]


def test_average_oee_is_the_plain_mean_and_a_zero_counts():
    text = comparison_average_text(ROWS, ["oee"], "What was the average OEE of NOVA-02, HMC-2 and VC-9?")
    assert "average OEE of the 3 machines is **45.41%**" in text


def test_average_is_given_for_each_asked_metric_and_missing_values_are_left_out():
    text = comparison_average_text(ROWS, ["utilization", "production"], "mean utilization and production of these")
    assert "45.34%" in text                                   # (76.41 + 59.62 + 0) / 3
    assert "average production of the 2 machines is **196.5 parts**" in text or "196.5" in text
    assert "1 machine with no recorded value is left out" in text


def test_no_average_unless_asked():
    assert comparison_average_text(ROWS, ["oee"], "Compare OEE of NOVA-02, HMC-2 and VC-9") == ""


def test_the_comparison_answer_leads_with_the_average():
    answer = comparison_answer(ROWS, {}, "What was the average OEE of NOVA-02, HMC-2 and VC-9 on 13 May 2026?",
                               lambda m: m, {"start_date": "2026-05-13", "end_date": "2026-05-13"})
    assert answer.startswith("The average OEE of the 3 machines is **45.41%**")
    assert "97.77%" in answer and "38.46%" in answer
