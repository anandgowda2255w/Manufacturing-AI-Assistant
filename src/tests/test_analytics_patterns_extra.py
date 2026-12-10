"""Rules added from the 23 Nov 2026 routing probe (scripts/e2e/question_bank_extra.json, route_probe.py).

Each wording reached the LLM classifier + router before (2-4 s, 50-120 s under the Groq free-tier limit; several were
answered "machine-wise or plant-wide?" or refused as off-topic). Offline: machine names come from a fixed registry."""
import re

import pytest

from llm import analytics_patterns as ap
from llm.entity_vocabulary import correct_query_terms
from llm.function_selector import _BARE_ORDERS, _has_plant_scope

REGISTRY = {"hmc-2": "_M01", "hmc2": "_M01", "vtl-4": "_M12", "vc-9": "_M04", "vc-38": "_M10", "tc-28": "_M07",
            "nova-02": "_M02"}


def extract(text, allow_fallback_span=False):
    low = (text or "").lower()
    return list(dict.fromkeys(mid for name, mid in REGISTRY.items() if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", low)))


def sel(q):
    return ap.select(q, extract)


def fn_args(q):
    s = sel(q)
    return (s or {}).get("function"), (s or {}).get("arguments", {})


# --- rankings worded without "which machine ... highest" ---------------------------------------------------------
@pytest.mark.parametrize("q,metric,order,limit", [
    ("top 3 machines by OEE last week", "oee", "desc", 3),
    ("bottom 5 machines by availability yesterday", "availability", "asc", 5),
    ("lowest OEE machine yesterday", "oee", "asc", None),
    ("rank machines by idle time this week", "downtime", "desc", None),
    ("leaderboard of machines by output this week", "production", "desc", None),
    ("which 2 machines had the highest rejection last week", "rejection", "desc", 2),
])
def test_ranking_wordings(q, metric, order, limit):
    f, a = fn_args(q)
    assert f == "rank_machines_by_metric" and a["metric"] == metric and a["order"] == order, q
    assert a.get("limit") == limit, q


def test_ranking_by_parts_produced_is_not_the_part_wise_report():
    # "by parts" read as "per part" sent this to the work-order report, which then asked for a machine
    assert ap.breakdown_selection("rank machines by parts produced last month", extract) is None
    assert ap.breakdown_selection("production by part for HMC-2", extract)["function"] == "get_work_order_production"


def test_ranking_without_a_measure_is_the_machine_comparison():
    assert fn_args("best machine yesterday")[0] == "compare_machine_analytics"


def test_ranking_words_about_one_named_machine_are_not_a_fleet_ranking():
    assert fn_args("highest OEE of HMC-2 machine last week")[0] != "rank_machines_by_metric"


# --- the plant as a whole, one measure ---------------------------------------------------------------------------
@pytest.mark.parametrize("q,function,extra", [
    ("what is the plant OEE this month", "get_oee_analytics", {}),
    ("plant availability yesterday", "get_oee_analytics", {"requested_metric": "availability"}),
    ("overall plant performance last week", "get_oee_analytics", {}),           # overall, not the component
    ("plant performance rate last week", "get_oee_analytics", {"requested_metric": "performance"}),
    ("how much did the plant produce last week", "get_production_summary", {"calculation_method": "production_screen"}),
    ("plant rejection rate for october", "get_rejection_analytics", {}),
    ("total changeovers in the plant this month", "get_plant_setup_time", {}),
    ("alarm summary for the plant this week", "get_alarm_analytics", {}),
])
def test_plant_wide_single_measure(q, function, extra):
    f, a = fn_args(q)
    assert f == function, q
    assert {k: a.get(k) for k in ("requested_metric", "calculation_method") if k in a or k in extra} == extra, q


@pytest.mark.parametrize("q", ["daily plant OEE this week", "plant OEE per machine last week",
                               "compare plant OEE with last month", "plant OEE by shift yesterday"])
def test_plant_trends_splits_and_comparisons_keep_their_own_rules(q):
    assert fn_args(q)[0] not in ("get_oee_analytics",), q


def test_plant_summary_without_a_measure():
    for q in ("how is the plant doing today", "plant summary for yesterday"):
        assert fn_args(q) == ("compare_machine_analytics", {"machine_ids": None}), q


# --- alarms across the machines, shift report ------------------------------------------------------------------
@pytest.mark.parametrize("q", ["alarm count per machine for october", "machines with alarms today",
                               "give me the entire data of machines in the database which were in the alarm state"])
def test_alarms_across_machines(q):
    assert fn_args(q)[0] == "get_alarm_analytics", q


def test_shift_report_is_per_shift_production():
    assert fn_args("shift report for NOVA-02 yesterday") == (
        "get_machine_production_summary", {"machine_id": "_M02", "calculation_method": "production_screen"})


# --- one machine: current state, efficiency, "was ... down" -----------------------------------------------------
@pytest.mark.parametrize("q,mid", [("is HMC-2 working?", "_M01"), ("hmc2 status", "_M01"),
                                   ("what is VTL-4 doing now", "_M12"), ("show me live status of VC-38", "_M10")])
def test_one_machine_current_state(q, mid):
    assert fn_args(q) == ("get_current_machine_status", {"machine_id": mid}), q


@pytest.mark.parametrize("q", ["status of HMC-2 yesterday", "was HMC-2 running last week", "OEE status of HMC-2",
                               "compare status of HMC-2 with VC-9"])
def test_a_period_measure_or_comparison_is_not_the_current_state(q):
    assert fn_args(q)[0] != "get_current_machine_status", q


@pytest.mark.parametrize("q,mid", [("what happened on HMC-2 yesterday", "_M01"),
                                   ("full report for VC-38 last week", "_M10"),
                                   ("everything about NOVA-02 yesterday", "_M02")])
def test_one_machine_summary_is_the_investigation(q, mid):
    assert fn_args(q) == ("investigate_machine_performance", {"machine_id": mid}), q


def test_efficiency_is_oee_and_past_down_is_downtime():
    assert fn_args("what was the efficiency of HMC-2 yesterday")[0] == "calculate_oee"
    assert fn_args("how much was VC-9 down last week")[0] == "get_machine_downtime"
    assert "downtime" not in ap.metrics_in("is VC-9 down")          # present tense: its current state


# --- orders without "production"/"work" in front ----------------------------------------------------------------
@pytest.mark.parametrize("q", ["which orders are running on VC-9", "how far along is the order on VTL-4",
                               "which orders are behind schedule", "orders completed this week"])
def test_bare_orders_are_orders(q):
    assert _BARE_ORDERS.search(q), q


@pytest.mark.parametrize("q", ["rank machines in order of downtime", "in order to improve OEE",
                               "list machines in descending order of OEE", "sort by OEE in ascending order",
                               "the order of machines by output"])
def test_order_as_a_sequence_is_not_an_order(q):
    assert not _BARE_ORDERS.search(q), q


def test_orders_with_a_placeholder_period_still_ask_for_the_dates(monkeypatch):
    # bank E10: the plain-"orders" rule must not take "orders imported between two dates" from the placeholder rule
    import llm.function_selector as fs
    monkeypatch.setattr(fs, "extract_machine_mentions", extract)
    assert fs._specialized_tool_selection("Show orders imported between two dates.") is None
    assert fs._specialized_tool_selection("which orders are running on VC-9")["function"] == \
        "get_production_order_progress"


# --- scope words that mean every machine --------------------------------------------------------------------------
@pytest.mark.parametrize("q", ["alarm count per machine for november", "machines with alarms today",
                               "the entire data of machines in the database", "how did the whole shop floor perform"])
def test_every_machine_wordings_are_plant_scope(q):
    assert _has_plant_scope(q), q


# --- "this" is never corrected to "tips" ---------------------------------------------------------------------------
@pytest.mark.parametrize("q", ["OEE of HMC-2 this month", "give me this weeks oee", "is this right"])
def test_common_words_are_not_corrected(q):
    assert correct_query_terms(q) == q


@pytest.mark.parametrize("typo,fixed", [("downtme of VC9", "downtime of VC9"), ("setp time hmc2", "setup time hmc2"),
                                        ("avilability of nova02", "availability of nova02"),
                                        ("preventve measures for HMC-2", "preventive measures for HMC-2")])
def test_real_typos_are_still_corrected(typo, fixed):
    assert correct_query_terms(typo) == fixed
