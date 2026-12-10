"""'product' is a real word in part-wise OEE questions: the typo correction must not turn it into 'production'
(that sent "Shift-wise OEE by product for HMC -2" to normal shift-wise OEE)."""
import pytest

from llm import analytics_patterns
from llm.entity_vocabulary import correct_query_terms

EXTRACT = lambda q, allow_fallback_span=False: ["_M01"]


@pytest.mark.parametrize("query", [
    "Shift-wise OEE by product for HMC -2 on 19 June 2026",
    "Product wise OEE of HMC -2 by shift on 19 June 2026",
    "OEE by products for HMC -2 on 19 June 2026",
])
def test_product_is_not_corrected_to_production(query):
    assert correct_query_terms(query) == query


@pytest.mark.parametrize("query,granularity", [
    ("Shift-wise OEE by product for HMC -2 on 19 June 2026", "shift"),
    ("Product wise OEE of HMC -2 by shift on 19 June 2026", "shift"),
    ("Part wise OEE of HMC -2 by shift on 19 June 2026", "shift"),
    ("Product wise OEE of HMC -2 on 19 June 2026", "day"),
])
def test_part_wise_questions_reach_part_wise_oee(query, granularity):
    sel = analytics_patterns.breakdown_selection(correct_query_terms(query), EXTRACT)
    assert sel["function"] == "get_part_wise_oee" and sel["arguments"]["granularity"] == granularity


def test_real_typos_are_still_corrected():
    assert "production" in correct_query_terms("productoin of HMC -2 yesterday")
    assert "downtime" in correct_query_terms("downtme of HMC -2 yesterday")
