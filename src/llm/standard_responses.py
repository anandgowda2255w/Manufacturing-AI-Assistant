"""The standard response shapes: errors, non-analytics replies, "which period / which machine" questions and
the prompt-size limits for backend data."""
from __future__ import annotations

from llm.pipeline_log import _FUNCTION_METRIC
from llm.pipeline_log import _pipeline_set
from llm.pipeline_log import _print_ai_pipeline
from llm.prompt_data import _compact_scalar
from llm.prompt_data import _humanize_key
from llm.prompt_data import _resolve_machine_display
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

_SUMMARY_MAX_ROWS = 5

# Per-function allowlist of the ONLY fields that matter for the LLM
# response (see the doc's own OEE/Production/Downtime/Maintenance
# examples). Everything else the backend computes (raw runtime minutes,
# target counts, redundant totals, echoed date range, etc.) is real and
# correct, but doesn't change what the LLM needs to say - dropping it here
# is a prompt-size optimization only, the backend result itself (used for
# charts/tables elsewhere) is untouched. A key not present on a given
# record is simply skipped, so machine-level and plant-level variants of
# the same analysis can safely share one entry below.
_PROMPT_FIELD_ALLOWLIST = {
    "calculate_oee": {"machine_id", "oee", "availability", "performance", "quality"},
    "get_oee_analytics": {"oee", "availability", "performance", "quality"},
    "get_downtime_analytics": {"machine_id", "machine_name", "downtime_minutes", "reasons"},
    "get_machine_downtime": {"machine_id", "total_downtime_minutes", "downtime_by_reason", "alerts"},
    "get_rejection_analytics": {"machine_id", "machine_name", "rejection_count", "production_count", "rejection_rate"},
    "get_machine_rejection": {"machine_id", "total_production", "total_rejection", "total_good", "rejection_rate", "daily_data"},
    "compare_machine_analytics": {"machine_id", "production", "downtime", "rejection", "availability", "performance", "quality", "oee"},
    "get_production_summary": {
        "total_production", "total_rejection", "total_good", "total_downtime",
        "overall_rejection_rate", "machines", "shift_totals",
        # fields inside each "machines" record:
        "machine_id", "machine_name", "production", "rejection", "good_units", "total_production",
        "downtime_minutes", "rejection_rate", "utilization",
        "date", "shift", "shift_id", "start", "end", "state", "covered_days", "missing_days",
    },
    "get_machine_production_summary": {
        "machine_id", "total_production", "total_rejection", "total_good",
        "total_downtime", "rejection_rate", "daily_data", "shift_totals", "date",
        "shift", "shift_id", "start", "end", "state", "production", "machine_name",
        "covered_days", "missing_days",
    },
    # ERP results remain task rows: FactoryDB source does not establish how to
    # roll planned quantities up across repeated operations or imported rows.
    "get_production_order_progress": {
        "tasks", "task_count", "retrieved_task_count", "unique_order_count_in_returned_rows",
        "displayed_task_count", "total_matching_lower_bound", "total_matching_task_count",
        "task_context_count", "task_total_count", "task_context_truncated",
        "imported_header_rows_excluded",
        "aggregation_note", "order", "input_row_id", "material_code", "machine_id", "work_centre",
        "work_centre_name", "operation_sequence", "operation_text", "material_description", "planned_date", "new_rework_raw",
        "status", "status_code", "planned_quantity", "produced_quantity",
        "task_rejected_quantity", "exported", "start", "finish", "issues", "truncated",
    },
}


def _prune_fields(record, keep):
    return {k: v for k, v in record.items() if k in keep}


def _trim_for_llm_context(data, function_name=None):
    """
    Shrink the backend result before it goes into an LLM prompt:
      1. cap any list-shaped data at _SUMMARY_MAX_ROWS rows (top-level
         lists, and list-valued fields inside a dict)
      2. drop every field not in that function's _PROMPT_FIELD_ALLOWLIST
         (when known) - raw counts, echoed date ranges, and other fields
         the narrative doesn't need never reach the prompt at all.
    Keeps the single prompt built in generate_response() small (faster to
    process) without losing anything needed for an accurate answer.
    """
    keep = _PROMPT_FIELD_ALLOWLIST.get(function_name)

    def _prune(record):
        return _prune_fields(record, keep) if (keep and isinstance(record, dict)) else record

    if isinstance(data, list):
        return [_prune(r) for r in data[:_SUMMARY_MAX_ROWS]]

    if isinstance(data, dict):
        trimmed = {}
        for key, value in data.items():
            if keep and key not in keep:
                continue
            if isinstance(value, list):
                capped = value[:_SUMMARY_MAX_ROWS]
                trimmed[key] = [_prune(r) for r in capped]
                if function_name == "get_production_order_progress" and key == "tasks":
                    trimmed["task_context_count"] = len(capped)
                    trimmed["task_total_count"] = data.get("task_count", len(value))
                    trimmed["task_context_truncated"] = len(value) > len(capped) or bool(data.get("truncated"))
            else:
                trimmed[key] = value
        return trimmed

    return data


def _error_response(message, arguments=None, pending_state=None):
    """
    Build the standard "⚠️ <message>" error response shape shared by every
    validation failure path in process_query (invalid dates, invalid
    machine, invalid date range, etc). Extracted purely to avoid repeating
    the same 11-key dict literal at every call site.
    """
    _pipeline_set(
        resolved_parameters=dict(arguments or {}),
        validation_result=None,
        errors=message,
    )
    _print_ai_pipeline()
    return {
        "intent": "manufacturing",
        "reply": f"⚠️ {message}",
        "needs_params": False,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": pending_state,
        "arguments": arguments or {},
        "recommendations": [],
        "follow_ups": [],
        "error": True,
    }


def _non_manufacturing_response(intent, reply):
    """
    Build the standard response shape for turns that never reach a backend
    function: conversational replies, gibberish, incomplete, and
    out-of-scope queries.
    """
    _pipeline_set(intent=intent, function_name=None, resolved_parameters={}, missing_parameters=[])
    _print_ai_pipeline()
    return {
        "intent": intent,
        "reply": reply,
        "needs_params": False,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": None,
        "arguments": {},
        "recommendations": [],
        "follow_ups": [],
        "error": False,
    }

def _period_comparison_response(cmp):
    """Deterministic two-period comparison built from the two stored backend results (no recalculation)."""
    machine = _resolve_machine_display(cmp["machine_id"]) if cmp.get("machine_id") else "the selected scope"
    p1, p2 = cmp["period_1"], cmp["period_2"]
    lines = [f"Period comparison - {machine}",
             f"Period 1: {p1['start_date']} to {p1['end_date']}; Period 2: {p2['start_date']} to {p2['end_date']}"]
    for row in cmp["rows"]:
        key = row["metric"]
        diff = row["difference"]
        sign = "+" if diff > 0 else ""
        lines.append(f"- {_humanize_key(key)}: {_compact_scalar(key, row['period_1'])} -> "
                     f"{_compact_scalar(key, row['period_2'])} (change {sign}{diff})")
    if any(state not in ("SUCCESS", "") for state in cmp.get("states") or []):
        lines.append("At least one period has partial coverage; uncovered time is not counted as zero.")
    lines.append("Both values come from the two previous results in this conversation; nothing was recalculated.")
    return {"intent": "manufacturing", "reply": "\n".join(lines), "needs_params": False, "needs_machine": False,
            "needs_dates": False, "missing_machine_params": [], "pending_state": None,
            "function_name": None, "raw_data": {"state": "SUCCESS", "data": cmp}, "summary": "",
            "recommendations": [], "follow_ups": [], "error": False, "arguments": {}}


def _check_same_machine(function_name, arguments):
    """
    Return an error response if compare_machine_analytics' machine_ids
    contains a duplicate machine (comparing a machine against itself) -
    generalized from the old two-slot "machine1 == machine2" check to
    work for any number of machines (2, 3, 5, ...).
    """
    if function_name == "compare_machine_analytics":
        machine_ids = arguments.get("machine_ids")
        if machine_ids:
            upper = [str(m).upper() for m in machine_ids]
            if len(set(upper)) < len(upper):
                _pipeline_set(
                    function_name=function_name,
                    resolved_parameters=dict(arguments),
                    missing_parameters=["machine_ids"],
                    validation_result="Duplicate machine selected in comparison inputs",
                )
                _print_ai_pipeline()
                return {
                    "intent": "manufacturing",
                    "reply": (
                        "You selected the same machine more than once for this comparison. "
                        "Please choose different machines."
                    ),
                    "needs_params": True,
                    "needs_machine": True,
                    "needs_dates": False,
                    "missing_machine_params": ["machine_ids"],
                    "pending_state": None,
                    "arguments": arguments,
                    "recommendations": [],
                    "follow_ups": [],
                    "error": False,
                }
    return None


def _needs_params_response(function_name, arguments, missing_machine, missing_dates, override_reply=None):
    """Build a response indicating which UI controls to show."""
    needs_machine = len(missing_machine) > 0
    needs_dates = len(missing_dates) > 0

    if override_reply:
        msg = override_reply
    else:
        parts = []
        if needs_machine:
            if "machine_id" in missing_machine:
                parts.append("Which machine would you like to analyze?")
            else:
                parts.append("Please provide Machine ID or Machine Name.")
        if needs_dates:
            if "start_date" in missing_dates and "end_date" in missing_dates:
                parts.append("Which reporting period should I use? Choose one below.")
            elif "start_date" in missing_dates:
                parts.append("Please provide Start Date.")
            elif "end_date" in missing_dates:
                parts.append("Please provide End Date.")
        msg = " ".join(parts) if parts else "Please provide the missing information."

    _pipeline_set(
        function_name=function_name,
        resolved_parameters=dict(arguments),
        missing_parameters=_core().get_missing_params(function_name, arguments),
        validation_result="Missing required parameters",
    )
    _print_ai_pipeline()
    return {
        "intent": "manufacturing",
        "reply": msg,
        "needs_params": True,
        "needs_machine": needs_machine,
        "needs_dates": needs_dates,
        "missing_machine_params": missing_machine,
        "pending_state": {"function": function_name, "arguments": arguments,
                          **({"awaiting_machine": True} if needs_machine else {})},
        "arguments": arguments,
        "recommendations": [],
        "follow_ups": [],
        "error": False
    }


# Human-readable label for the "multiple machines named for a
# single-machine operation" clarification message (section 6 of the
# master fix) - built from the same FUNCTION_SCHEMAS "metric" field
# _FUNCTION_METRIC already uses, so it never needs its own function
# lookup table.
_METRIC_DISPLAY_LABEL = {
    "oee": "OEE",
    "downtime": "downtime",
    "rejection": "rejection rate",
    "production": "production",
}


def _needs_machine_choice_response(function_name, machine_ids, arguments):
    """
    Section 6: the user named a metric for 2+ machines at once, for a
    function that only accepts a single machine_id, with no explicit
    request to compare them. Ask whether they want the metric one
    machine at a time, or a comparison of all the machines they named -
    never guess either answer. The chosen machine(s) come back on the
    next turn via the ordinary pending_state resume flow (see
    _handle_pending_state_query's "multi_machine_choice" handling).
    """
    from llm.answer_builder import and_list
    metric_label = _METRIC_DISPLAY_LABEL.get(_FUNCTION_METRIC.get(function_name), "that")
    names = [_core()._machine_name_only(m) for m in machine_ids]           # configured names, never internal IDs
    machine_list = and_list(names) if len(names) <= 5 else f"{len(names)} machines"
    msg = (
        f"You mentioned {machine_list if len(names) > 5 else 'multiple machines, ' + machine_list}. "
        f"Would you like to calculate {metric_label} for one machine at a time, or compare them?"
        if len(machine_ids) != 2 else
        f"You mentioned two machines, {names[0]} and {names[1]}. "
        f"Would you like to calculate {metric_label} for one machine at a time, or compare both machines?"
    )
    pending_state = {
        "multi_machine_choice": True,
        "function": function_name,
        "machine_ids": machine_ids,
        "arguments": dict(arguments),
    }
    _pipeline_set(
        function_name=function_name,
        resolved_parameters=dict(arguments),
        missing_parameters=["machine_id"],
        validation_result="Multiple machines named for a single-machine operation",
    )
    _print_ai_pipeline()
    return {
        "intent": "manufacturing",
        "reply": msg,
        "needs_params": True,
        "needs_machine": True,
        "needs_dates": False,
        "missing_machine_params": ["machine_id"],
        "pending_state": pending_state,
        "arguments": arguments,
        "recommendations": [],
        "follow_ups": [],
        "error": False,
    }
