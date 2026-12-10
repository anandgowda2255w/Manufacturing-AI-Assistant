"""Answers after an analysis ran: the question-aware deterministic answer, its conversational wording, and the
single response model call for single and multi-operation results."""
from __future__ import annotations

import logging
import re
from llm.date_params import _PRODUCTION_FUNCTIONS
from llm.llm_handler import RESPONSE_OPTIONS
from llm.pipeline_log import _log_backend_field_count
from llm.pipeline_log import _pipeline_set
from llm.pipeline_log import _stage
from llm.prompt_data import _compact_data_for_prompt
from llm.prompt_data import _comparison_answer
from llm.prompt_data import _deterministic_data_answer
from llm.prompt_data import _downtime_answer
from llm.prompt_data import _investigation_answer
from llm.prompt_data import _resolve_machine_display
from llm.prompt_data import _ungrounded_reply_numbers
from llm.ranking_reply import generate_ranking_response
from llm.reply_text import _ROOT_CAUSE_UNKNOWN_REPLY
from llm.reply_text import _finalize_complete_summary
from llm.reply_text import _parse_combined_reply
from llm.reply_text import _sanitize_summary
from llm.reply_text import _why_query_missing_root_cause
from llm.response_prompt import _ANALYSIS_FACTUAL_RULE
from llm.response_prompt import _NATURAL_TONE_RULE
from llm.response_prompt import _NO_JARGON_RULE
from llm.response_prompt import _RECOMMENDATION_SECTION_RULE
from llm.response_prompt import _build_response_prompt
from llm.response_prompt import _detect_query_intent
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

def _machine_name_only(machine_id):
    """Configured FactoryDB machine name for prose (the internal ID only when no name is known)."""
    if not machine_id:
        return "the machine"
    try:
        return _core().get_resolver().get_name(str(machine_id)) or str(machine_id)
    except Exception:
        return str(machine_id)


def _question_aware_answer(function_name, arguments, raw_data, data, user_query):
    """Deterministic, question-specific answer (llm/answer_builder.py) for the functions it covers, or None.

    Marks ``raw_data["presentation"]`` so the UI renders the coverage limitation once (inside the answer) instead
    of repeating the backend message as a separate banner."""
    from llm import answer_builder as ab
    q = user_query or ""
    text = None
    skip_wording = False
    try:
        if function_name == "calculate_oee" and isinstance(data, dict):
            mid = data.get("machine_id") or arguments.get("machine_id")
            name = data.get("machine_name") or _core()._machine_name_only(mid)
            display = _resolve_machine_display(mid) if mid else None
            if display and str(display).casefold() != str(mid).casefold():
                name = display                             # the name (ID only when two machines share it)
            text = ab.oee_answer(data, raw_data, q, name, arguments.get("requested_metric") or _core()._asked_utilization(q))
        elif function_name == "get_current_machine_status" and not arguments.get("only_alarms"):
            rows = data if isinstance(data, list) else ([data] if data else [])
            mode = raw_data.get("filter") if isinstance(raw_data, dict) else None
            if mode in ("stopped", "running", "states") and all(isinstance(r, dict) for r in rows):
                text = ab.status_filter_answer(rows, _core()._machine_name_only, mode, raw_data.get("checked_count"),
                                               raw_data.get("states"))
                # exact counts and groups: a conversational rewrite must not merge or re-count them
                skip_wording = True
            elif rows and all(isinstance(r, dict) for r in rows) and re.search(
                    r"\b(why|reasons?|causes?|what\s+happened)\b", q, re.I):
                text = ab.status_reason_answer(rows, _core()._machine_name_only)     # "why are they in alarm or offline?"
                skip_wording = True
            elif rows and all(isinstance(r, dict) for r in rows):
                text = ab.status_answer(rows, _core()._machine_name_only)
                skip_wording = len(rows) > 1
        elif function_name == "get_status_history" and isinstance(data, dict) and data.get("machines"):
            text = ab.status_history_answer(data, q, arguments.get("machine_family"))
            skip_wording = True          # exact durations and shares: a conversational rewrite must not alter them
        elif function_name == "compare_machine_analytics" and isinstance(data, list) and data:
            text = ab.comparison_answer(data, raw_data, q, _core()._machine_name_only, arguments)
            if isinstance(raw_data, dict):
                raw_data.setdefault("presentation", {})["compare_metrics"] = ab.compare_metrics(q)
        elif function_name == "get_machine_downtime" and isinstance(data, dict) and "total_downtime_minutes" in data:
            if not data.get("machine_name"):
                data = dict(data, machine_name=_core()._machine_name_only(data.get("machine_id")))
            text = ab.downtime_answer(data, raw_data, q, _core()._machine_name_only)
        elif function_name == "get_production_order_progress" and isinstance(data, dict) and data.get("tasks"):
            text = ab.erp_tasks_answer(data, raw_data, q, _core()._machine_name_only)
        elif function_name == "get_alarm_analytics" and isinstance(data, dict) and "machines" in data:
            text = ab.plant_alarm_answer(data, q, _core()._machine_name_only)
        elif (function_name == "get_downtime_analytics" and isinstance(data, dict) and "machines" in data and not re.search(r"\b(shifts?|overnight|daytime|night)\b", q, re.I)):
            text = ab.plant_downtime_answer(data, raw_data, q, arguments.get("start_date"), arguments.get("end_date"))
        elif function_name == "get_machine_rejection" and isinstance(data, dict) and "total_rejection" in data:
            mid = data.get("machine_id") or arguments.get("machine_id")
            name = _core()._machine_name_only(mid)
            display = _resolve_machine_display(mid) if mid else None
            if display and str(display).casefold() != str(mid).casefold():
                name = display
            text = ab.machine_rejection_answer(data, raw_data, q, name)
        elif function_name == "get_oee_analytics" and isinstance(data, dict) and data.get("scope") == "plant":
            text = ab.plant_oee_answer(data, raw_data, q, _core()._machine_name_only, arguments.get("requested_metric"))
        elif (function_name == "get_rejection_analytics" and isinstance(data, list) and data
              and all(isinstance(r, dict) and "rejection_count" in r for r in data)):
            text = ab.plant_rejection_answer(data, raw_data, q, _core()._machine_name_only,
                                             arguments.get("start_date"), arguments.get("end_date"))
        elif function_name == "get_data_coverage" and isinstance(data, dict) and data.get("machines"):
            text = ab.coverage_answer(data, q)
        elif function_name == "get_metric_trend" and isinstance(data, dict) and data.get("machines"):
            text = ab.trend_answer(data, raw_data, q)
        elif function_name in ("get_part_wise_oee", "get_operator_wise_oee") and isinstance(data, dict) \
                and data.get("rows"):
            from llm.breakdown_answers import breakdown_oee_answer
            text = breakdown_oee_answer(data, raw_data, q)
            skip_wording = True          # exact FactoryDB report values: a conversational rewrite must not alter them
        elif function_name == "get_work_order_production" and isinstance(data, dict) and data.get("rows"):
            from llm.breakdown_answers import work_order_answer
            text = work_order_answer(data, raw_data, q)
            skip_wording = True
        elif function_name == "get_shift_analytics" and isinstance(data, dict) and "shifts" in data:
            text = ab.shift_answer(data, raw_data, q, _core()._machine_name_only, arguments.get("_period_note"))
        elif (function_name in _PRODUCTION_FUNCTIONS and isinstance(data, dict)
              and data.get("calculation_method") == "production_screen" and data.get("machines")):
            if re.search(r"\bshifts?\b|shift[- ]?wise", q, re.I) and len(data["machines"]) == 1:
                from analytics.shift_analytics import from_production_screen
                shaped = from_production_screen(raw_data)
                if isinstance(shaped.get("data"), dict) and "shifts" in shaped["data"]:
                    text = ab.shift_answer(shaped["data"], shaped, q, _core()._machine_name_only)
            if text is None:
                text = ab.production_answer(data, raw_data, q, _core()._machine_name_only)
            if (arguments.get("part_list") and len(data["machines"]) == 1 and data.get("records")
                    and function_name == "get_machine_production_summary"):
                from llm.breakdown_answers import part_cycle_summary
                summary = part_cycle_summary(data["records"])
                if summary:
                    text = ab.join(text, summary)
                    skip_wording = True        # exact per-part times: a conversational rewrite must not alter them
    except Exception:
        logging.getLogger(__name__).exception("question-aware answer failed (function=%s)", function_name)
        return None
    if text and isinstance(raw_data, dict):
        raw_data.setdefault("presentation", {})["limitations_in_summary"] = True
    if text and q.strip() and not skip_wording:
        # Conversational wording of the verified answer; falls back to it unchanged if any fact would change.
        from llm.humanize import humanize
        with _stage("Answer wording", pipeline_key="Answer wording"):
            text = humanize(text, q)
    if text and (arguments.get("machine_family") or arguments.get("selected_machines")):
        # "TC machines" / "selected machines", not "the plant", when the machines are a family or a named list
        text = ab.family_wording(text, arguments.get("machine_family") or "selected")
    return text


def _humanized(text, user_query):
    """Conversational wording of a verified deterministic answer (llm/humanize.py); unchanged if unsafe."""
    if not text or not (user_query or "").strip():
        return text
    from llm.humanize import humanize
    with _stage("Answer wording", pipeline_key="Answer wording"):
        return humanize(text, user_query)


def generate_response(function_name, arguments, raw_data, user_query="", on_token=None):
    """
    The single LLM call made for a successfully executed backend function.

    Sends the user's original question together with the compact,
    structured analytics the backend already computed, and asks the model
    for one response that both answers the question the user actually
    asked and (when supported by the data) lists short recommendations.
    The backend never generates any of this text itself - it only
    supplies structured JSON; this is the only place that turns it into
    natural language, and it does so with exactly one inference call.

    on_token: optional callback passed straight through to ask_llm() so
    the frontend can render the response as it streams in instead of
    waiting for the full reply. Purely additive - omitted by default.

    Returns (reply_text, recommendations_list).
    """
    data = raw_data.get("data")
    if not data and function_name == "get_current_machine_status" and raw_data.get("filter") in ("stopped", "running", "states"):
        # an empty filtered list is a real answer ("none of the 37 machines is stopped"), not missing data
        built = _question_aware_answer(function_name, arguments, raw_data, [], user_query)
        if built:
            return built, []
    if not data:
        return "No data is available for the selected criteria.", []

    built = _question_aware_answer(function_name, arguments, raw_data, data, user_query)
    if built:
        return built, []

    if function_name == "calculate_oee" and isinstance(data, dict):
        # This is a single aggregate for the whole requested interval. A
        # generated narrative must not imply values exist for each endpoint
        # date or infer a trend from the aggregate.
        machine = data.get("machine_id") or arguments.get("machine_id") or "selected machine"
        start = data.get("start_date") or arguments.get("start_date") or "unknown"
        end = data.get("end_date") or arguments.get("end_date") or "unknown"
        lines = [f"FactoryDB OEE — {machine}", f"Period: {start} to {end}"]
        for key, label in (("oee", "OEE"), ("availability", "Availability"),
                           ("performance", "Performance"), ("quality", "Quality")):
            value = data.get(key)
            lines.append(f"{label}: {value}%" if value is not None else f"{label}: unavailable")
        count = data.get("production_count")
        if count is not None:
            lines.append(f"Production count: {count}")
        if count == 0 and data.get("quality") == 100:
            lines.append("FactoryDB reports 100% quality under its zero-production convention; this is not evidence of perfect product quality.")
        lines.append("These are aggregate values for the entire period, not separate daily values.")
        return "\n".join(lines), []

    if function_name == "investigate_machine_performance" and isinstance(data, dict):
        return _humanized(_investigation_answer(data, raw_data), user_query), []

    if function_name == "compare_machine_analytics" and isinstance(data, list):
        return _humanized(_comparison_answer(data, arguments, raw_data, user_query), user_query), []

    if function_name == "get_machine_downtime" and isinstance(data, dict) and "total_downtime_minutes" in data:
        return _humanized(_downtime_answer(data, raw_data), user_query), []

    if function_name == "get_machine_setup_time" and isinstance(data, dict) and isinstance(data.get("machines"), dict):
        # Several machines: the service returns one result per machine - compare them.
        from llm import answer_builder as ab
        when = ab.period_text(arguments.get("start_date") or raw_data.get("window_start"),
                              arguments.get("end_date") or raw_data.get("window_end"))
        rows, missing = [], []
        for mid, r in data["machines"].items():
            d = (r or {}).get("data") or {}
            name = d.get("machine_name") or _core()._machine_name_only(mid)
            if d.get("actual_setup_seconds") is None:
                missing.append(name)
                continue
            episodes = d.get("setup_event_count") if (d.get("setup_event_count_status") or {}).get("status") == "AVAILABLE" else None
            rows.append((name, mid, float(d["actual_setup_seconds"]), episodes, str((r or {}).get("status") or "")))
        if not rows:
            return f"Setup time could not be established for {ab.and_list(missing)} {when}.", []
        rows.sort(key=lambda x: -x[2])
        parts = [f"**{rows[0][0]} spent the most time in setup** {when}: {ab.fmt_minutes(rows[0][2] / 60)}."
                 if len(rows) > 1 else f"**{rows[0][0]} spent {ab.fmt_minutes(rows[0][2] / 60)} in setup** {when}."]
        parts.append(ab.and_list([
            f"{n} {ab.fmt_minutes(s / 60)}" + (f" across {e} setup episodes" if e is not None else "")
            + (f", about {ab.fmt_minutes(s / 60 / e)} per episode" if e else "")
            for n, mid, s, e, _ in rows]) + ".")
        if len(rows) > 1 and rows[-1][2] > 0:
            parts.append(f"That is {ab.fmt_minutes((rows[0][2] - rows[-1][2]) / 60)} more setup time than "
                         f"{rows[-1][0]}.")
        limits = []
        if missing:
            limits.append(f"No setup figure could be established for {ab.and_list(missing)}.")
        if any(st == "PARTIAL" for *_, st in rows):
            limits.append("Some machines have records for only part of the period.")
        return _humanized(ab.join(" ".join(parts), ab.limitations_block(limits)), user_query), []

    if function_name == "get_machine_setup_time" and isinstance(data, dict):
        from llm import answer_builder as ab
        machine = data.get("machine_name") or _core()._machine_name_only(data.get("machine_id") or arguments.get("machine_id"))
        start = arguments.get("start_date") or raw_data.get("window_start") or "unknown"
        end = arguments.get("end_date") or raw_data.get("window_end") or "unknown"
        when = ab.period_text(start, end)
        seconds = data.get("actual_setup_seconds")
        if seconds is None:
            text = f"The setup time of {machine} {when} could not be established, which is missing data rather than zero."
        else:
            text = f"**{machine} spent {ab.fmt_minutes(seconds / 60)} in setup** {when}."
        count_status = data.get("setup_event_count_status") or {}
        event_count = data.get("setup_event_count")
        if count_status.get("status") == "AVAILABLE" and event_count is not None:
            text += f" FactoryDB counts {event_count} separate setup episode{'s' if event_count != 1 else ''} in that time."
        limits = ["The figures cover only part of the period, because some of it has no machine records."
                  if raw_data.get("state") == "PARTIAL" else ""] + list(raw_data.get("warnings") or [])
        details = ["The setup query returns durations, not the individual setup start and end times, so no event "
                   "times are shown."]
        if count_status.get("status") == "UNSUPPORTED":
            details.append("A setup-episode count is not available for this machine's history source.")
        return _humanized(ab.join(text, ab.limitations_block([x for x in limits if x], details)), user_query), []

    if (function_name in _PRODUCTION_FUNCTIONS and isinstance(data, dict)
            and re.search(r"\b(compare|comparison|versus|vs\.?)\b", user_query, re.I)
            and re.search(r"\b(total\s+)?production\b|\boutput\b", user_query, re.I)):
        machines = data.get("machines") or []
        rows = []
        for item in machines:
            value = item.get("total_production")
            if value is None:
                value = item.get("production")
            rows.append((item.get("machine_name") or item.get("machine_id") or "Machine unavailable",
                         item.get("machine_id"), value))
        start, end = data.get("start_date") or arguments.get("start_date"), data.get("end_date") or arguments.get("end_date")
        lines = ["Production comparison", f"Period: {start or 'unknown'} to {end or 'unknown'}"]
        for label, machine_id, value in rows:
            lines.append(f"{label} ({machine_id or 'machine ID unavailable'}): "
                         f"{value} units" if value is not None else
                         f"{label} ({machine_id or 'machine ID unavailable'}): production unavailable")
        complete = (str(raw_data.get("state") or raw_data.get("status") or "").upper() == "SUCCESS"
                    and len(rows) >= 2 and all(value is not None for _, _, value in rows))
        if complete:
            ordered = sorted(rows, key=lambda row: row[2], reverse=True)
            highest_value = ordered[0][2]
            leaders = [row[0] for row in ordered if row[2] == highest_value]
            lines.append(f"Highest recorded production: {', '.join(leaders)} ({highest_value} units).")
            if len(ordered) >= 2:
                lines.append(f"Difference from the next machine: {highest_value - ordered[1][2]} units.")
        else:
            lines.append("The comparison is incomplete; a highest-producing machine is not established "
                         "because the machines do not all have recorded data for the whole requested period.")
            for item in machines:
                cov = item.get("coverage") or {}
                if cov.get("recorded_start") and (cov.get("effective_start"), cov.get("effective_end")) != (
                        cov.get("requested_start"), cov.get("requested_end")):
                    lines.append(f"- {item.get('machine_name') or item.get('machine_id')}: recorded history is "
                                 f"{cov['recorded_start']} to {cov['recorded_end']}; only "
                                 f"{cov['effective_start']} to {cov['effective_end']} of the requested period is "
                                 "counted (the rest is uncovered, not zero).")
            for excluded, reason in (raw_data.get("excluded_machines") or {}).items():
                lines.append(f"{excluded}: {str(reason).rstrip('.')}.")
        lines.append("All machines are counted over the same period.")
        return "\n".join(lines), []

    if function_name == "get_production_output" and isinstance(data, dict):
        basis_labels = {"planned_date": "planned date", "execution_start": "execution start",
                        "execution_finish": "execution finish",
                        "record_period": "record date (execution start, else finish, else planned date)"}
        filters = data.get("filters") or {}
        date_basis = filters.get("date_basis")
        period = (f"Period: {filters['start_date']} to {filters['end_date']} by "
                  f"{basis_labels.get(date_basis, 'selected date')}" if filters.get("start_date") else
                  "Period: all available records")
        from llm import answer_builder as ab
        shown = data.get("displayed_record_count", data.get("record_count", 0))
        machines = sorted({r.get("machine_name") or _core()._machine_name_only(r.get("machine_id"))
                           for r in data.get("records") or [] if r.get("machine_id")})
        text = (f"**{shown} production output record{'s' if shown != 1 else ''}** "
                + (f"from {ab.and_list(machines[:4])}" + (f" and {len(machines) - 4} more machines" if len(machines) > 4
                                                          else "") + " " if machines else "")
                + f"match ({period[0].lower() + period[1:].replace('Period: ', '')}). Together they record "
                f"{data.get('total_recorded_output', 0)} parts of output and {data.get('total_recorded_rejections', 0)} "
                "rejected parts. Every record is listed in the table below.")
        limits = []
        if data.get("truncated"):
            limits.append(f"Only the first {shown} of at least {data.get('matching_record_count_lower_bound')} "
                          "matching records are shown, and the totals cover those records only.")
        details = ["These are FactoryDB execution output records; planned order quantities and order-creation dates "
                   "are not available from this source."]
        return ab.join(text, ab.limitations_block(limits, details)), []

    if function_name == "get_production_order_progress" and isinstance(data, dict):
        # These task values do not establish why output is zero or low. Keep
        # the summary deterministic so the model cannot invent a machine cause.
        tasks = data.get("tasks") or []
        count = data.get("total_matching_lower_bound", data.get("task_count", len(tasks)))
        lines = [f"FactoryDB production task records displayed: {len(tasks)}."]
        filters = data.get("filters") or {}
        basis_labels = {"planned_date": "planned date (sctplandate)",
                        "execution_start": "execution start (sctstartexecution)",
                        "execution_finish": "execution finish (sctfinishexecution)"}
        if filters.get("start_date"):
            lines.append(f"Period: {filters['start_date']} to {filters['end_date']} by "
                         f"{basis_labels.get(filters.get('date_basis'), 'selected date')}; "
                         "these are task date filters, not order-creation dates.")
        lines.append(f"Unique production orders represented in these returned rows: "
                     f"{data.get('unique_order_count_in_returned_rows', 0)}.")
        if data.get("total_matching_task_count") is not None:
            lines.append(f"Total matching valid task rows: {data['total_matching_task_count']}; all were retrieved and displayed.")
        order = (data.get("filters") or {}).get("order")
        if order:
            lines.append(f"Production order filter: {order}.")
        for task in tasks:
            machine = task.get("machine_id") or task.get("work_centre_name") or "Machine unavailable"
            lines.append(
                f"- Order {task.get('order') or 'unavailable'}; material {task.get('material_code') or 'unavailable'}; "
                f"operation {task.get('operation_sequence') or 'unavailable'} "
                f"({task.get('operation_text') or 'description unavailable'}); "
                f"planned date {task.get('planned_date') or 'unavailable'}; "
                f"machine {machine}; status {task.get('status') or ('code ' + str(task.get('status_code')))}; "
                f"planned quantity {task.get('planned_quantity')}; produced quantity {task.get('produced_quantity')}; "
                f"rejected quantity {task.get('task_rejected_quantity')}."
            )
        if data.get("truncated"):
            lines.append(f"The result is limited: {len(tasks)} task rows displayed, "
                         f"{data.get('retrieved_task_count', len(tasks))} valid rows retrieved, and at least {count} valid rows matched. "
                         "The full matching count and totals are not available in this response.")
        if data.get("aggregation_note"):
            lines.append(data["aggregation_note"])
        lines.append("These are recorded task values. Quantity and status do not establish stoppage, setup, idle, or equipment-failure causes.")
        return "\n".join(lines), []

    if (function_name in {"get_machine_production_summary", "get_production_summary",
                          "get_plant_production_summary"}
            and isinstance(data, dict)
            and data.get("calculation_method") == "production_screen"
            and re.search(r"\b(each|per|by)\s+shifts?\b|\bshiftwise\b|\bshift-wise\b|"
                          r"\b(highest|most\s+productive|best)[-\s]+(?:production[-\s]+)?shift\b|"
                          r"\b(which|what)\s+shift\b.{0,80}\b(highest|most|maximum|max|best|top|lowest|least|fewest)\b|"
                          r"\bshift\b.{0,40}\b(ranking|breakdown|comparison|distribution)\b",
                          user_query, re.I)):
        # Production-screen shift requests are summarized from backend
        # aggregates directly. The generic LLM context intentionally caps
        # long detail lists, which could otherwise make an eight-day query
        # sound like a one-day answer.
        machines = data.get("machines") or [{
            "machine_id": data.get("machine_id"), "machine_name": data.get("machine_name"),
            "total_production": data.get("total_production"),
            "daily_data": data.get("daily_data", []), "shift_totals": data.get("shift_totals", []),
        }]
        start_date = data.get("start_date") or arguments.get("start_date") or "unknown"
        end_date = data.get("end_date") or arguments.get("end_date") or "unknown"
        partial = str(raw_data.get("state") or raw_data.get("status") or "").upper() == "PARTIAL"
        lines = []
        for machine in machines:
            machine_id = machine.get("machine_id") or "Authorized machine scope"
            machine_name = machine.get("machine_name")
            display = (_resolve_machine_display(machine_id) if machine.get("machine_id")
                       else str(machine_name or machine_id))
            totals = machine.get("shift_totals") or []
            daily = machine.get("daily_data") or []
            total = machine.get("total_production", data.get("total_production"))
            lines.extend([f"Production summary — {display}", f"Period: {start_date} to {end_date}"])
            if total is not None:
                label = "Production recorded in available source data" if partial else "Total production"
                lines.append(f"{label}: {total} units")
            lines.append("Shift totals over the requested period:")
            for shift in totals:
                coverage = f"{shift.get('covered_days', 0)} covered days"
                if shift.get("missing_days", 0):
                    missing = int(shift["missing_days"])
                    coverage += f", {missing} {'day' if missing == 1 else 'days'} without source data"
                lines.append(f"- {shift.get('shift') or ('Shift ' + str(shift.get('shift_id')))}: "
                             f"{shift.get('production')} units ({coverage})")
            expected_days = len({row.get("date") for row in daily if row.get("date")})
            complete = bool(totals) and not partial and all(
                int(row.get("missing_days", 0) or 0) == 0
                and int(row.get("covered_days", 0) or 0) >= expected_days
                for row in totals
            )
            if complete:
                max_value = max(int(row.get("production", 0) or 0) for row in totals)
                leaders = [row.get("shift") or f"Shift {row.get('shift_id')}" for row in totals
                           if int(row.get("production", 0) or 0) == max_value]
                lines.append(f"Highest-production shift: {', '.join(leaders)} ({max_value} units).")
                ordered = sorted(totals, key=lambda row: int(row.get("production", 0) or 0), reverse=True)
                if len(ordered) >= 2:
                    next_row = ordered[1]
                    next_name = next_row.get("shift") or f"Shift {next_row.get('shift_id')}"
                    next_value = int(next_row.get("production", 0) or 0)
                    lines.append(f"Next-highest shift: {next_name} ({next_value} units); "
                                 f"difference: {max_value - next_value} units.")
            elif partial:
                missing_days = sum(int(row.get("missing_days", 0) or 0) for row in totals)
                day_label = "day" if missing_days == 1 else "days"
                lines.append(f"Coverage is incomplete: {missing_days} shift-{day_label} have no source data; "
                             "those missing values are not treated as zero, so a highest shift is not established.")
            lines.append("Daily shift details for every requested date are available in the data table and chart.")
        return "\n\n".join(lines), []

    if (function_name in _PRODUCTION_FUNCTIONS and isinstance(data, dict)
            and data.get("calculation_method") == "production_screen"):
        machines = data.get("machines") or []
        start = data.get("start_date") or arguments.get("start_date") or "unknown"
        end = data.get("end_date") or arguments.get("end_date") or "unknown"
        state = str(raw_data.get("state") or raw_data.get("status") or "").upper()
        rows = []
        for machine in machines:
            daily = machine.get("daily_data") or []
            states = [str(row.get("state") or "").upper() for row in daily]
            covered = sum(value == "SUCCESS" for value in states)
            unavailable = sum(value in {"NO_DATA", "UNAVAILABLE", "STALE", "ERROR"} for value in states)
            has_history = covered > 0
            rows.append({
                "machine_id": machine.get("machine_id"),
                "machine_name": machine.get("machine_name") or machine.get("machine_id") or "Machine unavailable",
                "production": machine.get("total_production") if has_history else None,
                "covered": covered,
                "unavailable": unavailable,
                "complete": bool(states) and all(value == "SUCCESS" for value in states),
            })
        lines = ["Production summary", f"Period: {start} to {end}"]
        total = data.get("total_production")
        excluded_machines = data.get("excluded_machines") or raw_data.get("excluded_machines") or {}
        complete = (state in {"SUCCESS", "SUCCEEDED"} and bool(rows) and all(row["complete"] for row in rows)
                    and not excluded_machines)
        if total is None:
            lines.append("A total production quantity is unavailable.")
        elif complete and len(rows) == 1:
            lines.append(f"Total production for {rows[0]['machine_name']}: {total} units.")
        elif complete:
            lines.append(f"Total production across {len(rows)} authorized configured machines: {total} units.")
        elif state == "NO_DATA" or not any(row["covered"] for row in rows):
            lines.append("No matching FactoryDB production history was available; this is not reported as zero production.")
        elif len(rows) == 1:
            missing_shifts = rows[0]["unavailable"]
            lines.append(f"Production recorded for {rows[0]['machine_name']}: {total} units. Coverage is incomplete: "
                         f"{missing_shifts} shift(s) have no recorded source data and are not counted as zero.")
        else:
            lines.append(f"Observed production in available source coverage: {total} units; the total across the "
                         "selected machines is incomplete.")
        lines.append("Machine-wise results:")
        for row in rows:
            label = (_resolve_machine_display(row["machine_id"]) if row["machine_id"]
                     else str(row["machine_name"]))
            if row["production"] is None:
                lines.append(f"- {label}: production unavailable; {row['covered']} covered and "
                             f"{row['unavailable']} uncovered shift-days.")
            else:
                lines.append(f"- {label}: {row['production']} units; {row['covered']} covered and "
                             f"{row['unavailable']} uncovered shift-days.")
        for machine in machines:
            cov = machine.get("coverage") or {}
            if cov.get("recorded_start") and cov.get("recorded_end"):
                lines.append(f"  {machine.get('machine_name') or machine.get('machine_id')}: recorded history "
                             f"{cov['recorded_start']} to {cov['recorded_end']}; counted {cov.get('effective_start')} "
                             f"to {cov.get('effective_end')}.")
        if excluded_machines:
            lines.append(f"Machines with no usable result ({len(excluded_machines)}; NOT counted as zero):")
            for excluded_id, reason in excluded_machines.items():
                lines.append(f"- {excluded_id}: {str(reason).rstrip('.')}.")
        ranked = sorted((row for row in rows if row["production"] is not None and row["complete"]),
                        key=lambda row: row["production"], reverse=True)
        if ranked and len(rows) > 1:
            top = ranked[:3]
            label = "Highest-producing machines" if complete else \
                "Highest-producing machines among those with complete data (the plant total is incomplete)"
            lines.append(label + ": " + "; ".join(f"{row['machine_name']} ({row['production']} units)" for row in top) + ".")
        elif rows and not complete and len(rows) > 1:
            lines.append("A highest-producing machine is not established because coverage is incomplete.")
        return "\n".join(lines), []

    if function_name == "get_current_machine_status" and arguments.get("only_alarms"):
        rows = data if isinstance(data, list) else [data]
        active, clear, unknown = [], [], []
        for row in rows:
            machine = (row.get("machine_name") or _core()._machine_name_only(row.get("machine_id"))
                       if row.get("machine_id") else "the requested machine")          # names, never internal IDs
            assessment = row.get("alarm_assessment")
            if assessment == "ACTIVE":
                active.append(f"{machine} (alarm {row.get('active_alarm') or row.get('alarm_code') or 'code unavailable'})")
            elif assessment == "NONE_RECORDED":
                clear.append(str(machine))
            else:
                unknown.append(str(machine))
        from llm.answer_builder import and_list
        parts = []
        if active:
            parts.append(f"**{len(active)} of {len(rows)} machine{'s' if len(rows) != 1 else ''} "
                         f"{'has an active alarm' if len(active) == 1 else 'have active alarms'} right now:** "
                         + and_list(active) + ".")
        elif clear and len(rows) > 1:
            parts.append(f"**No active alarm on any of the {len(clear)} machines with current data right now.**")
        if clear and len(rows) == 1:
            parts.append(f"**{clear[0]} has no active alarm right now.**")
        elif clear and active:
            parts.append(f"The other {len(clear)} machine{'s have' if len(clear) != 1 else ' has'} no active alarm.")
        if unknown:
            parts.append(f"The alarm state of {and_list(unknown)} could not be confirmed (no current data).")
        return " ".join(parts) or "The current status source returned no alarm assessment.", []

    if function_name == "get_machine_alarm_history" and isinstance(data, dict):
        # Alarm history establishes recorded episodes only. Do not ask an LLM
        # to turn these counts into a machine-health or normal-operation claim.
        from llm import answer_builder as ab
        specific = ab.alarm_answer(data, user_query, arguments.get("start_date"), arguments.get("end_date"))
        if specific:
            return _humanized(specific, user_query), []
        count = data.get("alarm_count", data.get("event_count"))
        by_code = data.get("by_code") or []
        machine = data.get("machine_name") or data.get("machine_id") or "The machine"
        when = ab.period_text(arguments.get("start_date"), arguments.get("end_date"))
        period = f" {when}" if when else ""
        if count is None:
            return f"Recorded alarm-history totals are unavailable for {machine}{period}.", []
        if not by_code:
            return f"{machine} had {count} recorded alarm episode(s){period}; no code breakdown was returned.", []
        unit = data.get("counting_unit", "episodes")

        def code_text(c):
            # the alarm code and its recorded description, exactly as FactoryDB has them
            desc = c.get("description")
            return f"code {c.get('alarm_code')}" + (f" ({desc})" if desc else "")

        def n_of(c):
            return c.get("count", c.get("episodes"))
        top = by_code[0]
        duration = top.get("duration_seconds")
        duration_text = f", {ab.fmt_minutes(float(duration) / 60)} in total" if duration is not None else ""
        text = (f"**{machine} had {count} recorded alarm {unit}**{period}, across {len(by_code)} alarm "
                f"code{'s' if len(by_code) != 1 else ''}.\n\nThe most frequent was {code_text(top)} with "
                f"{n_of(top)} {unit}{duration_text}")
        more = [f"{code_text(c)} ({n_of(c)})" for c in by_code[1:3]]
        text += (", followed by " + ab.and_list(more) + "." if more else ".")
        return _humanized(text, user_query), []

    if _why_query_missing_root_cause(function_name, user_query, data):
        # Fixed, non-LLM reply - the backend has no reason/cause
        # breakdown to summarize, so no inference call is made at all.
        return _ROOT_CAUSE_UNKNOWN_REPLY, []

    if function_name == "rank_machines_by_metric":
        # Section 18: ONE Response LLM call produces both the natural-
        # language ranking answer AND its recommendation together (see
        # generate_ranking_response) - the ranking VALUES themselves are
        # still fully deterministic (rank_machines_by_metric already
        # sorted/picked the winner; this call only explains that result
        # in natural language, grounded by _RANKING_GROUNDING_RULE, and
        # never recomputes or reorders it).
        if isinstance(raw_data, dict):
            raw_data.setdefault("presentation", {})["limitations_in_summary"] = True
        return generate_ranking_response(data, user_query, on_token)

    requested_metric = None
    if function_name in ("calculate_oee", "get_oee_analytics"):
        requested_metric = arguments.get("requested_metric")

    try:
        with _stage("Prompt creation (response)", pipeline_key="Prompt Creation"):
            trimmed = _core()._trim_for_llm_context(data, function_name)
            compact_text = _compact_data_for_prompt(trimmed)
            prompt = _build_response_prompt(
                function_name, compact_text, user_query, requested_metric
            )
        _log_backend_field_count(compact_text)
        with _stage("Response LLM", pipeline_key="Response LLM"):
            reply = _core().ask_llm(prompt, label="Response", on_token=on_token, options=RESPONSE_OPTIONS)
    except Exception as exc:
        _pipeline_set(errors=str(exc))
        # generic, chart-free fallback if the local LLM is unavailable -
        # no recommendation is fabricated to fill the gap (see
        # generate_response's module docstring / section 15 of the
        # recommendation-architecture fix: absence beats invention).
        return "The AI explanation is temporarily unavailable. The analysis data is shown below.", []

    with _stage("Response parsing", pipeline_key="Response Parsing"):
        # Every prompt asks for the same "Answer" + "Recommendation:"
        # structure in one call -
        # _parse_combined_reply is the single place that splits any
        # reply into those two pieces, already capped at two
        # complete-sentence recommendation lines.
        summary, llm_recommendations = _parse_combined_reply(reply)
        ungrounded = _ungrounded_reply_numbers(
            " ".join([summary or ""] + list(llm_recommendations or [])), raw_data, arguments, user_query)
        if ungrounded:
            # The model stated figures that are not in the backend result (e.g. its own unit
            # conversion). Backend values are authoritative: answer from them deterministically.
            _pipeline_set(errors=f"ungrounded numbers in LLM reply: {ungrounded[:5]}")
            logging.getLogger(__name__).warning("LLM reply rejected, ungrounded numbers %s (function=%s)",
                                                ungrounded[:5], function_name)
            return _deterministic_data_answer(function_name, arguments, raw_data), []
        # No invented explanations either: targets, causes or judgements the data does not contain
        from llm.claim_guard import unsupported_claims
        claims = unsupported_claims(summary or "", compact_text, user_query)
        if claims:
            _pipeline_set(errors=f"unsupported claims in LLM reply: {claims[:5]}")
            logging.getLogger(__name__).warning("LLM reply rejected, unsupported claims %s (function=%s)",
                                                claims[:5], function_name)
            return _deterministic_data_answer(function_name, arguments, raw_data), []
        llm_recommendations = [r for r in llm_recommendations or []
                               if not unsupported_claims(r, compact_text, user_query)]

    if not summary:
        summary = "The AI explanation is temporarily unavailable. The analysis data is shown below."
    else:
        # Guarantee completeness BEFORE any other text processing, so
        # downstream steps (banned-word scrub, contradiction stripping)
        # only ever operate on whole sentences. See
        # _finalize_complete_summary for why this is needed.
        summary = _finalize_complete_summary(summary) or summary

    summary = _sanitize_summary(summary)
    if not summary or not summary.strip():
        summary = "The AI explanation is temporarily unavailable. The analysis data is shown below."

    # recommendations come from this same single LLM call, grounded in the backend facts shown to it
    recommendations = llm_recommendations

    return summary, recommendations


# Short, readable labels for the combined multi-operation prompt below -
# purely a display label map (the same pattern dashboard/ui.py's
# analysis_label already uses), never a routing decision.
_MULTI_CALL_LABELS = {
    "calculate_oee": "OEE",
    "get_oee_analytics": "Plant OEE",
    "get_machine_downtime": "Downtime",
    "get_downtime_analytics": "Plant Downtime",
    "get_machine_rejection": "Rejection",
    "get_rejection_analytics": "Plant Rejection",
    "get_machine_production_summary": "Production",
    "get_production_summary": "Plant Production",
    "compare_machine_analytics": "Comparison",
}


def generate_multi_response(calls, user_query="", on_token=None):
    """
    Section 41/45/19: ONE Response LLM call covering every operation a
    single multi-intent query asked for (e.g. "Give me downtime, OEE and
    comparison of HMC-2 and TC-28") - never a separate LLM call per
    operation (that would be the exact "third Recommendation LLM call"/
    unnecessary-latency pattern section 19 forbids, just multiplied by N
    instead of by one extra step), and never several disjointed
    assistant messages (section 45).

    `calls` is a list of (function_name, arguments, result) triples for
    every operation that executed successfully - each result is the
    same already-computed, deterministic backend dict generate_response()
    uses for a single call; this function only explains and combines
    them, it never recalculates anything.

    Returns (reply_text, recommendations_list), same contract as
    generate_response().
    """
    blocks = []
    for function_name, arguments, result in calls:
        data = result.get("data")
        if not data:
            continue
        trimmed = _core()._trim_for_llm_context(data, function_name)
        compact_text = _compact_data_for_prompt(trimmed)
        label = _MULTI_CALL_LABELS.get(function_name, function_name)
        blocks.append(f"--- {label} ---\n{compact_text}")

    if not blocks:
        return "No data is available for the selected criteria.", []

    combined_data = "\n\n".join(blocks)
    prompt = f"""You are a manufacturing engineer answering a single question that covers multiple analyses at once. {_NO_JARGON_RULE} {_NATURAL_TONE_RULE}

Question: {user_query}
{combined_data}

Cover every analysis shown above in ONE combined answer - never skip one, and never split this into separate messages. {_ANALYSIS_FACTUAL_RULE} {_RECOMMENDATION_SECTION_RULE}
"""

    try:
        with _stage("Response LLM", pipeline_key="Response LLM"):
            reply = _core().ask_llm(prompt, label="Response (multi)", on_token=on_token, options=RESPONSE_OPTIONS)
    except Exception as exc:
        _pipeline_set(errors=str(exc))
        return "The AI explanation is temporarily unavailable. The analysis data is shown below.", []

    summary, recommendations = _parse_combined_reply(reply)
    # Same grounding as a single analysis: no figures, targets, causes or judgements the results do not contain.
    from llm.claim_guard import unsupported_claims
    numbers_bad = _ungrounded_reply_numbers(summary or "", [res.get("data") for _, _, res in calls],
                                            *[args for _, args, _ in calls], user_query)
    claims = unsupported_claims(summary or "", combined_data, user_query)
    if numbers_bad or claims:
        _pipeline_set(errors=f"multi reply replaced: numbers={numbers_bad} claims={claims[:5]}")
        return "\n\n".join(_deterministic_data_answer(fn, args, res) for fn, args, res in calls
                           if res.get("data")), []
    recommendations = [r for r in recommendations or [] if not unsupported_claims(r, combined_data, user_query)]
    if not summary:
        summary = "The AI explanation is temporarily unavailable. The analysis data is shown below."
    else:
        summary = _finalize_complete_summary(summary) or summary
    summary = _sanitize_summary(summary)
    if not summary or not summary.strip():
        summary = "The AI explanation is temporarily unavailable. The analysis data is shown below."
    return summary, recommendations
