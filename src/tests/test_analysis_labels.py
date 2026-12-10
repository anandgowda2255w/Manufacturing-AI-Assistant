"""Every analysis has a readable name in the sidebar ("Recent analyses") and in report titles - never its internal
function name (review 20 Nov 2026: the sidebar showed "get_part_wise_oee — HMC -2")."""
import pytest

from backend.function_registry import FUNCTION_REGISTRY
from dashboard.reports import _analysis_name
from dashboard.ui import ANALYSIS_LABELS, analysis_label


def test_every_registered_analysis_has_a_display_name():
    assert sorted(set(FUNCTION_REGISTRY) - set(ANALYSIS_LABELS)) == []


@pytest.mark.parametrize("function_name", sorted(FUNCTION_REGISTRY))
def test_sidebar_and_report_names_are_never_the_internal_name(function_name):
    for name in (analysis_label(function_name, {}), _analysis_name(function_name)):
        assert function_name not in name and "_" not in name, name


def test_part_and_operator_wise_oee_names():
    assert analysis_label("get_part_wise_oee", {}) == "Part-wise OEE"
    assert analysis_label("get_operator_wise_oee", {}) == "Operator-wise OEE"
    assert analysis_label("get_work_order_production", {}) == "Work Order Production"
    assert _analysis_name("get_part_wise_oee") == "Part-wise OEE"


def test_an_unlisted_analysis_still_gets_a_readable_name():
    assert analysis_label("get_new_thing_analytics", {}) == "New thing analytics"
