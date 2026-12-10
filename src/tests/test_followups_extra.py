"""Follow-ups added from the 23 Nov 2026 routing probe (llm/conversation_context.py). The LLM Router got 1 of 13
right ("which measure?", "machine-wise or plant-wide?", "outside my focus"). Offline: hand-built chat history."""
import pytest

from llm import conversation_context as cc

WEEK = {"start_date": "2026-11-16", "end_date": "2026-11-22"}
REG = {"vtl-4": "_M12", "tc-28": "_M07", "vc-38": "_M10", "hmc-2": "_M01", "vc-9": "_M04"}


def extract(text, allow_fallback_span=False):
    return [mid for name, mid in REG.items() if name in (text or "").lower()]


def history(*results):
    out = []
    for r in results:
        out += [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a", "result": r}]
    return out


def res(function, raw_data=None, **arguments):
    return {"function_name": function, "arguments": arguments, "raw_data": raw_data or {"status": "success"}}


OEE_HMC2 = res("calculate_oee", machine_id="_M01", **WEEK)
DOWN_VC9 = res("get_machine_downtime", machine_id="_M04", **WEEK)
DOWN_TC28 = res("get_machine_downtime", machine_id="_M07", **WEEK)
ALARM_VTL4 = res("get_machine_alarm_history", machine_id="_M12", **WEEK)
PLANT_PROD = res("get_production_summary", calculation_method="production_screen",
                 machine_ids=["_M01", "_M04", "_M07"], **WEEK)
RANKING = res("rank_machines_by_metric", {"status": "success", "data": {"ranking": [{"machine_id": "_M07"}]}},
              metric="production", order="desc", machine_ids=["_M01", "_M04", "_M07"], **WEEK)


# --- another machine, same measure and period -------------------------------------------------------------------
@pytest.mark.parametrize("q,mid", [("what about VTL-4", "_M12"), ("same for TC-28", "_M07"),
                                   ("show the same for VC-38", "_M10"), ("and VTL-4?", "_M12")])
def test_machine_switch(q, mid):
    s = cc.machine_switch_followup(q, history(OEE_HMC2), extract(q), False, extract)
    assert s["function"] == "calculate_oee" and s["arguments"] == {"machine_id": mid, **WEEK}
    assert s["context"] in cc.PERIOD_CARRYING_CONTEXTS


def test_machine_switch_with_a_new_period_lets_the_date_step_resolve_it():
    s = cc.machine_switch_followup("what about VTL-4 last month", history(OEE_HMC2), ["_M12"], True, extract)
    assert s["arguments"] == {"machine_id": "_M12"}


@pytest.mark.parametrize("q", ["downtime for VTL-4",               # another measure: a question of its own
                               "compare with VTL-4",                # comparison: the pronoun rule's job
                               "what about VTL-4 and its spindle",  # adds something else
                               "what about the plant"])
def test_machine_switch_only_for_a_plain_switch(q):
    assert cc.machine_switch_followup(q, history(OEE_HMC2), extract(q), False, extract) is None


def test_machine_switch_needs_a_previous_one_machine_answer():
    assert cc.machine_switch_followup("what about VTL-4", history(PLANT_PROD), ["_M12"], False, extract) is None


# --- compare both -----------------------------------------------------------------------------------------------
def test_compare_both_after_the_same_measure_for_two_machines():
    s = cc.machine_comparison_followup("compare both", history(DOWN_VC9, DOWN_TC28), False)
    assert s["function"] == "compare_machine_analytics" and s["arguments"] == {"machine_ids": ["_M04", "_M07"], **WEEK}


def test_compare_both_for_production_and_alarms_uses_their_comparison():
    prod = [res("get_machine_production_summary", machine_id=m, calculation_method="production_screen", **WEEK)
            for m in ("_M01", "_M12")]
    assert cc.machine_comparison_followup("compare them", history(*prod), False)["function"] == "get_production_summary"
    alarms = [res("get_machine_alarm_history", machine_id=m, **WEEK) for m in ("_M01", "_M12")]
    s = cc.machine_comparison_followup("compare the two", history(*alarms), False)
    assert s["function"] == "rank_machines_by_metric" and s["arguments"]["metric"] == "alarms"


def test_compare_both_needs_two_machines_with_the_same_measure():
    assert cc.machine_comparison_followup("compare both", history(OEE_HMC2, DOWN_TC28), False) is None
    assert cc.machine_comparison_followup("compare both", history(DOWN_VC9, DOWN_VC9), False) is None
    assert cc.machine_comparison_followup("compare both on OEE and the weather", history(DOWN_VC9, DOWN_TC28),
                                          False) is None


# --- which one is the highest; its ... after a ranking -----------------------------------------------------------
def test_which_one_is_highest_ranks_the_previous_machines():
    s = cc.ranking_followup("which one is the highest", history(PLANT_PROD), False)
    assert s["function"] == "rank_machines_by_metric"
    assert s["arguments"] == {"metric": "production", "order": "desc", "machine_ids": ["_M01", "_M04", "_M07"], **WEEK}
    assert cc.ranking_followup("which one is the lowest?", history(PLANT_PROD), False)["arguments"]["order"] == "asc"


def test_which_one_needs_several_machines_before():
    assert cc.ranking_followup("which one is the highest", history(OEE_HMC2), False) is None


def test_its_after_a_ranking_is_the_first_ranked_machine():
    s = cc.pronoun_followup("show its rejection", history(RANKING), [])
    assert s["function"] == "get_machine_rejection" and s["arguments"] == {"machine_id": "_M07", **WEEK}


def test_its_after_a_ranking_without_a_measure_is_not_guessed():
    assert cc.pronoun_followup("show it", history(RANKING), []) is None


# --- which alarm, why so low, daily ----------------------------------------------------------------------------------
def test_which_alarm_came_most_is_the_same_alarm_history():
    s = cc.pronoun_followup("which alarm came most", history(ALARM_VTL4), [])
    assert s["function"] == "get_machine_alarm_history" and s["arguments"] == {"machine_id": "_M12", **WEEK}


@pytest.mark.parametrize("prev", [OEE_HMC2, res("get_shift_analytics", machine_id="_M01", metric="oee", **WEEK)])
def test_why_so_low_investigates_that_machine_and_period(prev):
    s = cc.why_followup("why so low", history(prev), False)
    assert s["function"] == "investigate_machine_performance" and s["arguments"] == {"machine_id": "_M01", **WEEK}


def test_why_only_as_a_follow_up_about_the_value():
    assert cc.why_followup("why is the sky blue", history(OEE_HMC2), False) is None
    assert cc.why_followup("why so low", history(ALARM_VTL4), False) is None        # alarms: no investigation


def test_daily_please_is_the_per_day_trend():
    s = cc.daily_followup("daily please", history(DOWN_VC9), False)
    assert s["function"] == "get_metric_trend"
    assert s["arguments"] == {"machine_id": "_M04", "metric": "downtime", "granularity": "day", **WEEK}


def test_daily_after_alarms_is_not_answered_by_a_rule():
    assert cc.daily_followup("daily please", history(ALARM_VTL4), False) is None


# --- the period of these follow-ups is kept by the date step --------------------------------------------------------
def test_every_new_follow_up_carries_its_period():
    for name in ("machine_switch_followup", "machine_comparison_followup", "ranking_followup", "why_followup",
                 "daily_followup", "pronoun_followup"):
        assert name in cc.PERIOD_CARRYING_CONTEXTS
