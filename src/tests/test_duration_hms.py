"""24 Nov 2026: downtime, setup, offline and alarm durations are shown as FactoryDB shows them, hh:mm:ss (03:00:05),
not a rounded "3.0 hours" that can hide up to 3 minutes - in answers, cards, tables, chart hovers and exports."""
import pandas as pd

from dashboard.export_tables import clean_export_table, durations_as_hms
from llm.answer_builder import duration_formatter, fmt_hms, fmt_minutes


def test_answer_durations_are_hh_mm_ss():
    assert fmt_minutes(180.0833) == "03:00:05"
    assert fmt_minutes(702.92) == "11:42:55"
    assert fmt_minutes(52.92) == "00:52:55"
    assert fmt_minutes(0.5) == "00:00:30"
    assert fmt_minutes(None) == "not recorded"


def test_hours_go_past_24_like_factory_data():
    assert fmt_hms(51 * 60) == "51:00:00"


def test_an_asked_unit_is_still_followed():
    assert duration_formatter("downtime of VC-38 in minutes")(702.92) == "703 minutes"
    assert duration_formatter("downtime of VC-38 in hours")(702.92) == "11.7 hours"
    assert duration_formatter("downtime of VC-38")(702.92) == "11:42:55"


def test_table_minute_columns_become_hh_mm_ss_and_sort_by_duration():
    df = pd.DataFrame({"Machine": ["A", "B"], "Downtime (min)": [6330.0, 702.92]})
    out = durations_as_hms(df)
    assert list(out.columns) == ["Machine", "Downtime (hh:mm:ss)"]
    assert list(out["Downtime (hh:mm:ss)"]) == ["105:30:00", "011:42:55"]
    assert sorted(out["Downtime (hh:mm:ss)"]) == ["011:42:55", "105:30:00"]   # text order = duration order


def test_excel_keeps_minutes_next_to_hh_mm_ss_pdf_does_not():
    df = pd.DataFrame({"Downtime Reason": ["Tool Change(M1)"], "Duration (min)": [48.33]})
    excel, _ = clean_export_table(df, "excel")
    pdf, _ = clean_export_table(df, "pdf")
    assert "Duration (hh:mm:ss)" in excel.columns and "Duration (min)" in excel.columns
    assert "Duration (hh:mm:ss)" in pdf.columns and "Duration (min)" not in pdf.columns


def test_chart_hover_shows_hh_mm_ss():
    import plotly.express as px
    from dashboard.charts import _minutes_hover_hms
    fig = _minutes_hover_hms(px.pie(pd.DataFrame({"reason": ["Setting Time(M2)"], "minutes": [301.0]}),
                                    names="reason", values="minutes"))
    assert fig.data[0].customdata[0][0] == "05:01:00" and "hh:mm:ss" in fig.data[0].hovertemplate


def test_cards_say_not_recorded_instead_of_n_a():
    """24 Nov 2026: a shift with no rejection entries showed an "n/a" card."""
    from dashboard.charts import _hours_text, _num_text, _pct_text
    assert _num_text(None) == _pct_text(None) == _hours_text(None) == "Not recorded"
    assert _num_text(5) == "5"


def test_na_cycle_time_counts_zero_like_factory_data():
    """24 Nov 2026: HMC -2 on 12 Nov 2026 - 5 of 9 runs have cycle time 'NA'. FactoryDB's OEE screen shows performance
    52.24% (those runs add nothing); MFGAI took their cycle time from the Program Mapping Sheet (65.57%). Now 'NA'
    counts 0 as in FactoryDB, and the note says so instead of claiming performance is 0%."""
    from types import SimpleNamespace as Row
    from factory_data.oee import _sop_and_parts
    rows = [Row(tpct=10, yield_coefficient=1, std_cycle_time="1M00S", program="O1"),
            Row(tpct=5, yield_coefficient=1, std_cycle_time="NA", program="O9001")]
    warnings = []
    sop, parts = _sop_and_parts(rows, 0.0, 0, warnings)
    assert sop == 600 and parts == 15
    assert "O9001" in warnings[0] and "as in FactoryDB" in warnings[0]


def test_partly_na_cycle_time_does_not_claim_zero_performance():
    from llm.answer_builder import oee_answer
    data = {"machine_id": "M", "start_date": "2026-11-12", "end_date": "2026-11-12", "oee": 34.96, "availability": 74.41,
            "performance": 52.24, "quality": 89.93, "production_count": 695, "rejection_count": 70}
    raw = {"warnings": ["Program(s) O9001 have no standard cycle time ('NA') in the recorded history, so their parts "
                        "add nothing to performance, as in FactoryDB's report."]}
    text = oee_answer(data, raw, "OEE of HMC-2 on 12 November 2026", "HMC -2")
    assert "Performance is 0%" not in text and "52.24%" in text
