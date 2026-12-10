from datetime import datetime
from html import escape
from dashboard.presentation import brand, page_heading

import pandas as pd
import streamlit as st

from constants import SCOPE_ANALYSIS_TYPES, scope_options
from dashboard.charts import (
    render_chart, get_chart_figure, show_chart,
    build_detail_table, render_kpis, render_erp_tasks,
)
from dashboard.reports import generate_pdf_report, generate_excel_report
from llm.machine_resolver import get_resolver
from llm.assistant import REQUIRED_PARAMS, ALL_DECLARED_PARAMS, MACHINE_PARAMS, DATE_PARAMS


# "VIEW COMPLETE DATASET" — auto-expand detection
# Purely a UI convenience: if the user's own wording already asked for
# daily/day-wise/detailed data, the "View Complete Dataset" expander
# opens by itself instead of making them click twice. This is plain
# keyword matching on the user's own chat text - it does not touch
# intent detection, function selection, or any llm/ file, and it never
# changes WHICH data is shown, only whether the expander starts open.
_DAILY_VIEW_KEYWORDS = (
    "daily report", "day-wise", "day wise", "detailed record",
    "detailed data", "complete dataset", "every day", "each day",
    "day by day",
)


def _wants_daily_view(user_text: str) -> bool:
    text = (user_text or "").lower()
    return any(kw in text for kw in _DAILY_VIEW_KEYWORDS)


# FUNCTION CLASSIFICATION

SINGLE_MACHINE_FUNCTIONS = {
    "calculate_oee",
    "get_machine_downtime",
    "get_machine_rejection",
    "get_machine_production_summary",
    "get_shift_analytics",
    "get_machine_setup_time",          # machine-wise setup time (the plant-wide one is get_plant_setup_time)
}
# every machine-wise analysis of the machine-wise / plant-wide choice needs the machine picker (alarm history had
# none, so "which machine?" was asked with nothing to choose from)
SINGLE_MACHINE_FUNCTIONS |= {entry["machine_function"] for entry in SCOPE_ANALYSIS_TYPES.values()}

COMPARE_FUNCTIONS = {
    "compare_machine_analytics",
}

PLANT_FUNCTIONS = {
    "get_oee_analytics",
    "get_downtime_analytics",
    "get_rejection_analytics",
    "get_production_summary",
    "get_plant_production_summary",
}

# Maps selection_type to (machine-wise function, plant-wide function, label).
# Derived from constants.SCOPE_ANALYSIS_TYPES — the single source of truth
# shared with llm/assistant.py and llm/ambiguity.py — instead of being a
# separately hand-maintained dict. Previously this map only had 4 entries
# while llm/assistant.py could produce another selection_type, so the
# dashboard would ask "machine-wise or plant-wide?" and then find nothing
# here to build buttons from, rendering neither buttons nor a text fallback. Now that
# both sides read from the same dict, that kind of drift can't happen.
AMBIGUOUS_FUNCTION_MAP = {
    selection_type: {
        "machine": entry["machine_function"],
        "plant": entry["plant_function"],
        "options": [entry["machine_option"], entry["plant_option"]],
    }
    for selection_type, entry in SCOPE_ANALYSIS_TYPES.items()
}


# DATABASE STATUS

def check_db_status():
    """Health of the FactoryDB PostgreSQL data source: dict(ok, category, message, live_status_mode).
    Never contains connection details. (The separate PostgreSQL application store only holds MFGAI-owned data.)"""
    from backend.manufacturing_source import source_status
    return source_status()


def _label_machines(arguments, resolver=None, display=False):
    """
    Return a human-readable machine label for `arguments`, covering a
    single machine_id, a compare_machine_analytics machine_ids list (any
    count), or plant-wide/"compare all" (machine_ids explicitly None or
    absent alongside a plant-wide function) - never assuming a fixed
    one or two-machine shape. display=True uses "Name (ID)" (matches
    the previous single-machine session-state format); display=False
    uses the bare name (matches the previous analysis-label format).
    """
    resolver = resolver or get_resolver()
    name_fn = resolver.get_display_name if display else resolver.get_name

    machine_id = arguments.get("machine_id")
    if machine_id:
        return name_fn(machine_id)

    machine_ids = arguments.get("machine_ids")
    if machine_ids:
        if len(machine_ids) > 3:
            return f"{len(machine_ids)} machines"     # a plant-wide list would fill the sidebar
        return ", ".join(name_fn(m) for m in machine_ids)

    return None


def choice_summary(arguments, label=None, resolver=None):
    """What the reader picked in a refine panel, as one line: "Last 7 Days · 37 machines · 2026-11-16 → 2026-11-22".
    Shown as their reply in the chat the moment the run starts (dashboard/app.py: _start_pending_run), so the click
    is visibly taken."""
    arguments = arguments or {}
    parts = [label] if label else []
    try:
        machines = _label_machines(arguments, resolver)
    except Exception:
        machines = None
    if not machines and arguments.get("all_authorized_machines"):
        machines = "all machines"
    if machines:
        parts.append(machines)
    start, end = arguments.get("start_date"), arguments.get("end_date")
    if start and end:
        parts.append(str(start) if str(start) == str(end) else f"{start} → {end}")
    return " · ".join(str(p) for p in parts if p) or "Run analysis"


def period_label(arguments):
    """The period button the dates came from ("Last 7 Days"), or None when they were set another way."""
    chosen = st.session_state.get("param_period_label")
    if chosen and (str(arguments.get("start_date")), str(arguments.get("end_date"))) == (chosen[1], chosen[2]):
        return chosen[0]
    return None


# Display name of every analysis - shown in the sidebar and used by the PDF/Excel exports (dashboard/reports.py).
ANALYSIS_LABELS = {
        "calculate_oee":                          "OEE Analysis",
        "get_oee_analytics":                      "Plant OEE",
        "get_machine_downtime":                   "Machine Downtime",
        "get_downtime_analytics":                 "Plant Downtime",
        "get_machine_rejection":                  "Machine Rejection",
        "get_rejection_analytics":                "Plant Rejection",
        "compare_machine_analytics":              "Machine Comparison",
        "get_production_summary":                 "Production Summary",
        "get_machine_production_summary":         "Machine Production",
        "get_shift_analytics":                    "Shift-wise Analysis",
        "rank_machines_by_metric":                "Machine Ranking",
        "get_current_machine_status":             "Machine Status",
        "get_status_history":                     "Status History",
        "get_production_order_progress":          "Production Orders & Tasks",
        "get_production_output":                  "Production Output Records",
        "get_machine_alarm_history":              "Alarm History",
        "get_machine_setup_time":                 "Setup Time",
        "investigate_machine_performance":        "Performance Investigation",
        "get_plant_production_summary":           "Plant Production",
        "get_metric_trend":                       "Trend",
        "get_alarm_analytics":                    "Plant Alarm History",
        "get_plant_setup_time":                   "Plant Setup Time",
        "get_data_coverage":                      "Recorded Data Coverage",
        "get_part_wise_oee":                      "Part-wise OEE",
        "get_operator_wise_oee":                  "Operator-wise OEE",
        "get_work_order_production":              "Work Order Production",
}


def analysis_label(function_name, arguments):
    # an analysis without an entry above still never shows its internal name ("get_part_wise_oee")
    label = ANALYSIS_LABELS.get(function_name) or (
        str(function_name or "Analysis").removeprefix("get_").replace("_", " ").strip().capitalize() or "Analysis")
    if function_name == "multi_analytics_call":
        # several measures answered together (llm/assistant.py): "Production & Downtime — HMC-2"
        label = " & ".join(dict.fromkeys((arguments or {}).get("measures") or [])) or "Combined Analysis"
        if (arguments or {}).get("machine_names"):          # several machines (shift-wise per machine)
            return f"{label} — {', '.join(arguments['machine_names'])}"
    if function_name == "get_shift_analytics":
        from dashboard.reports import shift_wise_label
        label = shift_wise_label(arguments)
        if not (arguments or {}).get("machine_id"):
            return f"{label} — All Machines"
    machines = _label_machines(arguments)
    if machines:
        label += f" — {machines}"
    return label


def add_recent_analysis(label):
    recent = st.session_state.recent_analyses
    if label not in recent:
        recent.insert(0, label)
    st.session_state.recent_analyses = recent[:5]


def update_session(response):
    fn   = response.get("function_name", "")
    args = response.get("arguments", {})

    # configured machine names only; internal FactoryDB machine IDs are not shown in the session panel
    machines = _label_machines(args)
    if machines:
        st.session_state.session_machine = machines

    if args.get("start_date") and args.get("end_date"):
        st.session_state.session_date_range = (
            f"{args['start_date']} → {args['end_date']}"
        )

    label = analysis_label(fn, args)
    st.session_state.session_last_analysis = label
    add_recent_analysis(label)


def render_analysis_type_selector(pending_state, on_cancel=None):
    """
    Show radio buttons for ambiguous analysis types.
    Returns (chosen_function_name | None, cancelled: bool).

    This function is defensive by design: the assistant must never ask the
    user to choose between options and then leave them with nothing
    selectable on screen. Two safeguards enforce that:

    1. If the expected function mapping for this selection_type is
       missing (e.g. the backend introduces a new selection_type that
       hasn't been wired up here yet), we still show the choices as plain
       text plus a Cancel button, instead of silently rendering nothing.
    2. If the interactive radio widget itself fails to render for any
       reason, we catch it and fall back to the same plain-text listing.

    A per-clarification-instance nonce (carried on pending_state) is used
    in the widget key instead of keying purely off selection_type, so a
    leftover choice from an earlier "downtime" (etc.) clarification
    earlier in the conversation can never be silently reused for a new
    one of the same type.
    """
    selection_type = pending_state.get("selection_type", "")
    nonce = pending_state.get("_nonce", "")
    mapping = AMBIGUOUS_FUNCTION_MAP.get(selection_type)

    # generic fallback labels, used only if selection_type is somehow
    # unrecognized - keeps the user informed instead of facing a dead end
    machine_label, plant_label = scope_options(selection_type)
    ui_disabled = st.session_state.get("is_processing", False)
    key = f"{selection_type or 'unknown'}_{nonce}"      # per clarification instance: never reused by a later one

    def cancel_button():
        # the choices come first; Cancel is the last thing offered
        if st.button("Cancel", key=f"cancel_type_{key}", type="tertiary", disabled=ui_disabled):
            if on_cancel:
                on_cancel()
            return True
        return False

    if not mapping:
        st.markdown(
            "Please reply with either:\n"
            f"- {machine_label}\n"
            f"- {plant_label}"
        )
        return None, cancel_button()

    options = mapping["options"]
    # plain buttons (they act on click), not radio buttons that look like a form to fill in
    machine_col, plant_col, cancel_col = st.columns([3, 3, 1.4])
    with machine_col:
        machine_clicked = st.button(options[0], key=f"scope_machine_{key}", width="stretch", disabled=ui_disabled)
    with plant_col:
        plant_clicked = st.button(options[1], key=f"scope_plant_{key}", width="stretch", disabled=ui_disabled)
    with cancel_col:
        cancelled = cancel_button()
    if cancelled:
        return None, True
    if machine_clicked:          # machine-wise option is always first
        return mapping["machine"], False
    if plant_clicked:            # plant-wide option is always second
        return mapping["plant"], False
    return None, False


def _render_machine_selectors(function_name, arguments, machines, ui_disabled, single=False, key_name=None):
    """Render the machine picker(s) required for this function, if any, mutating arguments in place. ``single``
    asks for one machine whatever the function (a question that named an ambiguous machine)."""
    name_to_id = {m["machine_name"]: m["machine_id"] for m in machines}
    machine_names = [m["machine_name"] for m in machines]

    if single or function_name in SINGLE_MACHINE_FUNCTIONS:
        if not arguments.get("machine_id"):
            chosen_name = st.selectbox(
                "Machine",
                machine_names,
                index=None,
                placeholder="Select a machine…",
                key=f"sel_machine_{key_name or function_name}",
                disabled=ui_disabled,
            )
            if chosen_name:
                arguments["machine_id"] = name_to_id.get(chosen_name, chosen_name)

    elif function_name in COMPARE_FUNCTIONS:
        # machine_ids is a dynamic list (2, 3, 5, ... or every machine
        # plant-wide) - a multiselect, not a fixed pair of dropdowns, so
        # it can never silently cap a comparison at two machines.
        existing_ids = arguments.get("machine_ids") or []
        id_to_name = {m["machine_id"]: m["machine_name"] for m in machines}
        default_names = [id_to_name[mid] for mid in existing_ids if mid in id_to_name]

        compare_all = st.checkbox(
            "Compare all machines",
            key=f"sel_compare_all_{function_name}",
            value=arguments.get("machine_ids") is None and "machine_ids" in arguments,
            disabled=ui_disabled,
        )
        if compare_all:
            arguments["machine_ids"] = None
        else:
            chosen_names = st.multiselect(
                "Machines to compare",
                machine_names,
                default=default_names,
                placeholder="Select 2 or more machines…",
                key=f"sel_machines_{function_name}",
                disabled=ui_disabled,
            )
            arguments["machine_ids"] = [name_to_id.get(n, n) for n in chosen_names] if chosen_names else []

    # plant functions get no machine selector at all
    return arguments


def _render_date_range_controls(function_name, arguments, db_range, ui_disabled):
    """
    Render the "Complete Range" / "Custom Range" date controls when dates
    aren't already set. Reads/writes session_state date fields as a side
    effect; does not return anything since the caller re-reads
    session_state right after calling this.
    """
    already_has_dates = arguments.get("start_date") and arguments.get("end_date")
    if already_has_dates:
        return

    st.markdown("### Choose the reporting period")

    # One click picks the period AND runs the waiting question (no need to repeat it). Dates are production days on
    # the FactoryDB database clock; "Complete Dataset" is the recorded history range.
    from datetime import timedelta
    try:
        from llm.assistant import _application_reference_date
        today = _application_reference_date()
    except Exception:
        from datetime import date as _date
        today = _date.today()
    presets = [
        ("Today", today, today),
        ("Yesterday", today - timedelta(days=1), today - timedelta(days=1)),
        ("Last 7 Days", today - timedelta(days=6), today),
        ("Last 30 Days", today - timedelta(days=29), today),
    ]
    cols = st.columns(6)
    for col, (label, start, end) in zip(cols, presets):
        with col:
            if st.button(label, width="stretch", key=f"btn_preset_{label}_{function_name}", disabled=ui_disabled):
                st.session_state.param_start_date = start.isoformat()
                st.session_state.param_end_date = end.isoformat()
                st.session_state.param_period_label = (label, start.isoformat(), end.isoformat())
                st.session_state.show_custom_dates = False
                st.session_state.auto_run_period = True
                st.rerun()
    with cols[4]:
        if st.button("Custom Range", width="stretch", key=f"btn_custom_{function_name}", disabled=ui_disabled):
            st.session_state.show_custom_dates = True
            st.rerun()
    with cols[5]:
        if st.button(
            "Complete Dataset",
            width="stretch",
            key=f"btn_complete_{function_name}",
            disabled=ui_disabled,
        ):
            st.session_state.param_start_date  = db_range["min_date"]
            st.session_state.param_end_date    = db_range["max_date"]
            st.session_state.param_period_label = ("Complete Dataset", str(db_range["min_date"]),
                                                   str(db_range["max_date"]))
            st.session_state.show_custom_dates = False
            st.session_state.auto_run_period = True
            st.rerun()

    if st.session_state.show_custom_dates:
        c1, c2 = st.columns(2)
        with c1:
            start_input = st.date_input(
                "Start Date",
                value=None,
                key=f"start_{function_name}",
                disabled=ui_disabled,
            )
        with c2:
            end_input = st.date_input(
                "End Date",
                value=None,
                key=f"end_{function_name}",
                disabled=ui_disabled,
            )

        if st.button(
            "Apply Date Range",
            key=f"apply_{function_name}",
            disabled=ui_disabled,
        ):
            if start_input is None or end_input is None:
                st.error("Select both a start date and an end date.")
            elif start_input > end_input:
                st.error("Start date cannot be greater than end date.")
            else:
                st.session_state.param_start_date  = start_input.isoformat()
                st.session_state.param_end_date    = end_input.isoformat()
                st.session_state.show_custom_dates = False
                st.session_state.auto_run_period = True
                st.rerun()


def _validate_run_params(function_name, arguments):
    """
    Validate parameters when the "Run Analysis" button is clicked.
    Returns (same_machine_error: bool, missing: list[str]).
    """
    missing = []

    if function_name in SINGLE_MACHINE_FUNCTIONS and not arguments.get("machine_id"):
        missing.append("machine")

    if function_name in COMPARE_FUNCTIONS:
        machine_ids = arguments.get("machine_ids")
        # None means "compare all machines" (the checkbox path) - always
        # valid; otherwise at least two distinct machines must be picked.
        if machine_ids is not None:
            if len(machine_ids) < 2:
                missing.append("at least 2 machines")
            elif len(set(machine_ids)) < len(machine_ids):
                return True, missing

    # a period is required only where the analysis takes one (current status takes none)
    takes_period = "start_date" in ALL_DECLARED_PARAMS.get(function_name, ["start_date"])
    if takes_period and (not arguments.get("start_date") or not arguments.get("end_date")):
        missing.append("date range")

    return False, missing


def render_param_collector(pending_state, machines, db_range, on_cancel=None):
    with st.container(key="parameter_panel"):
        st.caption("REFINE YOUR ANALYSIS")
        return _render_param_collector(pending_state, machines, db_range, on_cancel)


def _render_param_collector(pending_state, machines, db_range, on_cancel=None):
    """
    Render only the controls the current function requires.

    Single-machine  → machine_id + dates
    Comparison      → machine_ids (2+, or "compare all machines") + dates
    Plant           → dates only

    The Run Analysis button stays hidden until all required parameters
    are filled and valid.
    """
    arguments     = dict(pending_state.get("arguments", {}))
    function_name = pending_state.get("function", "")
    # the question named a machine that matches several ("status of TC"): ask for the machine even where the
    # analysis does not otherwise need one (current status)
    awaiting_machine = bool(pending_state.get("awaiting_machine")) and not arguments.get("machine_id")

    ui_disabled = st.session_state.get("is_processing", False)

    if awaiting_machine and function_name not in SINGLE_MACHINE_FUNCTIONS:
        arguments = _render_machine_selectors("__awaiting_machine__", arguments, machines, ui_disabled,
                                              single=True, key_name=function_name)
    else:
        arguments = _render_machine_selectors(function_name, arguments, machines, ui_disabled)

    # a period is asked for only where the analysis takes one (never for current status)
    if "start_date" in ALL_DECLARED_PARAMS.get(function_name, []):
        _render_date_range_controls(function_name, arguments, db_range, ui_disabled)

    if st.session_state.param_start_date:
        arguments["start_date"] = st.session_state.param_start_date
    if st.session_state.param_end_date:
        arguments["end_date"] = st.session_state.param_end_date

    if arguments.get("start_date") and arguments.get("end_date"):
        st.success(f"📅 {arguments['start_date']} → {arguments['end_date']}")

    st.divider()

    # Run Analysis only shows once every required param is filled (and,
    # for comparisons, once at least two distinct machines are selected
    # or "compare all machines" is checked - machine_ids isn't in
    # REQUIRED_PARAMS, since it's legitimately optional at the schema
    # level, so its completeness has to be checked separately here).
    required = list(REQUIRED_PARAMS.get(function_name, []))
    if (function_name in SINGLE_MACHINE_FUNCTIONS or awaiting_machine) and "machine_id" not in required:
        required.append("machine_id")      # machine-wise setup time: Run waits for the machine, never runs plant-wide
    all_params_filled = all(bool(arguments.get(p)) for p in required)
    same_machine_conflict = False
    if function_name in COMPARE_FUNCTIONS:
        machine_ids = arguments.get("machine_ids")
        if machine_ids is not None:
            all_params_filled = all_params_filled and len(machine_ids) >= 2
            same_machine_conflict = len(set(machine_ids)) < len(machine_ids)
    all_params_filled = all_params_filled and not same_machine_conflict

    run = False
    if all_params_filled and st.session_state.get("auto_run_period") and not ui_disabled:
        # the period was just chosen with one click: run the waiting question with it right away
        st.session_state.auto_run_period = False
        same_machine_error, missing = _validate_run_params(function_name, arguments)
        if not same_machine_error and not missing:
            return arguments, True, False
    st.session_state.auto_run_period = False
    if all_params_filled:
        # Tooltip while an analysis is already running: the button itself
        # stays disabled (that's what actually blocks the click - see the
        # guard below and in app.py), but disabled native <button> elements
        # don't reliably fire :hover/mouseover in every browser, so hanging
        # a CSS tooltip off the button itself can silently fail to show.
        # Hanging it off the surrounding container instead (a plain,
        # non-disabled div) makes hover detection reliable while leaving
        # the button's own visual state completely untouched.
        if ui_disabled:
            st.markdown(
                """
                <style>
                .st-key-run_analysis_wrapper { position: relative; }
                .st-key-run_analysis_wrapper:hover::after {
                    content: "Analysis already in progress. Please wait until the current analysis completes.";
                    position: absolute;
                    bottom: 100%;
                    left: 50%;
                    transform: translateX(-50%);
                    margin-bottom: 8px;
                    background: rgba(15, 23, 42, 0.95);
                    color: #ffffff;
                    padding: 6px 12px;
                    border-radius: 8px;
                    font-size: 0.78rem;
                    white-space: nowrap;
                    z-index: 1000;
                    pointer-events: none;
                    box-shadow: 0 4px 12px rgba(0,0,0,0.3);
                }
                </style>
                """,
                unsafe_allow_html=True,
            )
        with st.container(key="run_analysis_wrapper"):
            run = st.button(
                "Run Analysis",
                width="stretch",
                key=f"run_{function_name}",
                disabled=ui_disabled,
            )

    # the choices come first; Cancel is the last thing offered
    if st.button("Cancel", key=f"cancel_param_{function_name}", type="tertiary", disabled=ui_disabled):
        if on_cancel:
            on_cancel()
        return arguments, False, True

    if run and not ui_disabled:
        same_machine_error, missing = _validate_run_params(function_name, arguments)

        if same_machine_error:
            st.error(
                "You selected the same machine more than once for this comparison. "
                "Please choose different machines."
            )
            # Clear the conflicting selection so the next rerun shows the
            # picker again instead of leaving the user stuck on a Run
            # button that will only ever fail with the same error.
            arguments["machine_ids"] = []
            return arguments, False, False

        if missing:
            st.error(f"Please provide: {', '.join(missing)} before running.")
            return arguments, False, False

        return arguments, True, False

    return arguments, False, False


def _export_available(response):
    """Exports are offered for complete results only (partial / no-data results are refused by the exporters)."""
    from dashboard.reports import _require_complete_response
    try:
        _require_complete_response(response)
        return True
    except Exception:
        return False


def _download_buttons(response, msg_key, prefix="export"):
    """One click per format: each button builds its file only when clicked (no format dialog, no second click)."""
    from dashboard.reports import report_file_name
    pdf_col, xlsx_col = st.columns(2)
    pdf_col.download_button(
        "⬇ PDF report", data=lambda: generate_pdf_report(response),
        file_name=report_file_name(response, "pdf"), mime="application/pdf",
        key=f"{prefix}_pdf_{msg_key}", width="stretch", on_click="ignore",
    )
    xlsx_col.download_button(
        "⬇ Excel workbook", data=lambda: generate_excel_report(response),
        file_name=report_file_name(response, "xlsx"),
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"{prefix}_xlsx_{msg_key}", width="stretch", on_click="ignore",
    )


def _render_export_button(response, msg_key):
    if not _export_available(response):
        return
    st.markdown("<div style='margin-top:10px;'></div>", unsafe_allow_html=True)
    left, mid, right = st.columns([1, 2, 1])
    with mid:
        _download_buttons(response, msg_key)


def _report_was_requested(user_text):
    """Recognize an explicit request for a downloadable report."""
    text = (user_text or "").casefold()
    return any(term in text for term in ("report", "pdf", "excel", ".xlsx", "workbook"))


def _render_requested_report(response, msg_key):
    """The user asked for a report: both formats offered at once, one click each."""
    if not _export_available(response):
        st.error("The report could not be generated completely. Please retry or narrow the requested analysis.")
        return
    _download_buttons(response, msg_key, prefix="requested")


# Charts whose renderer has its own controls (granularity radio) are drawn by render_chart(), not from the cache.
_INTERACTIVE_CHARTS = {"get_machine_production_summary"}


def _chart_cache():
    try:
        return st.session_state.setdefault("_chart_cache", {})
    except Exception:                        # outside a Streamlit session (tests, exports)
        return {}


def _built(function_name, raw_data):
    """(figure or None, table or None) for one stored answer, built once and reused on every later rerun - a chat
    history used to rebuild every answer's figure twice per rerun. Keyed by the stored result object, which lives
    unchanged in session_state for the whole conversation."""
    cache = _chart_cache()
    key = (id(raw_data), function_name)
    hit = cache.get(key)
    if hit is not None and hit[0] is raw_data:
        return hit[1], hit[2]
    fig = get_chart_figure(function_name, raw_data)
    table_df = build_detail_table(function_name, raw_data)
    if table_df is not None and table_df.empty:
        table_df = None
    cache[key] = (raw_data, fig, table_df)
    return fig, table_df


def _chart_and_table(function_name, raw_data):
    """(has a chart, the detail table or None) - what the results section would actually contain."""
    fig, table_df = _built(function_name, raw_data)
    return fig is not None, table_df


def _draw_chart(function_name, raw_data, key_prefix):
    if function_name in _INTERACTIVE_CHARTS:
        render_chart(function_name, raw_data, key_prefix=key_prefix)
        return
    fig, _ = _built(function_name, raw_data)
    show_chart(fig, f"chart_{key_prefix}_{function_name}")


def _results_available(function_name, raw_data):
    has_chart, table_df = _chart_and_table(function_name, raw_data)
    return has_chart or table_df is not None


def _render_chart_and_table(function_name, raw_data, key_prefix):
    """Chart and table when both exist (tabs), the one that exists on its own, or nothing at all - never an empty
    "No chart available" placeholder."""
    has_chart, table_df = _chart_and_table(function_name, raw_data)
    if table_df is not None:
        from dashboard.export_tables import durations_as_hms
        table_df = durations_as_hms(table_df)               # durations as FactoryDB shows them (hh:mm:ss)
    if has_chart and table_df is not None:
        viz_tab, table_tab = st.tabs(["Visualization", "Data table"])
        with viz_tab:
            _draw_chart(function_name, raw_data, key_prefix)
        with table_tab:
            st.dataframe(table_df, width="stretch", hide_index=True)
    elif has_chart:
        _draw_chart(function_name, raw_data, key_prefix)
    elif table_df is not None:
        st.dataframe(table_df, width="stretch", hide_index=True)


def render_analysis_result(response, elapsed=0, show_follow_ups: bool = True, msg_key=0, user_text: str = ""):
    """
    Render order: Charts → Recommendations. The AI-generated
    summary itself is already rendered above this (by the chat message
    loop in app.py) - this only adds the visual extras. No metadata card
    is shown, so the summary is followed immediately by charts/recs with
    no gap.
    Called only from the chat history loop, never inline.

    msg_key: a value unique to this chat message (e.g. its index in the
    history), used to namespace widget keys so several answers in the same
    session don't collide.

    elapsed and show_follow_ups are kept for API compatibility but have no
    effect - the analysis metadata card and follow-up action buttons were
    both removed from the UI.
    """
    function_name   = response.get("function_name", "")
    raw_data        = response.get("raw_data", {})
    summary         = response.get("summary", "")
    recommendations = response.get("recommendations", [])
    arguments       = response.get("arguments", {})

    if response.get("error"):
        if summary:
            st.error(summary)
        return

    state = str(raw_data.get("state") or "").upper()
    status = str(raw_data.get("status") or "").casefold()
    # The answer text already states its coverage limitation once; do not repeat it as a banner.
    limitations_shown = bool((raw_data.get("presentation") or {}).get("limitations_in_summary"))
    if state == "PARTIAL" and limitations_shown:
        pass
    elif state == "PARTIAL":
        # Legacy envelopes use status="error" for every non-SUCCESS state.
        # PARTIAL still carries valid available data, so label it and render
        # its table/chart below. Report exporters independently reject it.
        st.warning(raw_data.get("message") or "The result is partial; available data follows.")
    elif state == "NO_DATA" or status == "no_data":
        st.info(raw_data.get("message") or "No matching records were found. This is different from zero production.")
        return
    elif status == "error" or state in {"UNAVAILABLE", "ERROR", "FAILED", "INVALID_INPUT", "UNAUTHORIZED"}:
        st.error(raw_data.get("message") or "The analysis could not be completed.")
        return

    # headline numbers of the result (same data as the answer, chart and table)
    render_kpis(function_name, raw_data, (arguments or {}).get("requested_metric"))

    if function_name == "multi_analytics_call":
        # Section 45: one combined answer covering several operations at
        # once (e.g. "downtime, OEE and comparison of HMC-2 and TC-28") -
        # the combined text summary is already rendered above this by
        # the chat loop; this adds a per-operation data table underneath,
        # reusing build_detail_table exactly as the single-analysis path
        # does, just once per call instead of once for the whole message.
        calls = raw_data.get("calls", [])
        if calls:
            st.markdown("### Analysis Results")
            for call in calls:
                call_function = call.get("function", "")
                call_result = call.get("result", {})
                label = analysis_label(call_function, call.get("arguments", {}))
                with st.expander(label, expanded=False):
                    render_kpis(call_function, call_result)
                    _render_chart_and_table(call_function, call_result, f"multi_{msg_key}_{calls.index(call)}")
        # Same export path every other analysis type uses -
        # dashboard/reports.py now has a dedicated multi-operation
        # branch (_generate_multi_pdf_report/_generate_multi_excel_report)
        # that reuses build_detail_table() per call, same as the
        # expanders above, so the export can never drift from what's
        # shown on screen.
        (_render_requested_report(response, msg_key) if _report_was_requested(user_text)
         else _render_export_button(response, msg_key))
    else:
        # only show the "Analysis Results" section when there is actual data
        # to show, and skip it entirely for a single-metric OEE request
        # (Issue 2) - a plain textual answer is sufficient there, same as
        # the reply. This is the same gating the old "Charts" section used;
        # it now gates the Visualization/Data Table tabs together instead.
        is_single_metric_oee = (
            function_name in ("calculate_oee", "get_oee_analytics")
            and bool(arguments.get("requested_metric"))
        )
        if raw_data.get("data") and is_single_metric_oee:
            # a single-value answer keeps its short text-only layout, but its PDF / Excel export is still offered
            (_render_requested_report(response, msg_key) if _report_was_requested(user_text)
             else _render_export_button(response, msg_key))
        elif raw_data.get("data") and not is_single_metric_oee:
            if function_name == "get_production_order_progress":
                st.markdown("### Analysis Results")
                render_erp_tasks(raw_data, key_prefix=f"erp_{msg_key}")
                _render_export_button(response, msg_key)
            else:
                # the export never depends on a chart or table being drawn: every answer with data offers it
                if _results_available(function_name, raw_data):
                    st.markdown("### Analysis Results")
                    _render_chart_and_table(function_name, raw_data, str(msg_key))
                (_render_requested_report(response, msg_key) if _report_was_requested(user_text)
                 else _render_export_button(response, msg_key))

    if recommendations:
        st.markdown("### Recommendations")
        for rec in recommendations:
            st.markdown(
                f'<span class="rec-pill">{escape(str(rec))}</span>',
                unsafe_allow_html=True,
            )


def render_sidebar(ollama_status, db_range, disabled: bool = False):
    """
    Render the sidebar.

    Parameters
    ----------
    disabled : bool
        When True (processing is active) all interactive controls in the
        sidebar are disabled so the user cannot trigger new actions.
    """
    with st.sidebar:
        with st.expander("Connections", expanded=False):
            _db = check_db_status()
            if _db["ok"]:
                st.success("Manufacturing Database Connected")
            else:
                st.error(f"Manufacturing Database Unavailable ({_db['category']})")
                st.caption(_db["message"])
            st.caption("Ollama: checking…" if ollama_status is None
                       else "Ollama running" if ollama_status else "Ollama offline")
        with st.expander("Conversation context", expanded=False):
            st.write("Machine:", st.session_state.session_machine or "Not selected")
            st.write("Period:", st.session_state.session_date_range or "Not selected")
            st.write("Last analysis:", st.session_state.session_last_analysis or "None yet")
            st.caption(f"Available history: {db_range['min_date']} → {db_range['max_date']}")
        if st.session_state.recent_analyses:
            st.markdown('<div class="nav-pills-label">Recent analyses</div>', unsafe_allow_html=True)
            for item in st.session_state.recent_analyses:
                st.caption(item)
        st.divider()
        if st.button("Clear conversation", icon=":material/delete_outline:", width="stretch", disabled=disabled):
            st.session_state.messages              = []
            st.session_state.pending_state         = None
            st.session_state.recent_analyses       = []
            st.session_state.session_machine       = None
            st.session_state.session_date_range    = None
            st.session_state.session_last_analysis = None
            st.session_state.param_start_date      = None
            st.session_state.param_end_date        = None
            st.session_state.show_custom_dates     = False
            st.rerun()


# VIEW NAVIGATION — Chat / Machine Status / Admin Console
# A single st.session_state["active_view"] key drives which of the three
# top-level views dashboard/app.py's main() renders; nothing here decides
# WHAT any view shows, only which one is currently selected. Kept as a
# small, explicit set of views (never taken from arbitrary user input)
# rather than free-form routing.

_NAV_VIEWS = [
    ("chat", "AI Assistant", False),
    ("machine_status", "Machine Status", False),
    ("admin_console", "Admin Console", True),  # admin-only
]


def render_nav(user, disabled: bool = False):
    """
    Sidebar view switcher, rendered above render_sidebar()'s system
    status. "Admin Console" only appears in the list at all for an
    admin user - an Operator never sees the button, let alone a
    disabled/greyed-out one (see section 2 of the master fix: Operator
    must not see this control, not just be blocked from using it). This
    is a UI convenience only, exactly like every other role check in
    this file - the actual authorization boundary lives in
    backend/authorization.py and is enforced again, independently, by
    each page's own render function below.
    """
    is_admin = bool(user and user.get("role") == "admin")

    with st.sidebar:
        brand()
        st.markdown('<div class="nav-pills-label">Workspace</div>', unsafe_allow_html=True)
        visible_views = [v for v in _NAV_VIEWS if not v[2] or is_admin]
        active = st.session_state.get("active_view", "chat")
        for i, (view_key, label, _admin_only) in enumerate(visible_views):
            with st.container():
                is_active = active == view_key
                if st.button(
                    label,
                    key=f"nav_{view_key}",
                    icon={"chat": ":material/chat_bubble_outline:", "machine_status": ":material/precision_manufacturing:", "admin_console": ":material/admin_panel_settings:"}[view_key],
                    width="stretch",
                    disabled=disabled,
                    type="primary" if is_active else "secondary",
                ):
                    st.session_state["active_view"] = view_key
                    st.rerun()
        st.divider()


# MACHINE STATUS

_STATE_KEY = {"WORKING": "running", "IDLE": "idle", "ALARM": "off", "OFFLINE": "off", "UNKNOWN": "unknown"}
_STATE_ICON = {"WORKING": "🟢", "IDLE": "🟡", "ALARM": "🔴", "OFFLINE": "⚫", "UNKNOWN": "⚪"}


def render_machine_status_page(user, machines, disabled: bool = False):
    """
    Machine Status page: a card per machine this user is authorized for (`machines` is already filtered by
    the caller via backend/authorization.get_authorized_machines).

    Status comes from the configured provider (MFGAI_LIVE_STATUS = database | disabled):
    * database data is shown as the current state only when it is fresh, otherwise the reason is shown;
    * with no provider the page says current status is unavailable.
    Nothing is defaulted to "Running".
    """
    from backend.machine_status import get_all_machine_statuses
    from factory_data.results import Status

    page_heading("WORKSPACE / OPERATIONS", "Machine Status", "A clear view of your authorized machine fleet.")
    if not machines:
        st.info("No machines are currently authorized for your account. Ask an administrator for access.")
        return

    filters = {"All states": None, "Working": "WORKING", "Idle": "IDLE", "Alarm": "ALARM", "Offline": "OFFLINE",
               "Unknown": "UNKNOWN"}
    toolbar = st.columns([3, 2, 1])
    with toolbar[0]:
        search = st.text_input("Search machines", placeholder="Machine name", key="fleet_search", disabled=disabled)
    with toolbar[1]:
        selected = filters[st.selectbox("State", list(filters), key="fleet_filter", disabled=disabled)]
    with toolbar[2]:
        st.button("Refresh", icon=":material/refresh:", key="fleet_refresh", disabled=disabled, width="stretch")
    statuses = get_all_machine_statuses([m["machine_id"] for m in machines])
    st.caption(f"Updated at {datetime.now().strftime('%H:%M:%S')} · use Refresh for a newer snapshot.")

    def confirmed_state(result):
        """WORKING / IDLE / ALARM / OFFLINE when confirmed as current, otherwise UNKNOWN (one bucket)."""
        state = (result.data or {}).get("state") if result.status == Status.SUCCESS else None
        return state if state in ("WORKING", "IDLE", "ALARM", "OFFLINE") else "UNKNOWN"
    counts = {}
    for result in statuses.values():
        state = confirmed_state(result)
        counts[state] = counts.get(state, 0) + 1
    metrics = [("Authorized machines", len(machines)), ("Working", counts.get("WORKING", 0)),
               ("Idle", counts.get("IDLE", 0)), ("Alarm", counts.get("ALARM", 0)),
               ("Offline", counts.get("OFFLINE", 0)), ("Unknown", counts.get("UNKNOWN", 0))]
    for col, (label, value) in zip(st.columns(len(metrics)), metrics):
        col.metric(label, value)
    visible = [m for m in machines if (not search or search.casefold() in
               (str(m["machine_id"]) + " " + m["machine_name"]).casefold()) and
               (selected is None or confirmed_state(statuses[m["machine_id"]]) == selected)]
    st.caption(f"Showing {len(visible)} of {len(machines)} authorized machines")
    if not visible:
        st.info("No machines match your filters.")
        return
    cols = st.columns(3)
    for i, machine in enumerate(visible):
        machine_id = machine["machine_id"]
        res = statuses[machine_id]
        label = confirmed_state(res)
        key = _STATE_KEY.get(label, "unknown")
        with cols[i % 3]:
            st.markdown(
                f'<div class="machine-status-card card-status-{key}">'
                f'<div class="machine-name">{escape(machine["machine_name"])}</div>'
                f'<div class="status-badge status-{key}"><span class="status-dot"></span>{escape(label)}</div></div>',
                unsafe_allow_html=True,
            )
            if label == "UNKNOWN" and res.status != Status.SUCCESS:
                st.caption(res.message or res.status.value)
            elif res.data:
                with st.expander("Machine details"):
                    details = _machine_details(res.data)
                    if details:
                        # a static table shows every row (a scrollable grid cut it off after a few rows)
                        st.table(pd.DataFrame(details).set_index("Field"))
                    else:
                        st.caption("No additional details were returned by the source.")


def _machine_details(data):
    """Detail rows that apply to the machine's current state: the downtime reason only while idle, the alarm code
    only while in alarm (FactoryDB keeps the last values, e.g. "No Load(M8)" / -1, on a working machine)."""
    state = data.get("state")
    rows = [("Group", data.get("group")), ("Program", data.get("program")),
            ("In this state for", data.get("status_duration"))]
    if state == "IDLE":
        rows.append(("Downtime reason", data.get("downtime_name")))
    if state == "ALARM" and str(data.get("alarm_code")) not in ("None", "", "-1", "NA"):
        rows.append(("Alarm code", data.get("alarm_code")))
    rows.append(("Progress", _part_progress(data.get("current_part_count"), data.get("target_part_count"))))
    if state == "WORKING":
        # cutting values from the same FactoryDB dashboard row; only meaningful while the machine is working
        row = data.get("dashboard_row") or {}
        speed = _number(row.get("spindlespeed"))
        rows.append(("Spindle speed", None if speed is None else f"{speed:,.0f} RPM"))
        feed = _number(row.get("actualfeedrate"))
        rows.append(("Feed rate", None if feed is None else f"{feed:,.0f}"))
        for label, key in (("Spindle override", "spindleoverride"), ("Feed override", "feedoverride")):
            pct = _number(row.get(key))
            if pct is not None and pct != 100:          # 100% is normal; show only when the operator changed it
                rows.append((label, f"{pct:g}%"))
    last = data.get("last_history_timestamp") or data.get("last_update")
    if last:
        rows.append(("Last updated", str(last)[:19].replace("T", " ")))
    return [{"Field": k, "Value": str(v)} for k, v in rows if v not in (None, "")]


def _number(value):
    """A dashboard-row value as a number; None when missing or not numeric (e.g. 'NA')."""
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _part_progress(current, target):
    """'16 / 105 (15%)'; just the recorded count when no target is set; None when nothing was recorded."""
    cur, tgt = _number(current), _number(target)
    if cur is None:
        return None
    if not tgt or tgt <= 0:
        return f"{cur:,.0f} parts"
    return f"{cur:,.0f} / {tgt:,.0f} ({cur / tgt * 100:.0f}%)"


# ADMIN CONSOLE

def render_admin_console(user, all_machines):
    """
    Admin-only informational page for FactoryDB-managed account access. Renders
    an access-denied notice rather than the console for a non-admin who
    somehow lands on this view (e.g. a stale active_view left over from
    before a role change) - it never silently falls back to the chat
    view, so the absence of the requested content is always visible.
    """
    from dashboard.auth_ui import render_machine_access_management

    is_admin = bool(user and user.get("role") == "admin")

    st.markdown(
        """
        <div class="admin-console-banner">
            <h3>Admin Console</h3>
            <p>User types and machine permissions are managed in the plant system.</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if not is_admin:
        st.error("You don't have access to the Admin Console.")
        return

    with st.container(border=True):
        render_machine_access_management(all_machines)
