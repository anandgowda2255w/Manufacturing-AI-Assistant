"""FactoryDB part-wise OEE (OeeType 2), operator-wise OEE (OeeType 3) and the Work Order report, ported from
OeeUtilController / WorkOrderController. Synthetic repository; real-data reference values are in the docstring of
factory_data/work_order_oee.py."""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from factory_data import work_order_oee as woo
from factory_data.repository import DowntimeSetting
from llm import analytics_patterns as ap
from llm.breakdown_answers import breakdown_oee_answer, work_order_answer

SETTINGS = [DowntimeSetting("1", "Breakdown", 1), DowntimeSetting("2", "Setting", 2),
            DowntimeSetting("5", "No operator", 3), DowntimeSetting("999", "Others(M999)", 0)]


# downtime list (GetWorkOrderMacroAnalysis handling)
def test_unknown_codes_pool_into_999_with_factory_data_name():
    e = woo.downtime_entries([("1", 100), ("X", 30), ("Y", 20)], SETTINGS)
    assert [(x["code"], x["seconds"]) for x in e] == [("1", 100), ("999", 50)]
    assert e[1]["name"] == "Others(M999)"


def test_unknown_code_overwrites_configured_999_quirk():
    e = woo.downtime_entries([("999", 500), ("X", 30)], SETTINGS)
    assert [(x["code"], x["seconds"]) for x in e] == [("999", 30)]      # FactoryDB sets the value, it does not add


# one row (OeeType 2/3 formula)
class _Repo:
    def __init__(self, rows=None, macro=None, rejected=0, perf_calc=0, rows_by_kind=None):
        self.rows, self.macro, self.rejected = rows or [], macro or [], rejected
        self.rows_by_kind = rows_by_kind
        self.settings = SimpleNamespace(require_oee_perf_calc=lambda: perf_calc)

    def work_order_downtime(self, m, w, product, wo):
        return self.macro

    def rejection_total_program(self, mid, program, w):
        return self.rejected

    def downtime_settings(self):
        return SETTINGS

    def shift_rows(self):
        return [{"slno": 1, "name": "A", "start": datetime(2000, 1, 1, 7), "end": datetime(2000, 1, 1, 15, 30)},
                {"slno": 2, "name": "B", "start": datetime(2000, 1, 1, 15, 30), "end": datetime(2000, 1, 2, 0)},
                {"slno": 3, "name": "C", "start": datetime(2000, 1, 1, 0), "end": datetime(2000, 1, 1, 7)}]

    def work_order_rows(self, m, w, kind):
        if self.rows_by_kind:
            return self.rows_by_kind(w, kind)
        return self.rows

    def downtime_seconds_for_code(self, m, w, code):
        return {"3": 120, "2": 600}[code]


M = SimpleNamespace(machine_id="M2", machine_name="NOVA-02")


def _src(**kw):
    base = dict(program="O4112", product_id="P1", work_order_id="W1", operator_id="9001", std_cycle_time="14M00S",
                start=datetime(2026, 6, 23, 15, 30), end=datetime(2026, 6, 24), tpt=30000, tot=27000, tpct=32,
                yield_coefficient=1)
    base.update(kw)
    return base


def test_row_oee_matches_factory_data_formula():
    repo = _Repo(macro=[("2", 1000), ("5", 2000), ("1", 500)], rejected=2)
    r = woo.row_oee(repo, M, _src(), None, SETTINGS, 0)
    temp, temp1 = 30000 - 1000 - 2000, 30000 - 2000
    assert r["availability"] == round(temp / temp1 * 100, 2)
    assert r["performance"] == round(32 * 840 / temp * 100, 2)
    assert r["quality"] == round(30 / 32 * 100, 2)
    assert r["oee"] == round((temp / temp1) * (32 * 840 / temp) * (30 / 32) * 100, 2)
    assert r["output"] == 32 and r["rejected"] == 2


def test_row_without_cycle_time_is_zero_and_flagged():
    r = woo.row_oee(_Repo(), M, _src(std_cycle_time="NA"), None, SETTINGS, 0)
    assert r["performance"] == 0 and r["oee"] == 0 and r["performance_basis_missing"]


def test_yield_is_ceiled_for_quality_but_not_performance():
    r = woo.row_oee(_Repo(rejected=1), M, _src(tpct=10, yield_coefficient=1.5), None, SETTINGS, 0)
    assert r["output"] == 15                                  # ceil(10 x 1.5)
    assert r["quality"] == round(14 / 15 * 100, 2)
    assert r["performance"] == round(10 * 840 / 30000 * 100, 2)


def test_oee_perf_calc_1_uses_operation_over_power():
    r = woo.row_oee(_Repo(), M, _src(), None, SETTINGS, 1)
    assert r["performance"] == round(27000 / 30000 * 100, 2)


# part-wise, date option: Total OEE = sum of shift OEEs / configured shifts
def _two_rows_in_a(w, kind):
    if w.start.hour != 7:
        return []
    return [_src(tpt=10000, tpct=0), _src(tpt=10000, tpct=10, std_cycle_time="10M00S")]


def test_part_day_total_divides_by_all_configured_shifts():
    repo = _Repo(rows_by_kind=_two_rows_in_a)
    res = woo.part_or_operator_oee(repo, M, date(2026, 6, 23), date(2026, 6, 23), "part", "day",
                                   now=datetime(2026, 7, 1))
    row_oees = [r["oee"] for r in res["rows"]]
    assert row_oees == [0.0, 60.0]                            # 10 x 600 / 10000
    day = res["days"][0]
    assert day["shift_oee"] == {"A": 30.0, "B": 0.0, "C": 0.0}  # plain mean of A's rows; B, C without rows
    assert day["total_oee"] == 10.0                           # (30 + 0 + 0) / 3


def test_operator_day_is_plain_mean_per_operator():
    def rows(w, kind):
        if w.start.hour == 7:
            return [_src(operator_id="9001", tpt=10000, tpct=10, std_cycle_time="10M00S")]
        if w.start.hour == 15:
            return [_src(operator_id="9001", tpt=10000, tpct=5, std_cycle_time="10M00S"),
                    _src(operator_id="9002", tpt=10000, tpct=0)]
        return []
    res = woo.part_or_operator_oee(_Repo(rows_by_kind=rows), M, date(2026, 6, 23), date(2026, 6, 23), "operator",
                                   "day", now=datetime(2026, 7, 1))
    by_op = {d["operator_id"]: d for d in res["days"]}
    assert by_op["9001"]["total_oee"] == 45.0 and by_op["9001"]["rows"] == 2   # (60 + 30) / 2
    assert by_op["9002"]["total_oee"] == 0.0
    only = woo.part_or_operator_oee(_Repo(rows_by_kind=rows), M, date(2026, 6, 23), date(2026, 6, 23), "operator",
                                    "shift", {"operator_id": "9001"}, now=datetime(2026, 7, 1))
    assert {r["operator_id"] for r in only["rows"]} == {"9001"} and only["average_oee"] == 45.0


def test_future_shifts_are_not_evaluated():
    calls = []
    repo = _Repo(rows_by_kind=lambda w, k: calls.append(w.start) or [])
    woo.part_or_operator_oee(repo, M, date(2026, 6, 23), date(2026, 6, 23), "part", "shift",
                             now=datetime(2026, 6, 23, 16))
    assert all(s < datetime(2026, 6, 23, 16) for s in calls) and len(calls) == 2      # C (00-07) and A; not B


# Work Order report (Utility.GenerateWorkOrderDetails)
def test_work_order_report_row_formulas():
    src = dict(product_id="P1", work_order_id="W1", std_cycle_time="14M00S", operator_id="9001", n4="", n5="",
               n6="", n8="", n9="", n10="", start=datetime(2026, 6, 23, 18), end=datetime(2026, 6, 24, 7),
               tpt=45260, tot=37965, tpct=45, yield_coefficient=1)
    repo = _Repo(rows_by_kind=lambda w, k: [src] if k == 1 else [])
    res = woo.work_order_production(repo, M, date(2026, 6, 23), date(2026, 6, 23), "day", now=datetime(2026, 7, 1))
    r = res["rows"][0]
    assert r["load_unload_seconds"] == 120 and r["setting_seconds"] == 600
    assert r["actual_cycle_seconds"] == (37965 + 120) // 45
    assert r["expected_qty"] == (37965 + 120) // 840 and r["actual_qty"] == 45
    assert r["achievement_pct"] == round(45 / ((37965 + 120) // 840) * 100, 2)
    assert r["downtime_seconds"] == 45260 - 37965
    filtered = woo.work_order_production(repo, M, date(2026, 6, 23), date(2026, 6, 23), "day",
                                         {"work_order_id": "OTHER"}, now=datetime(2026, 7, 1))
    assert filtered["rows"] == []


def test_a_work_order_row_that_starts_and_ends_at_the_same_moment_counts_without_downtime_lookup():
    """24 Nov 2026: "Shift wise production of HMC -2 for product 100001 on 13 May 2026" failed with "window end
    must be after window start" - one row at a shift boundary has no duration."""
    at = datetime(2026, 5, 13, 15, 30)
    src = dict(product_id="100001", work_order_id="W1", std_cycle_time="60M00S", operator_id="1", n4="", n5="",
               n6="", n8="", n9="", n10="", start=at, end=at, tpt=0, tot=0, tpct=1, yield_coefficient=1)
    repo = _Repo(rows_by_kind=lambda w, k: [src] if k == 1 else [])
    res = woo.work_order_production(repo, M, date(2026, 5, 13), date(2026, 5, 13), "shift", now=datetime(2026, 7, 1))
    assert res["row_count"] == 3                     # the row is returned for each shift window that held it
    r = res["rows"][0]
    assert r["load_unload_seconds"] == 0 and r["setting_seconds"] == 0 and r["actual_qty"] == 1


# routing
def _extract(q, allow_fallback_span=False):
    return ["M2"] if "NOVA-02" in q else []


@pytest.mark.parametrize("q,function,extra", [
    ("Part wise OEE of NOVA-02 on 23 June 2026", "get_part_wise_oee", {"granularity": "day"}),
    ("Shift-wise OEE by product for NOVA-02", "get_part_wise_oee", {"granularity": "shift"}),
    ("OEE of NOVA-02 for work order 31131611", "get_part_wise_oee", {"work_order_id": "31131611"}),
    ("Operator wise OEE of NOVA-02 by shift", "get_operator_wise_oee", {"granularity": "shift"}),
    ("OEE of operator 9001 on NOVA-02", "get_operator_wise_oee", {"operator_id": "9001"}),
    ("Production of NOVA-02 for work order 31131611 from 22 June to 23 June 2026", "get_work_order_production",
     {"work_order_id": "31131611"}),
    ("Production by product on NOVA-02", "get_work_order_production", {}),
])
def test_breakdown_routing(q, function, extra):
    sel = ap.breakdown_selection(q, _extract)
    assert sel["function"] == function and sel["arguments"]["machine_id"] == "M2"
    for k, v in extra.items():
        assert sel["arguments"][k] == v


@pytest.mark.parametrize("q", ["Show production order progress for NOVA-02", "Which work orders are pending?",
                               "OEE of NOVA-02", "Production of NOVA-02", "Compare work orders on NOVA-02 and VC-9 tasks"])
def test_not_a_breakdown(q):
    assert ap.breakdown_selection(q, _extract) is None


# answers
def test_answers_render_factory_data_values():
    data = {"by": "part", "machine_name": "NOVA-02", "start_date": "2026-06-23", "end_date": "2026-06-23",
            "granularity": "day", "filters": {}, "average_oee": 69.73, "performance_basis_missing_rows": 1,
            "days": [{"date": "2026-06-23", "shift_oee": {"A": 31.08, "B": 87.97, "C": 90.13}, "total_oee": 69.73,
                      "output": 79, "downtimes": []}],
            "rows": [{"date": "2026-06-23", "shift": "B", "program": "O4112", "product_id": "P1", "work_order_id": "W1",
                      "availability": 100.0, "performance": 87.97, "quality": 100.0, "oee": 87.97, "output": 32,
                      "rejected": 0}]}
    text = breakdown_oee_answer(data, {}, "part wise oee")
    assert "Part-wise OEE of NOVA-02" in text and "69.73%" in text and "31.08%" in text and "87.97%" in text
    wo = {"machine_name": "NOVA-02", "start_date": "2026-06-23", "end_date": "2026-06-23", "granularity": "day",
          "filters": {"work_order_id": "W1"},
          "rows": [{"date": "2026-06-23", "product_id": "P1", "work_order_id": "W1", "operator_id": "9001",
                    "start": "2026-06-23 18:24:39", "end": "2026-06-24 06:59:57", "power_seconds": 45260,
                    "operation_seconds": 37965, "downtime_seconds": 7295, "load_unload_seconds": 0,
                    "setting_seconds": 0, "std_cycle_seconds": 840, "actual_cycle_seconds": 774,
                    "expected_qty": 45, "actual_qty": 49, "achievement_pct": 108.89}]}
    text = work_order_answer(wo, {}, "work order")
    assert "**NOVA-02 produced 49 parts of product P1" in text and "(work order W1)" in text
    assert "49 of 45 expected parts" in text and "108.89%" in text and "not ERP" in text


def test_operator_wise_answer_uses_factory_datas_row_layout():
    # NOVA-02, 23 June 2026: FactoryDB's operator OEE report shows these 6 rows and 'Average OEE : 66.51 %'
    def row(shift, op, die, opn, oee, out):
        return {"date": "2026-06-23", "shift": shift, "operator_id": op, "program": "O4112", "product_id": die,
                "work_order_id": opn, "availability": 100.0, "performance": oee, "quality": 100.0, "oee": oee,
                "output": out, "rejected": 0}
    rows = [row("A", "NA", "NA", "NA", 0.0, 7), row("A", "NA", "1HDH411015P0001", "31131611", 56.54, 9),
            row("A", "9002", "1HDH411015P0001", "31131611", 80.10, 4), row("B", "9002", "P", "W", 80.31, 10),
            row("B", "9001", "P", "W", 91.96, 22), row("C", "9001", "P", "W", 90.13, 27)]
    days = [{"date": "2026-06-23", "operator_id": op, "total_oee": v, "rows": 2, "output": o}
            for op, v, o in (("NA", 28.27, 16), ("9002", 80.2, 14), ("9001", 91.04, 49))]
    data = {"by": "operator", "machine_name": "NOVA-02(SR-32)", "start_date": "2026-06-23", "end_date": "2026-06-23",
            "granularity": "day", "filters": {}, "average_oee": 66.51, "rows": rows, "days": days}
    text = breakdown_oee_answer(data, {}, "Operator wise OEE of NOVA-02 on 23 June 2026")
    main = text.split("<!--details-->")[0]
    assert "Average OEE 66.51%" in main
    assert "shift A (operator 9002, O4112 / product 1HDH411015P0001) 80.10%, 4 parts" in main
    assert "|" not in main                            # sentences only: the rows are the data table below
    assert "28.27%" not in main                      # the per-operator average is only in the details
    assert "28.27%" in text and "not a FactoryDB screen value" in text


def test_part_wise_shift_answer_is_a_sentence_without_a_table():
    # HMC -2, 19 June 2026, FactoryDB PartWise OEE (Options = Shift): 95.16 / 47.74 / 0 %, Average OEE 47.63 %
    rows = [{"date": "2026-06-19", "shift": sh, "program": "O7260", "product_id": "937260-2",
             "work_order_id": "31111663", "availability": 100.0, "performance": v, "quality": 100.0, "oee": v,
             "output": o, "rejected": 0} for sh, v, o in (("A", 95.16, 4), ("B", 47.74, 2), ("C", 0.0, 0))]
    data = {"by": "part", "machine_name": "HMC -2", "start_date": "2026-06-19", "end_date": "2026-06-19",
            "granularity": "shift", "filters": {}, "average_oee": 47.63, "rows": rows, "days": []}
    main = breakdown_oee_answer(data, {}, "Shift-wise OEE by product for HMC -2 on 19 June 2026").split(
        "<!--details-->")[0]
    assert "Average OEE 47.63%" in main and "|" not in main
    assert "Shift A (O7260 / product 937260-2) 95.16%, 4 parts" in main and "shift C (O7260 / product 937260-2) 0.00%" in main
