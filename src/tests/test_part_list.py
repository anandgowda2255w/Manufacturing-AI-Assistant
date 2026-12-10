"""FactoryDB Part Count Query in the bot: the per-part list (Data table / Excel export), routing of part-list and
cycle-time questions, and the cycle-time summary. Values modelled on NOVA-02, 23 Jun 2026."""
import pytest

from dashboard.charts import build_detail_table, part_list_table
from llm import analytics_patterns as ap
from llm.breakdown_answers import part_cycle_summary


def _rec(n, start, end, duration, std="14M00S", product="1HDH411015P0001", wo="31131611", shift="A"):
    return {"date": "2026-06-23", "shift": shift, "shift_id": 1, "machine_id": "M2", "machine_name": "NOVA-02(SR-32)",
            "program": "O4112", "product_id": product, "work_order_id": wo, "standard_cycle_time": std,
            "partcount": n, "start_time": start, "end_time": end, "duration": duration, "running_time": 500,
            "other_time": 100}


RECORDS = [_rec(1, "2026-06-23 08:00:12", "2026-06-23 08:05:33", 321, std="NA", product="NA", wo="NA"),
           _rec(2, "2026-06-23 10:27:45", "2026-06-23 10:37:32", 587),
           _rec(3, "2026-06-23 10:37:32", "2026-06-23 10:50:24", 772),
           _rec(4, "2026-06-23 10:50:24", "2026-06-23 11:28:42", 1502)]
DATA = {"calculation_method": "production_screen", "machine_id": "M2", "records": RECORDS,
        "daily_data": [{"date": "2026-06-23", "shift_id": 1, "shift": "A", "production": 4}]}


def test_part_list_has_factory_data_part_count_query_columns():
    df = part_list_table(DATA)
    assert list(df.columns)[:12] == ["Date", "Machine", "Shift", "Program", "Product", "Work Order Id",
                                     "Std. Cycle Time", "Part Count", "Part Counter", "Start Time", "End Time",
                                     "Duration"]
    assert len(df) == 4 and df.iloc[1]["Duration"] == "00:09:47" and df.iloc[0]["Std. Cycle Time"] == "NA"


def test_detail_table_and_export_use_the_part_list():
    df = build_detail_table("get_machine_production_summary", {"data": DATA})
    assert len(df) == 4 and "Part Count" in df.columns


def test_cycle_summary_compares_with_std_cycle_only_where_it_exists():
    text = part_cycle_summary(RECORDS)
    assert "4 part(s)" in text
    assert "3 part(s) have a std cycle time (14M00S): **1** took longer than it and 2 were within it" in text
    assert "part 4 (00:25:02 vs 00:14:00)" in text
    assert "1 part(s) have no std cycle time" in text


@pytest.mark.parametrize("q", ["Show the part count query of NOVA-02 on 23 June 2026",
                               "List the parts produced on NOVA-02 yesterday",
                               "Cycle time of each part on NOVA-02 on 23 June",
                               "Which parts took longer than the std cycle time on NOVA-02?",
                               "actual cycle times on NOVA-02 on 23 June 2026"])
def test_part_list_routing(q):
    sel = ap.part_list_selection(q, lambda s, allow_fallback_span=False: ["M2"])
    assert sel["function"] == "get_machine_production_summary"
    assert sel["arguments"] == {"machine_id": "M2", "calculation_method": "production_screen", "part_list": True}


@pytest.mark.parametrize("q", ["Production of NOVA-02 on 23 June", "Part wise OEE of NOVA-02",
                               "OEE of each part on NOVA-02 cycle time"])
def test_not_a_part_list(q):
    assert ap.part_list_selection(q, lambda s, allow_fallback_span=False: ["M2"]) is None
