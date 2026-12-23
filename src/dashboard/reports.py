"""
dashboard/reports.py — "Export Report" (PDF / Excel).

This file only ever REUSES data that has already been computed for the
dashboard - the same `response` dict (function_name, raw_data, summary,
recommendations, arguments) that dashboard/ui.py already renders, the
same chart figure dashboard/charts.py already builds, and the exact same
DataFrame (build_detail_table) the Data Table tab already shows via
st.dataframe(). The dashboard is the single source of truth: nothing
here re-runs the analysis, calls the LLM again, touches the database,
or builds a separate/summarized table - both exports show the exact
same columns, rows, order, and values as the dashboard.

Do NOT put any analytics/business-logic calculations in this file -
if a number doesn't already exist somewhere in `response`, it doesn't
belong in the exported report either.
"""

import io
import logging
import os
import signal
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pandas as pd
from openpyxl.styles import Font, Alignment, PatternFill

from branding import neutral_deep, product_name
from constants import SCOPE_ANALYSIS_TYPES, ALL_AUTHORIZED_MACHINES_KEY
from dashboard.charts import (
    get_chart_figure,
    build_detail_table,
    _period_label,
    _machine_label,
)

# function_name -> (label, "machine" | "plant"), derived from the same
# single source of truth constants.py already uses for the machine-wise
# vs plant-wide clarification buttons, so this can never drift out of
# sync with what those buttons are labeled.
_FUNCTION_SCOPE = {}
for _entry in SCOPE_ANALYSIS_TYPES.values():
    _FUNCTION_SCOPE[_entry["machine_function"]] = (_entry["label"], "machine")
    _FUNCTION_SCOPE[_entry["plant_function"]] = (_entry["label"], "plant")


def _period_sentence(start_date, end_date):
    """'2026-04-01' / '2026-04-30' -> '01-Apr-2026 to 30-Apr-2026' (for prose, not tables)."""
    return _period_label(start_date, end_date).replace(" -> ", " to ")


def _analysis_name(function_name):
    """Readable name of an analysis for report titles ("Downtime Analysis", "Production Orders & Tasks") - never
    the internal function name."""
    if function_name in _FUNCTION_SCOPE:
        return f"{_FUNCTION_SCOPE[function_name][0]} Analysis"
    from dashboard.ui import ANALYSIS_LABELS
    if function_name in ANALYSIS_LABELS:
        return ANALYSIS_LABELS[function_name]
    return " ".join(w.capitalize() for w in str(function_name or "analysis").removeprefix("get_").split("_"))


def _all_machines_count(arguments):
    """Number of machines when the request covers every machine the user may access, else None."""
    ids = arguments.get("machine_ids")
    if arguments.get(ALL_AUTHORIZED_MACHINES_KEY) and ids and len(ids) > 1:
        return len(ids)
    return None


def _report_scope(arguments):
    """(scope, machines) from the resolved arguments: one machine, several named machines, or the whole plant."""
    if arguments.get("machine_id"):
        return "Machine-wise", _machine_label(arguments["machine_id"])
    ids = arguments.get("machine_ids")
    if ids and len(ids) == 1:
        return "Machine-wise", _machine_label(ids[0])
    if _all_machines_count(arguments):
        return "Plant-wide", f"All machines ({len(ids)})"
    if ids and arguments.get("machine_family"):
        return "Machine family", f"{arguments['machine_family']} machines ({len(ids)})"
    if ids:
        return "Selected machines", "; ".join(_machine_label(m) for m in ids)
    return "Plant-wide", "All Machines"


def report_metadata(function_name, arguments):
    """
    Return {analysis_type, scope, machines, period, generated_at} - the
    fields shown in the PDF's "Report Details" box and the Excel
    Summary sheet. Built only from `arguments` (already-resolved
    machine/date parameters) and the function-name -> label mapping
    above - nothing new is calculated.
    """
    arguments = arguments or {}
    period = _period_sentence(arguments.get("start_date"), arguments.get("end_date"))

    if function_name == "compare_machine_analytics":
        analysis_type = "Machine Comparison"
        scope = "Comparison"
        machine_ids = arguments.get("machine_ids")
        if _all_machines_count(arguments):
            machines = f"All machines ({len(machine_ids)})"
        elif machine_ids:
            machines = "; ".join(_machine_label(m) for m in machine_ids)
        else:
            machines = "All Machines"
    elif function_name == "multi_analytics_call":
        analysis_type = "Combined Multi-Operation Analysis"
        scope = "Multiple Operations"
        machines = "See individual operations below"
    else:
        analysis_type = _analysis_name(function_name)
        scope, machines = _report_scope(arguments)

    return {
        "analysis_type": analysis_type,
        "scope": scope,
        "machines": machines,
        "period": period,
        "calculation_method": (arguments.get("calculation_method_label")
                               or ("Production screen" if arguments.get("calculation_method") == "production_screen"
                                   else "Reporting/OEE" if arguments.get("calculation_method") == "reporting"
                                   else _CALCULATION_METHOD.get(function_name, "Recorded machine data"))),
        "generated_at": datetime.now().strftime("%d-%b-%Y %H:%M"), "build": _build_label(), "data_source": _data_source_label(),
    }


# How each analysis is calculated, for the report's "Calculation Method" row (instead of "Not applicable").
_CALCULATION_METHOD = {
    "calculate_oee": "OEE: availability × performance × quality",
    "get_oee_analytics": "OEE per machine, plain average over machines",
    "get_machine_downtime": "Downtime: idle + alarm time by recorded reason",
    "get_downtime_analytics": "Downtime per machine: idle + alarm time",
    "get_machine_rejection": "Rejection entries; rate against processed parts",
    "get_rejection_analytics": "Rejection entries per machine; rate against processed parts",
    "get_shift_analytics": "Calculation per configured shift window",
    "compare_machine_analytics": "OEE, downtime, rejection and Production screen values per machine",
    "rank_machines_by_metric": "Values per machine, ranked",
    "get_metric_trend": "Calculation per period",
    "investigate_machine_performance": "Machine states, OEE inputs and recorded downtime reasons",
    "get_machine_alarm_history": "Alarm records",
    "get_alarm_analytics": "Alarm records per machine, all authorized machines",
    "get_machine_setup_time": "Setup time (recorded setup status)",
    "get_production_order_progress": "ERP production tasks",
    "get_production_output": "Recorded production output",
    "get_status_history": "Recorded machine status: time in each state per machine",
    "get_part_wise_oee": "FactoryDB part-wise OEE per shift, program, product and work order",
    "get_operator_wise_oee": "FactoryDB operator-wise OEE per shift, operator and program",
    "get_work_order_production": "FactoryDB Work Order report: production per recorded product and work order",
}

# Report file names: "<analysis>_<machine or scope>_<period>.<ext>" instead of the internal function name.
_FILE_LABEL = {
    "calculate_oee": "OEE", "get_oee_analytics": "Plant-OEE", "get_machine_downtime": "Downtime",
    "get_downtime_analytics": "Plant-Downtime", "get_machine_rejection": "Rejection",
    "get_rejection_analytics": "Plant-Rejection", "compare_machine_analytics": "Comparison",
    "get_production_summary": "Production", "get_plant_production_summary": "Production",
    "get_machine_production_summary": "Production", "get_shift_analytics": "Shift-Analysis",
    "rank_machines_by_metric": "Ranking", "get_metric_trend": "Trend", "get_machine_alarm_history": "Alarms",
    "get_machine_setup_time": "Setup-Time", "investigate_machine_performance": "Performance",
    "get_production_order_progress": "Production-Orders", "get_production_output": "Production-Output",
    "get_current_machine_status": "Machine-Status", "multi_analytics_call": "Analysis",
    "get_data_coverage": "Data-Coverage", "get_alarm_analytics": "Plant-Alarms", "get_plant_setup_time": "Setup-Time",
    "get_status_history": "Status-History",
    "get_part_wise_oee": "Part-OEE", "get_operator_wise_oee": "Operator-OEE",
    "get_work_order_production": "Work-Orders",
}


def _data_source_label():
    from dashboard.data_source import data_source_label
    return data_source_label()


def _simulated_notice(paragraph_cls, style):
    """A notice paragraph under the PDF title while the simulator is the data source, else None."""
    from dashboard.data_source import SIMULATED_NOTICE, is_simulated
    return paragraph_cls(f"<b>{SIMULATED_NOTICE}</b>", style) if is_simulated() else None


def _build_label():
    from dashboard.build_info import build_label
    return build_label()


def report_file_name(response, extension):
    """e.g. OEE_TC-28_2026-11-12.pdf, Plant-Downtime_Plant_2026-10-01_to_2026-10-31.xlsx."""
    import re as _re
    fn = (response or {}).get("function_name") or ""
    args = (response or {}).get("arguments") or {}
    label = _FILE_LABEL.get(fn, "Report")
    if args.get("machine_id"):
        scope = _machine_label(args["machine_id"])
        scope = scope.split(" (")[0] if " (_" in scope else scope           # name only, not "Name (_FACTORY...)"
    elif _all_machines_count(args):
        scope = "Plant"
    elif args.get("machine_family") and args.get("machine_ids"):
        scope = f"{args['machine_family']}-machines"
    elif args.get("machine_ids") and len(args["machine_ids"]) <= 3:
        scope = "-vs-".join(_machine_label(m).split(" (")[0] for m in args["machine_ids"])
    elif args.get("machine_ids"):
        scope = f"{len(args['machine_ids'])}-machines"
    else:
        scope = "Plant"
    start, end = str(args.get("start_date") or "")[:10], str(args.get("end_date") or "")[:10]

    def clean(part):
        return _re.sub(r"[^A-Za-z0-9.-]+", "", part.replace(" ", ""))
    # the period is built from already-safe dates; cleaning it would also strip the "_" of "_to_"
    period = clean(start) if start and (not end or end == start) else (
        f"{clean(start)}_to_{clean(end)}" if start else "")
    name = "_".join([p for p in (clean(label), clean(scope)) if p] + ([period] if period else []))
    return f"{name or 'Report'}.{extension}"


# Unicode dashes/hyphens/spaces the answer wording can contain that the PDF's built-in Helvetica cannot draw
# (printed as "■", e.g. "NOVA■02"), mapped to the plain characters they stand for.
_PDF_CHARACTERS = str.maketrans({"‐": "-", "‑": "-", "‒": "-", "−": "-",
                                 " ": " ", " ": " ", " ": " "})


def report_text(text):
    """Chat answer text for a report: no details marker, no internal reference codes."""
    from llm.answer_builder import strip_internal_codes
    text = (text or "").replace("<!--details-->", "").replace("<!--keep-->", "").translate(_PDF_CHARACTERS)
    return strip_internal_codes(text)


def _pdf_markup(line):
    """One markdown line as reportlab markup: **bold** -> <b>, a leading "- " -> a bullet, everything escaped."""
    import re as _re
    text = _escape(line.strip())
    text = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text).replace("**", "")
    if text.startswith("- "):
        text = "• " + text[2:]
    return text


def _plain_text(text):
    """Markdown-free text for Excel cells."""
    import re as _re
    return _re.sub(r"\*\*(.+?)\*\*", r"\1", text or "").replace("**", "")


def describe_analysis_request(function_name, arguments):
    """
    Reconstruct the final, resolved analysis request as a plain
    sentence - e.g. "Machine-wise OEE analysis for HMC-2
    Machine from 01-Apr-2026 to 30-Apr-2026." This is used INSTEAD OF
    the user's original (possibly incomplete) chat message, per the
    export spec - built purely from the already-resolved `arguments`
    dict, never from raw chat text.
    """
    arguments = arguments or {}
    meta = report_metadata(function_name, arguments)

    if function_name == "compare_machine_analytics":
        machine_ids = arguments.get("machine_ids")
        if _all_machines_count(arguments):
            return f"Compare all {len(machine_ids)} machines from {meta['period']}."
        if machine_ids:
            machine_list = ", ".join(_machine_label(m) for m in machine_ids)
            return f"Compare {machine_list} from {meta['period']}."
        return f"Compare all machines from {meta['period']}."

    if function_name == "multi_analytics_call":
        return (
            "A combined analysis covering several requested operations at once - "
            "see the Combined Operations section below for each one individually."
        )

    name = meta["analysis_type"]
    start, end = str(arguments.get("start_date") or "")[:10], str(arguments.get("end_date") or "")[:10]
    if not start:
        period = ""
    elif start == end or not end:
        period = f" on {meta['period'].split(' to ')[0]}"
    else:
        period = f" from {meta['period']}"
    if meta["scope"] == "Plant-wide":
        count = _all_machines_count(arguments)
        machines = f" ({count} machines)" if count else ""
        return f"{name} for the whole plant{machines}{period}."
    return f"{name} for {meta['machines']}{period}."


# PDF EXPORT



# PARTIAL results whose figures are complete for what was recorded, with a note on coverage only: the period is still
# running, the newest data is a few minutes old, some days have no records, or the production screen covers part of
# the period. They are exported WITH that note at the top (coverage_notes); every other PARTIAL reason - and any
# failed, empty, unauthorized or invalid result - is still refused.
COVERAGE_NOTE_REASONS = frozenset({"PERIOD_IN_PROGRESS", "DATA_STALE", "FRESHNESS_UNDETERMINED",
                                   "HISTORICAL_DATES_WITHOUT_RECORDS", "PRODUCTION_SCREEN_COVERAGE_INCOMPLETE"})
_REFUSED_STATES = {"PARTIAL", "NO_DATA", "UNAVAILABLE", "ERROR", "INVALID_INPUT", "UNAUTHORIZED"}


def _coverage_note_only(result) -> bool:
    return (result.get("state") == "PARTIAL" and result.get("reason_code") in COVERAGE_NOTE_REASONS
            and bool(result.get("data")))


def _complete_or_noted(result) -> bool:
    if _coverage_note_only(result):
        return True
    return not (result.get("status") == "error" or result.get("state") in _REFUSED_STATES)


def coverage_notes(response) -> list:
    """The coverage notes an exported report opens with (one per result that carries one)."""
    raw = response.get("raw_data") or {}
    results = ([c.get("result") or {} for c in raw.get("calls", []) or []]
               if response.get("function_name") == "multi_analytics_call" else [raw])
    notes = []
    for result in results:
        if _coverage_note_only(result) and result.get("message") and result["message"] not in notes:
            notes.append(result["message"])
    return notes


def _require_complete_response(response):
    """Refuse to export partial, failed, or no-data analytics as a complete report (a result that only carries a
    coverage note is exported with that note)."""
    if response.get("error"):
        raise ValueError("Incomplete analytics cannot be exported as a complete report.")
    raw = response.get("raw_data") or {}
    if not _complete_or_noted(raw):
        raise ValueError("Incomplete analytics cannot be exported as a complete report.")
    if response.get("function_name") == "multi_analytics_call":
        for call in raw.get("calls", []) or []:
            if not _complete_or_noted(call.get("result") or {}):
                raise ValueError("Incomplete analytics cannot be exported as a complete report.")


def _with_notes(response, summary_text):
    """The report's answer text, opened by its coverage notes ("Note: the period has not ended; ...")."""
    notes = coverage_notes(response)
    return "\n\n".join([f"Note: {n}" for n in notes] + [summary_text]) if notes else summary_text


def shift_wise_label(arguments):
    """"Shift-wise Downtime", "Shift-wise OEE" - names which measure a shift breakdown shows."""
    from llm import multi_measure
    metric = (arguments or {}).get("metric")
    return f"Shift-wise {multi_measure.label(metric)}" if metric else "Shift-wise Analysis"


def _multi_call_label(function_name, arguments):
    """
    Per-operation label for a combined multi-analytics export section
    (e.g. "OEE Analysis — HMC-2") - same naming convention
    report_metadata()/_FUNCTION_SCOPE already use for a single-function
    report, applied once per call instead of once for the whole export.
    """
    if function_name == "compare_machine_analytics":
        machine_ids = arguments.get("machine_ids")
        if _all_machines_count(arguments):
            machines = f"All machines ({len(machine_ids)})"
        else:
            machines = "; ".join(_machine_label(m) for m in machine_ids) if machine_ids else "All Machines"
        return f"Machine Comparison — {machines}"
    if function_name == "get_shift_analytics":
        return f"{shift_wise_label(arguments)} — " + (_machine_label(arguments["machine_id"])
                                                      if arguments.get("machine_id") else "All Machines")

    result = f"{_analysis_name(function_name)} — {_report_scope(arguments or {})[1]}"
    if function_name in {"get_production_summary", "get_plant_production_summary", "get_machine_production_summary"}:
        method = ("Production screen" if arguments.get("calculation_method") == "production_screen"
                  else "Reporting/OEE" if arguments.get("calculation_method") == "reporting"
                  else "Production method unspecified")
        result += f" — {method}"
    return result


def _multi_call_sections(raw_data):
    """
    Turn a multi_analytics_call response's raw_data["calls"] into
    [{"label", "function_name", "table_df"}, ...] - one entry per
    requested operation, each table built via the EXACT same
    build_detail_table() every single-function export already uses, so
    a combined export can never show different numbers than what the
    dashboard's own per-operation expanders (dashboard/ui.py) show for
    the same message.
    """
    sections = []
    for call in raw_data.get("calls", []) or []:
        call_function = call.get("function", "")
        call_arguments = call.get("arguments", {}) or {}
        call_result = call.get("result", {}) or {}
        sections.append({
            "label": _multi_call_label(call_function, call_arguments),
            "function_name": call_function,
            "table_df": build_detail_table(call_function, call_result),
        })
    return sections


def _generate_multi_pdf_report(raw_data, meta, summary_text, recommendations):
    """
    PDF structure for a combined multi-operation result (section 41-46):
    the same Title/Report Details/Answer+Recommendations sections every
    other export uses, then one "Combined Operations" subsection per
    requested operation - each with its own heading and its own
    build_detail_table() DataFrame (via _multi_call_sections, the exact
    same function dashboard/ui.py's per-operation expanders use), so the
    export can never show different numbers than the dashboard did for
    the same message. Always landscape - a combined report has several
    tables, at least one of which is likely to be wide.
    """
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, HRFlowable, ListFlowable, ListItem,
        Table, TableStyle, KeepTogether, Image as RLImage,
    )

    sections = _multi_call_sections(raw_data)
    calls = raw_data.get("calls", []) or []

    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("H1", parent=styles["Heading1"], textColor=colors.HexColor("#1E3A8A"), spaceAfter=4)
    h2 = ParagraphStyle("H2", parent=styles["Heading2"], textColor=colors.HexColor("#1D4ED8"), spaceBefore=14, spaceAfter=6)
    h3 = ParagraphStyle("H3", parent=styles["Heading3"], textColor=colors.HexColor("#0F766E"), fontSize=11)
    subtitle = ParagraphStyle("Subtitle", parent=styles["Normal"], textColor=colors.HexColor("#64748B"), fontSize=10)
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=10, leading=15)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        topMargin=1.6 * cm, bottomMargin=1.6 * cm,
        leftMargin=1.8 * cm, rightMargin=1.8 * cm,
    )
    story = []

    story.append(Paragraph(product_name(), subtitle))
    story.append(Paragraph("Manufacturing Analytics Report", h1))
    _notice = _simulated_notice(Paragraph, subtitle)
    if _notice is not None:
        story.append(_notice)
    story.append(HRFlowable(width="100%", color=colors.HexColor("#CBD5E1")))
    story.append(Spacer(1, 10))

    story.append(Paragraph("Report Details", h2))
    details_rows = [
        ["Analysis Type", meta["analysis_type"]],
        ["Calculation Method", meta["calculation_method"]],
        ["Scope", meta["scope"]],
        ["Operations Included", str(len(sections))],
        ["Generated Date & Time", meta["generated_at"]], ["Application Build", meta["build"]], ["Data Source", meta["data_source"]],
    ]
    details_table = Table(details_rows, colWidths=[4.5 * cm, 11 * cm])
    details_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#334155")),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
    ]))
    story.append(details_table)
    story.append(HRFlowable(width="100%", color=colors.HexColor("#E2E8F0")))

    story.append(Paragraph("Executive Summary", h2))
    for para in summary_text.split("\n"):
        if para.strip():
            story.append(Paragraph(_pdf_markup(para), body))
            story.append(Spacer(1, 4))
    if recommendations:
        story.append(Spacer(1, 6))
        story.append(Paragraph("Recommendations", h3))
        story.append(ListFlowable(
            [ListItem(Paragraph(_escape(r), body)) for r in recommendations],
            bulletType="bullet",
        ))
    story.append(HRFlowable(width="100%", color=colors.HexColor("#E2E8F0")))

    story.append(Paragraph("Combined Operations", h2))
    if not sections:
        story.append(Paragraph("No operations produced data for this request.", body))
    chart_paths = []
    for index, section in enumerate(sections):
        heading = Paragraph(_escape(section["label"]), h3)
        # each measure: its chart (the same figure as on screen and in a single-measure PDF), then its data below.
        # The heading is always kept on the same page as what follows it - never left alone at the foot of a page.
        call_result = (calls[index].get("result") if index < len(calls) else None) or {}
        chart_path = _export_chart_to_temp_png(section["function_name"], call_result)
        table_df = section["table_df"]
        has_table = table_df is not None and not table_df.empty
        table = _df_to_table(table_df, doc.width) if has_table else None
        if chart_path:
            chart_paths.append(chart_path)
            story.append(KeepTogether([heading, RLImage(chart_path, width=16 * cm, height=9 * cm)]))
            if table is not None:
                story.append(Spacer(1, 6))
                story.append(table)
        elif table is not None:
            story.append(KeepTogether([heading, table]))
        else:
            story.append(KeepTogether([heading, Paragraph("No tabular data available for this operation.", body)]))
        story.append(Spacer(1, 12))

    try:
        doc.build(story)
    finally:
        for path in chart_paths:
            try:
                os.remove(path)
            except OSError:
                pass
    return buf.getvalue()


def generate_pdf_report(response):
    """
    Build the PDF report as bytes, reusing:
      - response["summary"]        -> "Answer" section
      - response["recommendations"]-> "Recommendations" bullets
      - get_chart_figure(...)      -> "Visualization" section (same chart, as PNG)
      - build_detail_table(...)    -> "Underlying Data" section

    build_detail_table() is the EXACT same DataFrame dashboard/ui.py's
    Data Table tab renders via st.dataframe() - the dashboard is the
    single source of truth, so nothing here is a separate/summarized/
    recalculated table.

    Returns None if the chart image can't be rendered (kaleido missing)
    - the PDF is still generated, just without the chart image, so a
    missing optional dependency never blocks the export entirely.
    """
    _require_complete_response(response)
    response = neutral_deep(response)
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
        Image as RLImage, HRFlowable, ListFlowable, ListItem, KeepTogether,
    )

    function_name = response.get("function_name", "")
    raw_data = response.get("raw_data", {})
    arguments = response.get("arguments", {})
    summary_text = _with_notes(response, report_text(response.get("summary", "") or "No summary available."))
    recommendations = response.get("recommendations", [])

    meta = report_metadata(function_name, arguments)
    request_sentence = describe_analysis_request(function_name, arguments)
    # single source of truth: the exact DataFrame the dashboard's Data
    # Table tab already shows - no separate summary/aggregate table.
    table_df = build_detail_table(function_name, raw_data)

    if function_name == "multi_analytics_call":
        return _generate_multi_pdf_report(raw_data, meta, summary_text, recommendations)

    # Wide tables (many columns) need landscape + proportional column
    # widths so nothing gets cut off - decided up front, before the doc
    # is created, since pagesize can't change mid-document.
    num_cols = len(table_df.columns) if table_df is not None else 0
    use_landscape = num_cols > 6
    pagesize = landscape(A4) if use_landscape else A4

    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("H1", parent=styles["Heading1"], textColor=colors.HexColor("#1E3A8A"), spaceAfter=4)
    h2 = ParagraphStyle("H2", parent=styles["Heading2"], textColor=colors.HexColor("#1D4ED8"), spaceBefore=14, spaceAfter=6)
    subtitle = ParagraphStyle("Subtitle", parent=styles["Normal"], textColor=colors.HexColor("#64748B"), fontSize=10)
    body = ParagraphStyle("Body", parent=styles["Normal"], fontSize=10, leading=15)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=pagesize,
        topMargin=1.6 * cm, bottomMargin=1.6 * cm,
        leftMargin=1.8 * cm, rightMargin=1.8 * cm,
    )
    story = []

    # --- Title block ---
    story.append(Paragraph(product_name(), subtitle))
    story.append(Paragraph("Manufacturing Analytics Report", h1))
    _notice = _simulated_notice(Paragraph, subtitle)
    if _notice is not None:
        story.append(_notice)
    story.append(HRFlowable(width="100%", color=colors.HexColor("#CBD5E1")))
    story.append(Spacer(1, 10))

    # --- Report Details ---
    story.append(Paragraph("Report Details", h2))
    details_rows = [
        ["Analysis Type", meta["analysis_type"]],
        ["Scope", meta["scope"]],
        ["Machine(s)", meta["machines"]],
        ["Period", meta["period"]],
        ["Calculation Method", meta["calculation_method"]],
        ["Generated Date & Time", meta["generated_at"]], ["Application Build", meta["build"]], ["Data Source", meta["data_source"]],
    ]
    details_table = Table(details_rows, colWidths=[4.5 * cm, 11 * cm])
    details_table.setStyle(TableStyle([
        ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor("#334155")),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
    ]))
    story.append(details_table)
    story.append(HRFlowable(width="100%", color=colors.HexColor("#E2E8F0")))

    # --- Analysis Request ---
    story.append(Paragraph("Analysis Request", h2))
    story.append(Paragraph(request_sentence, body))
    story.append(HRFlowable(width="100%", color=colors.HexColor("#E2E8F0")))

    # --- Answer (Summary / Key Findings, as already shown in the chat
    # bubble, plus Recommendations) ---
    story.append(Paragraph("Executive Summary", h2))
    for para in summary_text.split("\n"):
        if para.strip():
            story.append(Paragraph(_pdf_markup(para), body))
            story.append(Spacer(1, 4))
    if recommendations:
        story.append(Spacer(1, 6))
        story.append(Paragraph("Recommendations", ParagraphStyle(
            "H3", parent=styles["Heading3"], textColor=colors.HexColor("#0F766E"), fontSize=11,
        )))
        story.append(ListFlowable(
            [ListItem(Paragraph(_escape(r), body)) for r in recommendations],
            bulletType="bullet",
        ))
    story.append(HRFlowable(width="100%", color=colors.HexColor("#E2E8F0")))

    # --- Visualization (exact same chart shown in the dashboard's
    # Visualization tab - built by the very same get_chart_figure() call
    # dashboard/charts.py already uses to draw it there, so nothing is
    # recalculated, restyled, or re-derived; it's the identical figure). ---
    chart_img_path = _export_chart_to_temp_png(function_name, raw_data)
    if chart_img_path:
        # heading and chart on the same page (the heading was left alone at the foot of page 1)
        story.append(KeepTogether([Paragraph("Visualization", h2),
                                   RLImage(chart_img_path, width=16 * cm, height=9 * cm)]))
        story.append(HRFlowable(width="100%", color=colors.HexColor("#E2E8F0")))
    # else: no chart exists for this analysis - the whole Visualization
    # section (heading included) is omitted entirely, per spec.

    # --- Underlying Data (the exact Data Table shown on the dashboard) ---
    story.append(Paragraph("Underlying Data", h2))
    if table_df is not None and not table_df.empty:
        story.append(_df_to_table(table_df, doc.width))
    else:
        story.append(Paragraph("No tabular data available.", body))

    try:
        doc.build(story)
    finally:
        # always clean up the temp PNG, whether the build succeeded or not
        if chart_img_path:
            try:
                os.remove(chart_img_path)
            except OSError:
                pass

    return buf.getvalue()


def _escape(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_log = logging.getLogger("mfgai.reports")
CHART_TIMEOUT_SECONDS = 30


_CHART_WORKER = Path(__file__).with_name("chart_worker.py")


def _write_png(fig, path):
    """Draw the figure in a separate process with a time limit.

    kaleido waits for its helper processes without a limit. In a process of its own, a chart that hangs can be ended
    completely, helpers included, and never holds up another report.
    """
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as errors:        # not a pipe: a helper that holds it open would block us again
        worker = subprocess.Popen([sys.executable, str(_CHART_WORKER), path], stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=errors, **options)
        try:
            worker.communicate(fig.to_json().encode("utf-8"), timeout=CHART_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"The chart was not drawn within {CHART_TIMEOUT_SECONDS} s") from None
        finally:
            _end_with_helpers(worker)
        if worker.returncode:
            errors.seek(0)
            lines = errors.read().decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError(lines[-1][:300] if lines else f"chart process ended with {worker.returncode}")


def _end_with_helpers(worker):
    """End the chart process and every process it started."""
    if os.name == "nt":
        if worker.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(worker.pid)], capture_output=True, timeout=10)
    else:
        try:
            os.killpg(worker.pid, signal.SIGKILL)   # the whole group, also when the worker itself is gone
        except ProcessLookupError:
            pass
    if worker.poll() is None:
        worker.kill()
    worker.wait(10)


def _export_chart_to_temp_png(function_name, raw_data):
    """
    Get the exact same chart figure the dashboard's Visualization tab
    already builds (get_chart_figure() runs the identical, unmodified
    chart-construction code from dashboard/charts.py - no different data,
    no different styling), write it to a temporary PNG file on disk, and
    return that file's path for reportlab to embed. Returns None if this
    analysis has no chart at all, or if rendering to an image fails.

    The caller (generate_pdf_report) is responsible for deleting the
    returned temp file once the PDF has been built.
    """
    fig = get_chart_figure(function_name, raw_data)
    if fig is None:
        return None

    # kaleido's image-export subprocess can occasionally fail to spin up
    # in time on its very first call in a fresh process - one retry is
    # enough to make that transient hiccup invisible, without masking a
    # genuine "kaleido isn't installed at all" failure (which will fail
    # the same way both times and fall through to None below).
    last_error = None
    for _attempt in range(2):
        tmp_path = None
        try:
            tmp = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
            tmp_path = tmp.name
            tmp.close()
            _write_png(fig, tmp_path)
            return tmp_path
        except Exception as e:
            last_error = e
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            if isinstance(e, TimeoutError):
                break                       # do not make the user wait twice

    # both attempts failed (e.g. kaleido unavailable) - treat as "no
    # chart" so the PDF still generates cleanly without it
    _log.error("Chart left out of the PDF report: %s: %s", type(last_error).__name__, last_error)
    return None


def _df_to_table(df, available_width):
    """
    Render a DataFrame as a reportlab Table sized to exactly fit
    `available_width` (the usable page width, already accounting for
    landscape/portrait + margins). Column widths are allocated
    proportionally to each column's longest value (header or data), so
    wide tables spread out sensibly instead of every column getting the
    same width regardless of content. Cell text is wrapped (via
    Paragraph, not plain strings) so long values wrap onto multiple
    lines rather than overflowing or getting clipped.
    """
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Table, TableStyle, Paragraph

    from dashboard.export_tables import clean_export_table
    cell_style = ParagraphStyle("Cell", fontSize=7.5, leading=9.5)
    header_style = ParagraphStyle(
        "CellHeader", parent=cell_style, textColor=colors.white, fontName="Helvetica-Bold",
    )
    note_style = ParagraphStyle("CellNote", parent=cell_style, textColor=colors.HexColor("#475569"),
                                fontName="Helvetica-Oblique")

    # readable columns that fit the page; what does not fit is named in a note row under the table
    df, notes = clean_export_table(df, "pdf")
    columns = list(df.columns)
    str_df = df.apply(lambda column: column.map(lambda value: str(value)))

    # proportional column widths based on the longest value in each
    # column (header included), clamped so no single column can hog the
    # whole row or shrink to unreadable - the clamp is what keeps very
    # uneven tables (e.g. one long "Reasons" column next to short ID
    # columns) still legible after normalizing back to available_width.
    min_w, max_w = 1.6 * cm, 7 * cm
    raw_lengths = [
        max([len(str(col))] + [len(v) for v in str_df[col].values]) if len(str_df) else len(str(col))
        for col in columns
    ]
    total_len = sum(raw_lengths) or 1
    # never narrower than the column's longest single word (measured in the table font, bold for the header),
    # so words are not broken in the middle ("Complete / d"), unless the page cannot hold all of them
    from reportlab.pdfbase.pdfmetrics import stringWidth
    pad = 0.45 * cm
    word_w = []
    for col in columns:
        widest = max([stringWidth(w, "Helvetica-Bold", 7.5) for w in str(col).split()] or [0])
        for value in str_df[col].values:
            widest = max([widest] + [stringWidth(w, "Helvetica", 7.5) for w in str(value).split()])
        word_w.append(min(max_w, widest + pad))
    floor = [max(min_w, w) for w in word_w]
    col_widths = [max(floor[i], min(available_width * (length / total_len), max_w))
                  for i, length in enumerate(raw_lengths)]
    total = sum(col_widths)
    if total > available_width and sum(floor) < available_width:
        # take the excess only from columns wider than their floor, in proportion to their slack
        slack = [w - f for w, f in zip(col_widths, floor)]
        cut = (total - available_width) / (sum(slack) or 1)
        col_widths = [f + s * (1 - cut) for f, s in zip(floor, slack)]
    else:
        # wider than needed (fill the page), or even the floors do not fit: scale everything
        scale = available_width / total
        col_widths = [w * scale for w in col_widths]

    data = [[Paragraph(_escape(c), header_style) for c in columns]]
    for _, row in str_df.iterrows():
        data.append([Paragraph(_escape(v), cell_style) for v in row])
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1E3A8A")),
        ("FONTSIZE", (0, 0), (-1, -1), 7.5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F1F5F9")]),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    if notes:
        data.append([Paragraph(_escape(" ".join(notes)), note_style)] + [""] * (len(columns) - 1))
        style += [("SPAN", (0, len(data) - 1), (-1, len(data) - 1)),
                  ("BACKGROUND", (0, len(data) - 1), (-1, len(data) - 1), colors.HexColor("#F8FAFC"))]

    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.setStyle(TableStyle(style))
    return table


# EXCEL EXPORT

def _generate_multi_excel_report(raw_data, meta, summary_text, recommendations):
    """
    Excel structure for a combined multi-operation result:
      Sheet 1 "Summary"  -> Report Details, Answer, Recommendations
      Sheet 2 "Combined Operations" -> one _write_df() block per
        requested operation, stacked top to bottom, each built from the
        exact same build_detail_table() DataFrame dashboard/ui.py's
        per-operation expanders already show for this message (see
        _multi_call_sections) - never a separate/recalculated table.
    """
    from openpyxl import Workbook

    sections = _multi_call_sections(raw_data)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    section_font = Font(bold=True, size=12, color="1D4ED8")
    wrap = Alignment(wrap_text=True, vertical="top")

    wb = Workbook()

    ws = wb.active
    ws.title = "Summary"
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 80

    row = 1
    ws.cell(row=row, column=1, value=product_name()).font = Font(italic=True, color="64748B")
    row += 1
    ws.cell(row=row, column=1, value="Manufacturing Analytics Report").font = Font(bold=True, size=14, color="1E3A8A")
    row += 2

    ws.cell(row=row, column=1, value="Report Details").font = section_font
    row += 1
    for label, value in [
        ("Analysis Type", meta["analysis_type"]),
        ("Calculation Method", meta["calculation_method"]),
        ("Scope", meta["scope"]),
        ("Operations Included", str(len(sections))),
        ("Generated Date & Time", meta["generated_at"]), ("Application Build", meta["build"]), ("Data Source", meta["data_source"]),
    ]:
        ws.cell(row=row, column=1, value=label).font = Font(bold=True)
        ws.cell(row=row, column=2, value=value)
        row += 1
    row += 1

    ws.cell(row=row, column=1, value="Executive Summary").font = section_font
    row += 1
    ws.cell(row=row, column=1, value=_plain_text(summary_text)).alignment = wrap
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
    ws.row_dimensions[row].height = 60
    row += 2

    if recommendations:
        ws.cell(row=row, column=1, value="Recommendations").font = section_font
        row += 1
        for rec in recommendations:
            ws.cell(row=row, column=1, value=f"- {rec}").alignment = wrap
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
            row += 1

    ws2 = wb.create_sheet("Combined Operations")
    row2 = 1
    if not sections:
        ws2.cell(row=row2, column=1, value="No operations produced data for this request.")
    for section in sections:
        row2 = _write_df(ws2, section["table_df"], row2, section["label"], header_font, header_fill)
        row2 += 1  # blank row between operations

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def generate_excel_report(response):
    """
    Build the Excel workbook as bytes:
      Sheet 1 "Summary"        -> Report Details, Analysis Request, Answer, Recommendations
      Sheet 2 "Underlying Data"-> the exact same DataFrame the dashboard's
                                   Data Table tab renders (build_detail_table) -
                                   same columns, same rows, same column order,
                                   same values. No separate/summarized table.
    """
    _require_complete_response(response)
    response = neutral_deep(response)
    from openpyxl import Workbook

    function_name = response.get("function_name", "")
    raw_data = response.get("raw_data", {})
    arguments = response.get("arguments", {})
    summary_text = _with_notes(response, report_text(response.get("summary", "") or "No summary available."))
    recommendations = response.get("recommendations", [])

    meta = report_metadata(function_name, arguments)
    request_sentence = describe_analysis_request(function_name, arguments)
    table_df = build_detail_table(function_name, raw_data)

    if function_name == "multi_analytics_call":
        return _generate_multi_excel_report(raw_data, meta, summary_text, recommendations)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    section_font = Font(bold=True, size=12, color="1D4ED8")
    wrap = Alignment(wrap_text=True, vertical="top")

    wb = Workbook()

    # --- Sheet 1: Summary ---
    ws = wb.active
    ws.title = "Summary"
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 80

    row = 1
    ws.cell(row=row, column=1, value=product_name()).font = Font(italic=True, color="64748B")
    row += 1
    ws.cell(row=row, column=1, value="Manufacturing Analytics Report").font = Font(bold=True, size=14, color="1E3A8A")
    row += 2

    ws.cell(row=row, column=1, value="Report Details").font = section_font
    row += 1
    for label, value in [
        ("Analysis Type", meta["analysis_type"]),
        ("Scope", meta["scope"]),
        ("Machine(s)", meta["machines"]),
        ("Period", meta["period"]),
        ("Calculation Method", meta["calculation_method"]),
        ("Generated Date & Time", meta["generated_at"]), ("Application Build", meta["build"]), ("Data Source", meta["data_source"]),
    ]:
        ws.cell(row=row, column=1, value=label).font = Font(bold=True)
        ws.cell(row=row, column=2, value=value)
        row += 1
    row += 1

    ws.cell(row=row, column=1, value="Analysis Request").font = section_font
    row += 1
    ws.cell(row=row, column=1, value=request_sentence).alignment = wrap
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
    row += 2


    ws.cell(row=row, column=1, value="Executive Summary").font = section_font
    row += 1
    ws.cell(row=row, column=1, value=_plain_text(summary_text)).alignment = wrap
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
    ws.row_dimensions[row].height = 120
    row += 2

    if recommendations:
        ws.cell(row=row, column=1, value="Recommendations").font = section_font
        row += 1
        for rec in recommendations:
            ws.cell(row=row, column=1, value=f"- {rec}")
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=2)
            row += 1

    # --- Sheet 2: Underlying Data (exact dashboard Data Table) ---
    ws2 = wb.create_sheet("Underlying Data")
    _write_df(ws2, table_df, 1, "Underlying Data", header_font, header_fill)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _write_df(ws, df, start_row, title, header_font, header_fill):
    """
    Write a DataFrame into a worksheet starting at start_row, with a bold
    title row above it. Column widths are auto-sized to the longest value
    actually in each column (header included), and any cell whose text is
    long enough to need it gets wrap_text enabled - so every column stays
    fully visible without the caller having to guess widths up front.
    Returns the next free row.
    """
    from openpyxl.utils import get_column_letter
    from dashboard.export_tables import clean_export_table

    ws.cell(row=start_row, column=1, value=title).font = Font(bold=True, size=12, color="1D4ED8")
    header_row = start_row + 1
    df, _ = clean_export_table(df, "excel")         # every row and useful column, readable headers and values
    if start_row == 1 and df is not None and not df.empty:
        ws.freeze_panes = ws.cell(row=header_row + 1, column=1)        # the header stays visible while scrolling

    if df is None or df.empty:
        ws.cell(row=header_row, column=1, value="No data available.")
        return header_row + 1

    wrap_cell = Alignment(wrap_text=True, vertical="top")
    WRAP_THRESHOLD = 25   # characters - beyond this, wrap instead of just widening forever
    MAX_COL_WIDTH = 45

    col_max_len = []
    for col_idx, col_name in enumerate(df.columns, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=col_name)
        cell.font = header_font
        cell.fill = header_fill
        col_max_len.append(len(str(col_name)))

    for r_offset, (_, row_data) in enumerate(df.iterrows(), start=1):
        for col_idx, value in enumerate(row_data, start=1):
            cell = ws.cell(row=header_row + r_offset, column=col_idx, value=value)
            text_len = len(str(value))
            col_max_len[col_idx - 1] = max(col_max_len[col_idx - 1], text_len)
            if text_len > WRAP_THRESHOLD:
                cell.alignment = wrap_cell
            if isinstance(value, float):
                # Excel drops trailing zeros by default (91.0 -> "91"),
                # which would make a value that matches the browser
                # DataFrame numerically look different visually. Match the
                # exact decimal places already in the DataFrame's own
                # value (e.g. round(x, 2) upstream -> "0.00") so Excel
                # shows the same digits as the browser, not just the same
                # number.
                decimals = len(str(value).split(".")[-1]) if "." in str(value) else 0
                cell.number_format = "0." + ("0" * decimals) if decimals else "0"

    for col_idx, max_len in enumerate(col_max_len, start=1):
        width = min(max(10, max_len + 2), MAX_COL_WIDTH)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    return header_row + len(df) + 1
