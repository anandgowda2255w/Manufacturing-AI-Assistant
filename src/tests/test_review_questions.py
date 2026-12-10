"""Every question from the chatbot vs FactoryDB review (comparison doc, 13 May / 19 June / 23 June 2026, and the review
fixes of 18-19 Nov 2026) goes to the FactoryDB report it is compared with. A fixed question must not quietly move to
another analysis again.

The answers' values are checked against the real FactoryDB database by scripts/e2e/check_review_values.py (the test
suite never connects to FactoryDB). Answer wording and screen behaviour of the fixes have their own tests:
test_monthly_utilization, test_product_word_kept, test_export_tables, test_utilization_answer_ui,
test_oee_no_value_reason, test_hide_machine_ids, test_equal_count_note, test_factory_data_average_oee, test_part_list,
test_work_order_oee."""
from unittest.mock import patch

import pytest

from llm import analytics_patterns as ap
from llm import function_selector as fs
from llm.entity_vocabulary import correct_query_terms

MACHINES = {"NOVA-02": "_M02", "HMC -2": "_M01", "VC-9": "_M04"}


def _extract(query, allow_fallback_span=False):
    return [mid for name, mid in MACHINES.items() if name.lower() in (query or "").lower()]


def route(query):
    """The deterministic selection the assistant makes (llm/assistant.py): typo correction, the specialised rules,
    then the analytics patterns."""
    q = correct_query_terms(query)
    with patch.object(fs, "extract_machine_mentions", side_effect=_extract):
        sel = fs._specialized_tool_selection(q) or ap.select(q, _extract)
    assert sel, f"no deterministic selection for {query!r}"
    return sel.get("function") or sel.get("deterministic"), sel.get("arguments") or {}


# (question, expected function, expected arguments that must be present)
CASES = [
    # 1. Production - Part Count Query (NOVA-02, 13 May: 384 = 171 / 136 / 77)
    ("Production of NOVA-02 on 13 May 2026", "get_machine_production_summary",
     {"calculation_method": "production_screen"}),
    ("Shift wise production of NOVA-02 on 13 May 2026", "get_machine_production_summary",
     {"calculation_method": "production_screen"}),
    ("Show the part count query of NOVA-02 on 23 June 2026", "get_machine_production_summary",
     {"calculation_method": "production_screen"}),
    # 2. Downtime - Analysis (HMC -2, 23 June: 03:00:05)
    ("Downtime of HMC -2 on 23 June 2026", "get_machine_downtime", {}),
    ("Shift wise downtime of HMC -2 on 23 June 2026", "get_shift_analytics", {"metric": "downtime"}),
    # 3. Setup time - Analysis, Setting Time (M2)
    ("Setup time of HMC -2 on 13 May 2026", "get_machine_setup_time", {}),
    # 4. Work order production - Work Order screen (HMC -2, product 100001, 13 May: Actual Qty 9)
    ("Production of HMC -2 for product 100001 on 13 May 2026", "get_work_order_production",
     {"granularity": "day", "product_id": "100001"}),
    ("Shift wise production of HMC -2 for product 100001 on 13 May 2026", "get_work_order_production",
     {"granularity": "shift", "product_id": "100001"}),
    # 5. OEE - OEE report, Normal Oee (HMC -2 13 May 38.46 %; shifts 70.96 / 37.70 / 0, average 36.22 %;
    #    NOVA-02 22-23 June: Average OEE 36.63 %)
    ("OEE of HMC -2 on 13 May 2026", "calculate_oee", {}),
    ("OEE of HMC -2 for each shift on 13 May 2026", "get_shift_analytics", {"metric": "oee"}),
    ("OEE of NOVA-02 from 22 June 2026 to 23 June 2026", "calculate_oee", {}),
    ("VC-9 OEE on 23 June 2026", "calculate_oee", {}),
    # 6. Utilization - Daily And OEE / Monthly Utilization (NOVA-02 23 June 69.52 %; shifts 42.43 / 80.30 / 85.30;
    #    HMC -2 May 28.57 %, Total Output 256)
    ("Utilization of NOVA-02 on 23 June 2026", "calculate_oee", {"requested_metric": "utilization"}),
    ("What was the utilization of NOVA-02 on 23 June 2026?", "calculate_oee", {"requested_metric": "utilization"}),
    ("Shift wise utilization of NOVA-02 on 23 June 2026", "get_shift_analytics", {"metric": "utilization"}),
    ("Utilization of HMC -2 in May 2026", "calculate_oee", {"requested_metric": "utilization"}),
    # 7. Part-wise OEE - OEE report, PartWise Oee (HMC -2, 19 June: 95.16 / 47.74 / 0, Total OEE 47.63 %)
    ("Part wise OEE of HMC -2 on 19 June 2026", "get_part_wise_oee", {"granularity": "day"}),
    ("Shift-wise OEE by product for HMC -2 on 19 June 2026", "get_part_wise_oee", {"granularity": "shift"}),
    ("Product wise OEE of HMC -2 by shift on 19 June 2026", "get_part_wise_oee", {"granularity": "shift"}),
    ("Part wise OEE of HMC -2 by shift on 19 June 2026", "get_part_wise_oee", {"granularity": "shift"}),
    # 8. Operator-wise OEE - OEE report, Operator Oee (NOVA-02, 23 June: Average OEE 66.51 %)
    ("Operator wise OEE of NOVA-02 by shift on 23 June 2026", "get_operator_wise_oee", {"granularity": "shift"}),
    ("Operator wise OEE of NOVA-02 on 23 June 2026", "get_operator_wise_oee", {"granularity": "day"}),
    # 9. Rejections - Rejection Count (NOVA-02 13 May: none; 23 April: shift A 5)
    ("Rejections of NOVA-02 on 13 May 2026", "get_machine_rejection", {}),
    ("Shift wise rejections of NOVA-02 on 23 April 2026", "get_shift_analytics", {"metric": "rejection"}),
    # Maintenance priorities were removed on review: a short "not supported" answer, never another analysis
    ("Show maintenance priorities for all machines", "maintenance_not_available", {}),
    ("Does HMC -2 need servicing?", "maintenance_not_available", {}),
    ("Which machines need maintenance?", "maintenance_not_available", {}),
]


@pytest.mark.parametrize("question,function,expected", CASES, ids=[c[0] for c in CASES])
def test_review_question_goes_to_its_factory_data_report(question, function, expected):
    got_function, args = route(question)
    assert got_function == function
    for key, value in expected.items():
        assert args.get(key) == value, f"{key}: {args.get(key)!r} != {value!r}"


def test_maintenance_answer_says_it_is_not_supported():
    from llm.assistant import _deterministic_selection_reply
    reply = _deterministic_selection_reply({"deterministic": "maintenance_not_available", "arguments": {}})["reply"]
    assert "I don't support maintenance analysis" in reply and "not available in this version" not in reply
