"""
assistant.py - Core conversation orchestrator.

Responsibilities:
  1. Classify intent (conversational / manufacturing / gibberish / incomplete / out_of_scope)
  2. Extract parameters from the current query; reuse prior scope only for
     explicit follow-up references in the current in-session chat
  3. Resolve machine names to machine IDs
  4. Resolve natural-language dates
  5. Validate parameters in priority order (before asking the user for anything)
  6. Detect missing required parameters
  7. Execute the tool when all parameters are present
  8. Generate the natural-language response (summary + recommendations)
     via a single LLM call that answers the user's actual question
  9. Return structured response dict used by app.py

Explicit current-turn dates always take priority. A valid prior date range
is reused only when the current message explicitly refers back to previous
analytical context; unrelated requests do not inherit it.
"""

import re
import calendar as _calendar
from datetime import date as _date, timedelta as _timedelta

from constants import ISO_DATE_PATTERN, SCOPE_ANALYSIS_TYPES  # noqa: F401 (re-exported)
import os
import logging
import time
from llm.function_selector import (
    select_function,
    extract_machine_mentions,
    _has_plant_scope,
    _has_contextual_reference,
    _current_state_selection,
    _specialized_tool_selection,
    _WHY_PATTERN,
)
from llm.router import classify_query
from llm.tool_executor import execute_tool
from llm import answer_reuse
from llm.llm_handler import ask_llm, reset_llm_profiles, get_llm_profiles, RESPONSE_OPTIONS
from llm.machine_resolver import get_resolver
from llm.conversation_context import (period_comparison, period_only_followup, pronoun_followup, inherited_machine, previous_results,
                                       relative_period_followup, shift_split_followup, metric_switch_followup,
                                       status_followup, contextual_scope,
                                       is_date_word, machine_switch_followup, machine_comparison_followup,
                                       ranking_followup, why_followup, daily_followup, PERIOD_CARRYING_CONTEXTS)
from llm.date_resolver import (
    resolve_dates,
    resolve_date_range,
    application_today,
    requests_custom_range,
    validate_date_range,
    _extract_explicit_dates,
    detect_invalid_date_strings,
    COMPLETE_DATASET_PATTERNS,
    ALL_DATA_PATTERN,
)
# Helpers the topic modules (llm/date_params.py, llm/request_scope.py, ...) use are looked up on this module at call
# time (their _core()), so each has one patch point; e.g. get_machine_db_date_range is used there, not here.
from analytics.analytics_engine import get_db_date_range, get_machine_db_date_range
from backend.manufacturing_source import ManufacturingSourceUnavailable, get_service
from llm.function_schemas import FUNCTION_SCHEMAS

# Derived entirely from FUNCTION_SCHEMAS (llm/function_schemas.py), the
# single source of truth for function metadata - never hand-maintained
# here. Adding, removing, renaming, or re-marking a parameter required in
# function_schemas.py is automatically reflected everywhere REQUIRED_PARAMS
# is used below, with no change needed in this file.
REQUIRED_PARAMS = {
    schema["name"]: list(schema["parameters"]["required"])
    for schema in FUNCTION_SCHEMAS
}
# A ranking needs a period like every other dated analysis: with none named, the user picks one (20 Nov 2026 - an
# undated "which machine has the highest downtime" ran over the whole history, ~1,400 days x 37 machines, 99 s).
# The Router may still leave the dates null; only the missing-period check reads this.
REQUIRED_PARAMS["rank_machines_by_metric"] = REQUIRED_PARAMS.get("rank_machines_by_metric", []) + [
    "start_date", "end_date"]

# Every parameter a function's schema declares, required or not - used
# solely to decide what to forward to the backend call (see
# _execute_and_respond's tool_args). For every pre-existing function
# "required" already lists every declared property, so this was
# previously indistinguishable from REQUIRED_PARAMS; rank_machines_by_metric
# is the first function with genuinely optional parameters (order/limit/
# start_date/end_date all have sensible defaults and must never block on
# a missing-params clarification), so forwarding needs its own mapping
# rather than reusing REQUIRED_PARAMS, which would silently drop them.
ALL_DECLARED_PARAMS = {
    schema["name"]: list(schema["parameters"]["properties"].keys())
    for schema in FUNCTION_SCHEMAS
}

# rank_machines_by_metric's optional machine_ids/rank_requests values are
# now explicitly part of the Router-facing schema. Python may still add
# authorization-derived narrowing to the candidate pool, but it does not
# parse ranking semantics from raw user text.
ALL_DECLARED_PARAMS["rank_machines_by_metric"] = ALL_DECLARED_PARAMS.get(
    "rank_machines_by_metric", []
) + ["machine_ids", "rank_requests"]

# Plant-wide tools carry a server-side authorization scope (machine_ids) injected by
# _apply_ranking_authorization_scope; the Router-facing schemas do not expose it.
for _fn in ("get_oee_analytics", "get_downtime_analytics", "get_rejection_analytics", "get_production_summary",
            "get_plant_production_summary", "get_alarm_analytics",
            "get_plant_setup_time"):
    ALL_DECLARED_PARAMS[_fn] = ALL_DECLARED_PARAMS.get(_fn, []) + ["machine_ids"]
ALL_DECLARED_PARAMS["get_machine_setup_time"] = ALL_DECLARED_PARAMS.get("get_machine_setup_time", [])
ALL_DECLARED_PARAMS["get_production_order_progress"] = ALL_DECLARED_PARAMS.get("get_production_order_progress", [])

# which params need UI controls (machine picker / date range picker).
# machine_ids (compare_machine_analytics, rank_machines_by_metric) is a
# list-valued param and is handled separately wherever these single-
# value params are checked - see get_missing_machine_params and
# _validate_machine_authorization's own machine_ids handling.
MACHINE_PARAMS = {"machine_id"}
DATE_PARAMS = {"start_date", "end_date"}


# Plant-wide analytics functions - these return aggregated, plant-level
# data with no per-machine breakdown, so the response prompt must never
# let the model reach for a "Machine:" line/name that isn't there.
_PLANT_WIDE_ANALYTICS_FUNCTIONS = {
    "get_oee_analytics",
    "get_downtime_analytics",
    "get_rejection_analytics",
    "get_production_summary",
}

# Natural-language fallback question used ONLY when the user's own query
# text is empty (e.g. the UI parameter-collector flow runs a function
# directly from button/dropdown selections rather than a typed message).
# These must never expose backend function names to the LLM prompt -
# anything here can end up echoed back verbatim in the reply the user sees.
_NATURAL_QUESTION_BY_FUNCTION = {
    "calculate_oee":                          "What is the OEE for this machine?",
    "get_oee_analytics":                      "What is the plant-wide OEE?",
    "get_machine_downtime":                   "What is the downtime for this machine?",
    "get_downtime_analytics":                 "What is the plant-wide downtime?",
    "get_machine_rejection":                  "What is the rejection rate for this machine?",
    "get_rejection_analytics":                "What is the plant-wide rejection rate?",
    "compare_machine_analytics":              "How do these machines compare?",
    "get_production_summary":                 "What is the plant-wide production summary?",
    "get_machine_production_summary":         "What is the production summary for this machine?",
    "get_current_machine_status":             "What is the current machine status?",
    "get_machine_setup_time":                 "What is the recorded setup time?",
    "get_production_order_progress":          "Show the available production orders and tasks.",
    "get_production_output":                  "Show FactoryDB production-output records and recorded quantities.",
    "get_shift_analytics":                    "How do the configured shifts of this machine compare?",
    "get_part_wise_oee":                      "What is the part-wise OEE of this machine?",
    "get_operator_wise_oee":                  "What is the operator-wise OEE of this machine?",
    "get_work_order_production":              "What was produced per work order on this machine?",
}


def _natural_question(function_name, user_query):
    """
    Return the user's own question if present, otherwise a natural,
    human-readable fallback question for the given function - never the
    raw backend function/identifier name.
    """
    if user_query:
        return user_query
    return _NATURAL_QUESTION_BY_FUNCTION.get(function_name, "Show the analysis results.")


def _handle_pending_state_query(user_query, pending_state, date_shortcut, db_range, on_token=None, user_id=None):
    """
    Handle a follow-up turn where the assistant was waiting on the user to
    supply missing parameters (machine, dates, etc) for a function chosen
    on a previous turn. Extracted from process_query to keep that function
    focused on orchestration rather than parameter-merging details.
    """
    if pending_state.get("multi_machine_choice"):
        # Section 6 follow-up: the previous turn asked "one machine at a
        # time, or compare?" for the machines named in machine_ids. An
        # explicit "compare"/"both"/"all of them" reply switches to the
        # comparison function over that exact machine list; anything
        # else is treated as picking one machine and falls through to
        # the ordinary single-machine merge logic below (regex/resolver
        # match against the user's typed reply) - never a guess made
        # here, only what the user actually said on this turn or the
        # previous one.
        stored_machine_ids = pending_state.get("machine_ids") or []
        if re.search(r"\bcompar(?:e|ing|ison)\b|\bboth\b|\ball\s+of\s+them\b", user_query, re.IGNORECASE):
            compare_arguments = dict(pending_state.get("arguments") or {})
            compare_arguments["machine_ids"] = stored_machine_ids
            pending_state = {"function": "compare_machine_analytics", "arguments": compare_arguments}
        else:
            pending_state = {
                "function": pending_state.get("function"),
                "arguments": dict(pending_state.get("arguments") or {}),
            }

    _pipeline_set(user_query=user_query, intent="manufacturing", function_name=pending_state.get("function"))
    # validate any date-like tokens the user just typed before merging them in
    date_format_error = detect_invalid_date_strings(user_query)
    if date_format_error:
        return _error_response(
            date_format_error,
            arguments=pending_state.get("arguments", {}),
            pending_state=pending_state,  # keep state so the user can retry
        )

    function_name = pending_state.get("function")
    # start from stored arguments - never overwrite stored non-null values
    arguments = dict(pending_state.get("arguments", {}))
    if pending_state.get("function") == "get_production_output":
        arguments["date_basis"] = (_production_output_date_basis(user_query)
                                   or arguments.get("date_basis"))
    if pending_state.get("function") == "get_production_order_progress":
        arguments["date_basis"] = (_production_order_date_basis(user_query)
                                   or arguments.get("date_basis"))

    metric, scope = _detect_metric_and_scope(function_name, arguments)
    _pipeline_set(user_query=user_query, intent="manufacturing", function_name=function_name,
                  metric=metric, scope=scope, raw_parameters=dict(arguments))

    if date_shortcut:
        arguments.update(date_shortcut)
    else:
        # merge machine from typed reply, filling only the missing slots
        date_matches = re.findall(ISO_DATE_PATTERN, user_query)
        try:
            named = extract_machine_mentions(user_query, allow_fallback_span=False)
        except ManufacturingSourceUnavailable:
            raise
        except Exception:
            named = []

        # a machine is taken from the reply where the function needs one, or where this question asked for it
        # (an ambiguous name for current status, where the machine is otherwise optional)
        wants_machine = ("machine_id" in REQUIRED_PARAMS.get(function_name, [])
                         or pending_state.get("awaiting_machine"))
        if len(named) == 1:
            # a configured machine named anywhere in the reply ("TC-28 for last week")
            if wants_machine and not arguments.get("machine_id"):
                arguments["machine_id"] = named[0]
        else:
            # the whole reply as a machine name or ID (also reports a partial name matching several machines)
            resolver = get_resolver()
            machine_id, candidates = resolver.id_from_name_or_id(user_query.strip())
            if machine_id:
                if wants_machine and not arguments.get("machine_id"):
                    arguments["machine_id"] = machine_id
            elif candidates:
                names = "\n".join(f"• {c['machine_name']}" for c in candidates)
                return _needs_params_response(
                    function_name, arguments,
                    (_ambiguous_machine_missing(function_name, arguments) if pending_state.get("awaiting_machine")
                     else get_missing_machine_params(function_name, arguments)),
                    get_missing_date_params(function_name, arguments),
                    override_reply=f"Multiple machines match your input. Please select one:\n\n{names}"
                )

        # merge dates from typed reply only when dates are still missing -
        # if both dates are already stored, never overwrite them
        already_has_dates = arguments.get("start_date") and arguments.get("end_date")
        entire_month_reply = bool(re.search(r"\b(entire|whole|full)\s+month\b", user_query, re.IGNORECASE))
        if not already_has_dates or entire_month_reply:
            arguments = _resolve_dates_from_query(user_query, arguments, db_range)

            if date_matches:
                if not arguments.get("start_date"):
                    arguments["start_date"] = date_matches[0]
                if len(date_matches) >= 2 and not arguments.get("end_date"):
                    arguments["end_date"] = date_matches[1]
                elif len(date_matches) == 1 and not arguments.get("end_date"):
                    arguments["end_date"] = date_matches[0]

    arguments = _apply_undated_period_default(function_name, arguments, user_query, db_range)
    arguments = _default_production_method(function_name, arguments)
    date_basis_prompt = _production_output_date_basis_prompt(function_name, arguments)
    date_basis_prompt = date_basis_prompt or _production_order_date_basis_prompt(function_name, arguments)
    if date_basis_prompt:
        return _needs_params_response(function_name, arguments, [], [], override_reply=date_basis_prompt)

    # resolve machine names to IDs
    with _stage("Parameter Resolution: machine IDs", pipeline_key="Machine Parameter Resolution"):
        arguments, ambiguity_error = _resolve_machine_params(function_name, arguments, user_query, user_id)
    if ambiguity_error:
        return _needs_params_response(
            function_name, arguments,
            _ambiguous_machine_missing(function_name, arguments),
            get_missing_date_params(function_name, arguments),
            override_reply=ambiguity_error
        )

    # machine existence check happens before asking for any other params
    with _stage("Parameter Validation: machine registry", pipeline_key="Machine Registry Validation"):
        machine_error = _validate_machine_existence(function_name, arguments)
    if machine_error:
        return _error_response(machine_error, arguments=arguments)

    # server-side machine authorization - a machine ID can exist and
    # still be off-limits to this user (see backend/authorization.py)
    with _stage("Parameter Validation: authorization", pipeline_key="Machine Authorization"):
        authorization_error = _validate_machine_authorization(function_name, arguments, user_id)
    if authorization_error:
        return _error_response(authorization_error, arguments=arguments)

    with _stage("Parameter Resolution: history bounds", pipeline_key="History Bounds Resolution"):
        db_range, range_error = _machine_complete_dataset_range(user_query, arguments, db_range, function_name)
    if range_error:
        return _error_response(range_error, arguments=arguments)
    if date_shortcut and arguments.get("start_date") and arguments.get("end_date"):
        date_shortcut = {"start_date": arguments["start_date"], "end_date": arguments["end_date"]}

    # ranking has no single machine_id for the check above to catch -
    # restrict the candidate pool itself (see its own docstring)
    with _stage("Parameter Resolution: authorized machine scope", pipeline_key="Authorized Scope Resolution"):
        arguments = _apply_ranking_authorization_scope(function_name, arguments, user_id)

    # validate before asking for more params
    validation_error = _validate_params(arguments, db_range, function_name)
    if validation_error:
        if "future dates" in validation_error.lower():
            return _future_date_response(function_name, arguments, validation_error)
        return _error_response(validation_error, arguments=arguments)

    # check what's still missing
    missing_machine = get_missing_machine_params(function_name, arguments)
    missing_dates = get_missing_date_params(function_name, arguments)
    missing_all = get_missing_params(function_name, arguments)

    if missing_all:
        return _needs_params_response(function_name, arguments, missing_machine, missing_dates)

    # guard against the same machine being selected for both comparison slots
    same_machine_error = _check_same_machine(function_name, arguments)
    if same_machine_error:
        return same_machine_error

    # the answer addresses the original question; this reply only supplied the missing period or machine
    answer_query = (pending_state or {}).get("user_query") or user_query
    return _execute_and_respond(function_name, arguments, answer_query, on_token, db_range=db_range, pre_validated=True, user_id=user_id)


def _handle_fresh_query(user_query, chat_history, date_shortcut, db_range, on_token=None, user_id=None,
                        selection_override=None):
    """
    Handle a brand-new manufacturing query (no pending_state): select the
    backend function, resolve/validate parameters, and either ask for
    what's missing or execute the function. The top-level query
    classification gate has already accepted this request as
    Manufacturing Analytics before this function is reached.
    """
    _pipeline_set(user_query=user_query)

    if selection_override is None:
        measure_plan = _measure_list_plan(user_query)
        if isinstance(measure_plan, dict) and measure_plan.get("kind") == "shift":
            return _answer_shift_plan(measure_plan, user_query, chat_history, date_shortcut, db_range, user_id)
        if isinstance(measure_plan, dict) and measure_plan.get("kind") == "machines":
            answered = _answer_machines_plan(measure_plan, user_query, chat_history, date_shortcut, db_range, user_id)
            if answered is not None:
                return answered
            measure_plan = None
        if measure_plan:
            return _answer_measure_list(measure_plan, user_query, chat_history, date_shortcut, db_range, user_id)

    with _stage("Router", pipeline_key="Router LLM"):
        selection = selection_override or select_function(user_query, chat_history)
    if selection_override is None and selection.get("function") and chat_history:
        # a router-picked question that refers back ("among them which had the lowest downtime") keeps the machines
        # and period the conversation was about, exactly as a shortcut-picked one does (process_query)
        try:
            mentions_now = bool(extract_machine_mentions(user_query, allow_fallback_span=False))
        except Exception:
            mentions_now = True
        selection = contextual_scope(selection, user_query, chat_history,
                                     bool(db_range.get("min_date")) and _query_has_date_expression(user_query, db_range),
                                     mentions_now)
    if selection.get("function") == "rank_machines_by_metric":
        from llm.function_selector import ranking_order_from_words
        order = ranking_order_from_words(user_query)
        if order and (selection.get("arguments") or {}).get("order") != order:
            # "lowest downtime" is ascending whatever the router guessed
            selection = dict(selection, arguments=dict(selection.get("arguments") or {}, order=order))
    intent = selection.get("intent")

    # which follow-up rule (if any) took machines or a period from the conversation: the console log labels values
    # "conversation_context" only when one did (llm/pipeline_log.py)
    _pipeline_set(user_query=user_query, intent=intent, selection_context=selection.get("context"))

    if selection.get("deterministic"):
        return _deterministic_selection_reply(selection)

    if intent == "multiple_machines_choice":
        # Section 6: one metric, multiple machines, no explicit compare -
        # ask which single machine, or whether to compare them, instead
        # of guessing or silently running the metric for one of them.
        return _needs_machine_choice_response(
            selection.get("function"),
            selection.get("machine_ids") or [],
            selection.get("arguments") or {},
        )

    if intent == "incomplete":
        # A one-metric question with no machine that the router could not complete. With plant words
        # ("plant OEE last month") it is a plant-wide request; without any, the missing piece is the scope, so the
        # machine-wise / plant-wide buttons are shown rather than a model-written question with nothing to click.
        plant_function, plant_named = _metric_plant_function(user_query)
        if plant_function and plant_named:
            _pipeline_set(context_note="router incomplete; plant-wide metric request")
            selection = {"intent": "manufacturing", "function": plant_function, "arguments": {}}
            intent = "manufacturing"
        elif plant_function:
            _log_function_selection(plant_function, reason="Router incomplete: metric without scope")
            return _scope_selection_response(plant_function, _resolve_dates_from_query(user_query, {}, db_range))
        else:
            # Never a model-written clarification (it invented "temperature", "scrap rate", "production line"):
            # a named metric continues with its machine function, whose own prompts ask for the missing machine /
            # period; with no metric, a fixed question lists what can actually be answered.
            machine_function = _machine_function_for_query(user_query)
            if machine_function:
                selection = {"intent": "manufacturing", "function": machine_function, "arguments": {}}
                intent = "manufacturing"
            else:
                _log_function_selection(None, reason="Router incomplete: no metric named")
                return _non_manufacturing_response("incomplete", _metric_clarification())

    if intent == "multi_analytics":
        # the router found several analyses in one question: each is answered as a part of its own, never "pick
        # one" (review 20 Nov 2026: "oee of vc-9 yesterday and downtime for the same" was refused)
        parts = _mixed_plan(user_query, force=True)
        if parts:
            return _answer_mixed(parts, user_id=user_id, chat_history=chat_history)
        _log_function_selection(None, reason="Several analyses asked, but the parts could not be told apart.")
        return _non_manufacturing_response("multi_analytics", MULTI_ANALYTICS_REPLY)
    if intent in ("conversational", "gibberish", "incomplete", "out_of_scope"):
        _log_function_selection(None, reason=f"Intent classified as '{intent}' — no backend function needed.")
        conversational_intent = selection.get("conversational_intent", intent)
        reply = generate_conversational_response(conversational_intent, user_query, on_token)
        return _non_manufacturing_response(intent, reply)

    # manufacturing intent
    function_name = selection.get("function")
    arguments = selection.get("arguments") or {}
    extracted_arguments = dict(arguments)

    _pipeline_set(function_name=function_name, raw_parameters=dict(arguments))

    if not function_name or function_name not in REQUIRED_PARAMS:
        _log_function_selection(None, reason="Function name missing or not recognised in REQUIRED_PARAMS.")
        reply = generate_conversational_response("gibberish", user_query, on_token)
        return _non_manufacturing_response("gibberish", reply)

    # "VC machines" / "all TC": the analysis covers that machine family as a group
    function_name, arguments, family_error = _apply_machine_family(function_name, arguments, user_query, user_id)
    if family_error:
        return _plain_reply(family_error)
    if arguments.get("machine_family"):
        extracted_arguments["machine_ids"] = arguments["machine_ids"]   # machines the user named, as a family
        _pipeline_set(function_name=function_name)

    # Manufacturing-only validation begins after the classifier has
    # accepted this as a manufacturing analytics request.
    date_format_error = detect_invalid_date_strings(user_query)
    if date_format_error:
        return _error_response(date_format_error)

    # apply date shortcut if present
    if date_shortcut:
        arguments.update(date_shortcut)

    # A router-extracted "machine" that is a period word ("Show production for September 2025") is not a
    # machine reference; drop it so the request is resolved like any request without a machine.
    for _param in ("machine_id",):
        if arguments.get(_param) and is_date_word(arguments[_param]):
            arguments.pop(_param)
    if arguments.get("machine_ids"):
        arguments["machine_ids"] = [v for v in arguments["machine_ids"] if not is_date_word(v)] or None

    # resolve machine names to IDs
    arguments, ambiguity_error = _resolve_machine_params(function_name, arguments, user_query, user_id)
    if not ambiguity_error and get_missing_machine_params(function_name, arguments):
        # Same-metric follow-up that names no machine: reuse the previous turn's single machine.
        try:
            _mentions = bool(extract_machine_mentions(user_query, allow_fallback_span=False))
        except Exception:
            _mentions = True
        _inherited = inherited_machine(function_name, user_query, chat_history, _mentions)
        if _inherited:
            arguments["machine_id"] = _inherited
            _pipeline_set(context_note=f"machine inherited from previous turn: {_inherited}")
    if ambiguity_error:
        missing_machine = _ambiguous_machine_missing(function_name, arguments)
        missing_dates = get_missing_date_params(function_name, arguments)
        return _needs_params_response(
            function_name, arguments, missing_machine, missing_dates,
            override_reply=ambiguity_error
        )

    # machine existence check happens before asking for dates or anything else
    machine_error = _validate_machine_existence(function_name, arguments)
    if machine_error:
        _log_pipeline(
            user_query, intent, function_name, extracted_arguments,
            arguments, "invalid machine", [], None, None, machine_error
        )
        return _error_response(machine_error, arguments=arguments)

    # server-side machine authorization - a machine ID can exist and
    # still be off-limits to this user (see backend/authorization.py)
    authorization_error = _validate_machine_authorization(function_name, arguments, user_id)
    if authorization_error:
        _log_pipeline(
            user_query, intent, function_name, extracted_arguments,
            arguments, "unauthorized machine", [], None, None, authorization_error
        )
        return _error_response(authorization_error, arguments=arguments)

    db_range, range_error = _machine_complete_dataset_range(user_query, arguments, db_range, function_name)
    if range_error:
        return _error_response(range_error, arguments=arguments)

    # ranking has no single machine_id for the check above to catch -
    # restrict the candidate pool itself (see its own docstring)
    arguments = _apply_ranking_authorization_scope(function_name, arguments, user_id)

    # Explicit dates on this turn have priority. Otherwise anaphoric
    # follow-ups may reuse the immediately preceding analytical date range;
    # this must happen before ranking's normal complete-dataset default.
    with _stage("Parameter Resolution: dates", pipeline_key="Date Parameter Resolution"):
        has_current_date_scope = _query_has_date_expression(user_query, db_range)
        contextual_followup = _has_contextual_reference(user_query) and not has_current_date_scope
        contextual_dates = _contextual_date_range(user_query, chat_history, db_range)

        # Resolve natural-language dates first; an explicit current-turn
        # scope wins. Otherwise restore only a valid contextual date pair.
        carried = ({k: arguments[k] for k in ("start_date", "end_date") if arguments.get(k)}
                   if (selection or {}).get("context") in PERIOD_CARRYING_CONTEXTS else {})
        arguments = _resolve_dates_from_query(user_query, arguments, db_range)
        if carried and not (arguments.get("start_date") and arguments.get("end_date")):
            arguments.update(carried)     # derived from the previous answer ("the day before"), not a stale payload
        _open = _open_start_range(user_query, db_range)
        if _open:
            arguments.update(_open)            # "before 1 October 2026" is a range ending there, not that day
        if contextual_dates:
            arguments.update(contextual_dates)
        elif contextual_followup and (selection or {}).get("context") in PERIOD_CARRYING_CONTEXTS:
            pass                         # these follow-ups carry the period they derived from the previous answer
        elif contextual_followup:
            # Without a valid previous pair, guessed dates are not context.
            arguments.pop("start_date", None)
            arguments.pop("end_date", None)
        if function_name == "get_production_output" and not arguments.get("date_basis"):
            from factory_data.orders import DEFAULT_OUTPUT_DATE_BASIS
            arguments["date_basis"] = _production_output_date_basis(user_query) or DEFAULT_OUTPUT_DATE_BASIS
        if function_name == "get_production_order_progress" and not arguments.get("date_basis"):
            arguments["date_basis"] = _production_order_date_basis(user_query)
        arguments = _apply_undated_period_default(
            function_name, arguments, user_query, db_range,
            preserve_context_dates=bool(contextual_dates or carried),
        )
        arguments = _default_production_method(function_name, arguments)

    date_basis_prompt = _production_output_date_basis_prompt(function_name, arguments)
    date_basis_prompt = date_basis_prompt or _production_order_date_basis_prompt(function_name, arguments)
    if date_basis_prompt:
        return _needs_params_response(function_name, arguments, [], [], override_reply=date_basis_prompt)

    _pipeline_set(resolved_parameters=dict(arguments))

    # "Which shift had the best OEE across the plant?": shift analytics for every authorized machine, combined per
    # shift (analytics/shift_analytics.calculate_plant) instead of asking for one machine
    if (function_name == "get_shift_analytics" and not arguments.get("machine_id")
            and _has_plant_scope(user_query)):
        arguments["scope"] = "plant"
        arguments.pop("machine_ids", None)

    # machine_ids filled in by _apply_ranking_authorization_scope (the user's authorized machines) are not machines
    # the user named: only router/context-supplied machine_ids count as a machine-wise scope here
    named_scope = dict(arguments, machine_ids=extracted_arguments.get("machine_ids"))
    machine_scope = MACHINE_SCOPE_TYPES.get(function_name)
    if (machine_scope and not named_scope.get("machine_ids") and not any(arguments.get(p) for p in MACHINE_PARAMS)
            and function_name != SCOPE_ANALYSIS_TYPES[machine_scope]["plant_function"]):
        # a machine analysis with no machine: the plant-wide one when the question says so, else the scope question
        plant_function = SCOPE_ANALYSIS_TYPES[machine_scope]["plant_function"]
        if _has_plant_scope(user_query) or _plant_scope_from_context(selection, user_query, chat_history):
            function_name = plant_function
            _pipeline_set(function_name=function_name)
        else:
            return _scope_selection_response(plant_function, {k: v for k, v in named_scope.items() if v is not None
                                                              or k in ("start_date", "end_date")})
    if (_requires_scope_selection(function_name, user_query, named_scope)
            and not _plant_scope_from_context(selection, user_query, chat_history)):
        # the authorization scope is applied again when the chosen function runs
        return _scope_selection_response(function_name, {k: v for k, v in named_scope.items() if v is not None
                                                         or k in ("start_date", "end_date")})

    # dates get validated (format, range, order) before we ask for anything else
    validation_error = _validate_params(arguments, db_range, function_name)
    if validation_error:
        if "future dates" in validation_error.lower():
            return _future_date_response(function_name, arguments, validation_error)
        _log_pipeline(
            user_query, intent, function_name, extracted_arguments,
            arguments, "invalid parameters", [], None, None, validation_error
        )
        return _error_response(validation_error, arguments=arguments)

    # ask only for whatever params are still missing
    missing_machine = get_missing_machine_params(function_name, arguments)
    missing_dates = get_missing_date_params(function_name, arguments)
    missing_all = get_missing_params(function_name, arguments)

    if missing_all:
        _log_pipeline(
            user_query, intent, function_name, extracted_arguments,
            arguments, "valid", missing_all, None, None, None
        )
        return _needs_params_response(function_name, arguments, missing_machine, missing_dates)

    # guard against the same machine being selected for both comparison slots
    same_machine_error = _check_same_machine(function_name, arguments)
    if same_machine_error:
        return same_machine_error

    _log_pipeline(
        user_query, intent, function_name, extracted_arguments,
        arguments, "valid", [], function_name, None, None
    )
    return _execute_and_respond(function_name, arguments, user_query, on_token, db_range=db_range, pre_validated=True, user_id=user_id)


_MANUFACTURING_TERMS_RE = re.compile(
    r"\b(?:oee|availability|performance|quality|downtime|down\s*time|idle|alarms?|notifications?|"
    r"production|produced?|output|parts?|rejections?|rejected|scrap|setups?|changeovers?|shifts?|"
    r"machines?|utili[sz]ation|cycle\s*time|work\s*orders?|production\s*orders?|erp|tasks?|"
    r"breakdowns?|losses|throughput|spindle|feed\s*rate|status)\b", re.IGNORECASE)


def _has_manufacturing_vocabulary(user_query):
    """True when the text names a manufacturing metric/entity or a configured machine (registry-driven)."""
    text = str(user_query or "")
    if _MANUFACTURING_TERMS_RE.search(text):
        return True
    try:
        return bool(get_resolver().find_in_text(text))
    except Exception:
        return False


def process_query(user_query, chat_history=None, pending_state=None, on_token=None, user_id=None):
    """
    Main entry point called by app.py.

    Parameters
    ----------
    user_query   : str  - the latest user message
    chat_history : list - list of {role, content} dicts (used only for LLM context)
    pending_state: dict - {function, arguments} if we were waiting for params
    on_token     : callable | None - optional callback invoked with the
                   cumulative reply text as the single LLM call streams in,
                   so the frontend can render it progressively instead of
                   waiting for the full response. Purely additive; omit it
                   for the exact previous (non-streaming-UI) behaviour.
    user_id      : the CURRENT authenticated user's ID, or None (default)
                   to skip machine authorization entirely - see
                   backend/authorization.py and _validate_machine_authorization.
                   The authenticated Streamlit app always supplies a real
                   user_id; every pre-existing caller that doesn't pass one
                   keeps working exactly as before.

    Returns
    -------
    dict with keys:
        intent         : str
        reply          : str  (always set)
        function_name  : str  (if executed)
        raw_data       : dict (if executed)
        summary        : str  (if executed)
        recommendations: list[str]
        follow_ups     : list[str]
        needs_params   : bool
        needs_machine  : bool
        needs_dates    : bool
        missing_machine_params : list[str]
        pending_state  : dict | None
        error          : bool
        arguments      : dict
    """
    total_start = time.perf_counter()
    _pipeline_start()
    try:
        if user_id is None and not _unauthenticated_pipeline_allowed():
            # fail-closed (U-12): the internal pipeline never runs without an identity unless explicitly enabled
            _audit_chatbot(None, [], "denied", reason="no_authenticated_user")
            return _access_denied_response()
        return _process_query_impl(user_query, chat_history, pending_state, on_token, user_id=user_id)
    except ManufacturingSourceUnavailable as exc:
        # a FactoryDB data-source outage becomes a controlled reply: nothing is answered from other data and no
        # connection details are exposed
        return _error_response(f"The FactoryDB manufacturing database is unavailable ({exc.category}). "
                               f"{exc.message}")
    finally:
        _pipeline_add_timing("Total Execution Time", time.perf_counter() - total_start)
        _print_timing()


def _process_query_impl(user_query, chat_history, pending_state, on_token=None, user_id=None):
    chat_history = chat_history or []
    _pipeline_set(user_query=user_query)

    with _stage("Early Authorization", pipeline_key="Early Authorization"):
        early_denial = _early_authorization_check(user_query, user_id)
    if early_denial:
        return early_denial

    # Only English is supported in this phase: a question written in another script gets a polite fixed reply
    # instead of a guessed period or machine.
    if _is_non_english(user_query):
        _log_function_selection(None, reason="Question not in English - English-only reply.")
        return _plain_reply(ENGLISH_ONLY_REPLY)

    # Questions about the data or the assistant itself ("is this live or simulated data?") are answered from the
    # deployment's facts (llm/data_profile.py), never from the model's general knowledge
    from llm import data_profile
    if not pending_state and data_profile.is_data_question(user_query):
        _log_function_selection(None, reason="Question about the data itself - answered from the data profile.")
        facts = data_profile.profile_text(data_profile.build_profile(user_id, authorized=_is_authorized))
        reply = generate_conversational_response("data_question", user_query, on_token, facts=facts)
        return _non_manufacturing_response("conversational", reply)

    # "yestarday" is yesterday and "prodution" is production: misspelt date and measure words are corrected before
    # anything reads the question, so the same question always takes the same route (a misspelt date never reads as
    # "no period", a misspelt measure never depends on how the routing model guesses it)
    from llm.date_resolver import correct_date_typos
    from llm.entity_vocabulary import correct_query_terms
    corrected = correct_query_terms(correct_date_typos(user_query))
    if corrected != user_query:
        _pipeline_set(context_note=f"spelling corrected: {user_query!r} -> {corrected!r}")
        user_query = corrected

    # waiting on a choice offered as buttons (e.g. the measure for a shift comparison): a typed option answers it
    if pending_state and pending_state.get("choose"):
        value = _chosen_option(pending_state, user_query)
        if value is not None:
            return _run_chosen_option(pending_state, value, on_token, user_id=user_id)
    elif not pending_state:
        choice = _shift_measure_choice(user_query, user_id)
        if choice:
            return choice

    # A period that is invalid by itself (30 February, end before start, entirely in the future) is reported as
    # INVALID_INPUT before anything else, instead of first asking which machine or metric was meant.
    # Only explicit dates (with a year) are checked here; future periods keep the existing date-control flow.
    if _has_manufacturing_vocabulary(user_query) and re.search(r"\b(?:19|20)\d{2}\b", user_query):
        invalid = detect_invalid_date_strings(user_query)
        if not invalid:
            try:
                rng = resolve_date_range(user_query, "1900-01-01", "2999-12-31",
                                         reference_date=_application_reference_date(),
                                         timezone=os.environ.get("MFGAI_PLANT_TIMEZONE") or None)
                if rng.start_date and rng.end_date and rng.start_date > rng.end_date:
                    invalid = (f"The end date {rng.end_date} is before the start date {rng.start_date}. "
                               "Please give the period from the earlier date to the later one.")
            except ManufacturingSourceUnavailable:
                raise
            except Exception:
                invalid = None
        if invalid:
            return _error_response(invalid)

    # Clear multi-turn follow-ups (see llm/conversation_context.py) are resolved before classification:
    # "Compare both periods" and "Show complete available history" carry no metric of their own.
    context_selection = None
    context_checked, has_date, mentions = False, False, True
    if not pending_state and previous_results(chat_history, 1):
        comparison = period_comparison(user_query, chat_history)
        if comparison:
            return _period_comparison_response(comparison)
        try:
            ctx_range = dict(get_db_date_range())
            ctx_range["reference_date"] = _application_reference_date()
            ctx_range["timezone"] = os.environ.get("MFGAI_PLANT_TIMEZONE") or None
            has_date = bool(ctx_range.get("min_date")) and _query_has_date_expression(user_query, ctx_range)
            mentioned_ids = extract_machine_mentions(user_query, allow_fallback_span=False)
            mentions = bool(mentioned_ids)
            context_selection = (status_followup(user_query, chat_history, mentions)
                                 or relative_period_followup(user_query, chat_history, mentions)
                                 or shift_split_followup(user_query, chat_history, mentions)
                                 or period_only_followup(user_query, chat_history, has_date, mentions)
                                 or metric_switch_followup(user_query, chat_history, has_date, mentions)
                                 or pronoun_followup(user_query, chat_history, mentioned_ids)
                                 # after every older follow-up rule, so what they answered is unchanged
                                 or machine_switch_followup(user_query, chat_history, mentioned_ids, has_date,
                                                            extract_machine_mentions)
                                 or machine_comparison_followup(user_query, chat_history, mentions)
                                 or ranking_followup(user_query, chat_history, mentions)
                                 or why_followup(user_query, chat_history, mentions)
                                 or daily_followup(user_query, chat_history, mentions))
            context_checked = True
        except ManufacturingSourceUnavailable:
            raise
        except Exception:
            context_selection = None
    # a question listing several measures ("production and downtime of HMC-2") is answered measure by measure in
    # _handle_fresh_query; no single-measure shortcut or follow-up rule may claim it for one of them
    # several parts with their own capability, machine or period ("OEE of HMC-2 on 12 Nov and status of TC-28"):
    # each part is answered as a question of its own and the answers are combined
    mixed = None if pending_state else _mixed_plan(user_query)
    if mixed:
        return _answer_mixed(mixed, user_id=user_id, chat_history=chat_history)
    measure_plan = None if pending_state else _measure_list_plan(user_query)
    if measure_plan:
        context_selection = None
    deterministic_selection = None if measure_plan else (
        _family_selection(user_query) or _named_machines_selection(user_query) or _ambiguous_status_selection(user_query)
        or context_selection
        or _status_history_selection(user_query)
        or _current_state_selection(user_query) or _specialized_tool_selection(user_query))
    if deterministic_selection is None and not measure_plan:
        try:
            from llm import analytics_patterns
            deterministic_selection = analytics_patterns.select(user_query, extract_machine_mentions)
        except ManufacturingSourceUnavailable:
            raise
        except Exception:
            deterministic_selection = None
    if deterministic_selection and context_checked:
        # a shortcut-picked question that refers back ("among them ...") keeps the previous answer's machines/period
        deterministic_selection = contextual_scope(deterministic_selection, user_query, chat_history,
                                                   has_date, mentions)
        deterministic_selection = _plant_when_every_machine(deterministic_selection, user_id)
    with _stage("Query Classification", pipeline_key="Query Classification"):
        classification = ({"intent": "manufacturing", "query_class": "MANUFACTURING_ANALYTICS"}
                          if deterministic_selection or measure_plan else classify_query(user_query, chat_history))
    if (classification.get("query_class") == "OUT_OF_SCOPE"
            and _has_manufacturing_vocabulary(user_query)):
        # The LLM classifier is a coarse first gate; a question that names a configured machine or a
        # manufacturing metric is never refused as out of scope (observed: "Which machine had the highest
        # alarm notifications in 2025?" -> OUT_OF_SCOPE).
        classification = {"intent": "manufacturing", "query_class": "MANUFACTURING_ANALYTICS",
                          "reason": "manufacturing vocabulary present (classifier override)"}
    intent = classification.get("intent")
    query_class = classification.get("query_class")
    _pipeline_set(user_query=user_query, intent=intent, query_class=query_class)

    if query_class in ("SYSTEM_INTERACTION", "OUT_OF_SCOPE"):
        _log_function_selection(None, reason=f"Intent classified as '{intent}' - no backend function needed.")
        conversational_intent = classification.get("conversational_intent", intent)
        reply = generate_conversational_response(conversational_intent, user_query, on_token)
        return _non_manufacturing_response(intent, reply)

    db_range = dict(get_db_date_range())
    db_range["reference_date"] = _application_reference_date()
    db_range["timezone"] = os.environ.get("MFGAI_PLANT_TIMEZONE") or None
    no_history_ok = bool(deterministic_selection and deterministic_selection.get("function") in {
        "get_current_machine_status", "get_production_order_progress", "get_production_output"})
    try:
        mentions_machine = bool(extract_machine_mentions(user_query, allow_fallback_span=False))
    except Exception:
        mentions_machine = False
    if db_range.get("min_date") is None and not no_history_ok and not mentions_machine:
        return _error_response("The FactoryDB database has no machine history yet, so no date range is available.")

    # "complete range" shortcut from the UI button
    q_lower = user_query.strip().lower()
    date_shortcut = None
    # "all data" counts only when it is not about a subject ("all data of HMC-2" asks for the period): same rule as
    # the date resolver's generic data phrases (llm/date_resolver.py, _NOT_ABOUT_A_SUBJECT)
    if any(kw in q_lower for kw in ["complete range", "all dates", "full range",
                                     "entire range", "complete database",
                                     "__complete_range__"]) or re.search(ALL_DATA_PATTERN, q_lower):
        date_shortcut = {
            "start_date": db_range["min_date"],
            "end_date": db_range["max_date"]
        }
    open_start = _open_start_range(user_query, db_range)
    if open_start and date_shortcut is None:
        date_shortcut = open_start

    # waiting for missing params supplied via the UI - but only treat this
    # message as answering that pending question if it doesn't itself look
    # like a brand-new, self-contained request (e.g. "OEE", "downtime for
    # TC-28"). Without this check, a stale pending_state left over from an
    # earlier, unrelated, never-completed flow (e.g. the user asked for
    # OEE on TC-28 but never supplied dates, then later just typed "OEE"
    # meaning a fresh question) would silently merge in TC-28 - reusing
    # machine context the user never mentioned in the new message.
    # This is deliberately NOT a routing decision (which backend function
    # to call is decided exclusively by the single LLM call in
    # llm/router.py) - it's a cheap, local, non-LLM signal used only to
    # decide whether to keep or discard session state, so it never costs
    # an extra LLM call.
    # EXCEPTION: a "multi_machine_choice" pending_state (section 6) is
    # specifically waiting on a reply built from this same signal
    # vocabulary - "compare" or a bare machine name like "VC-9" are the
    # two expected answers to "one machine at a time, or compare?" -
    # so this check must never discard that particular pending_state.
    if deterministic_selection:
        pending_state = None
    elif (pending_state and not pending_state.get("multi_machine_choice")
          and _looks_like_fresh_request(user_query, pending_state)):
        pending_state = None

    if pending_state:
        return _handle_pending_state_query(user_query, pending_state, date_shortcut, db_range, on_token, user_id=user_id)

    return _handle_fresh_query(user_query, chat_history, date_shortcut, db_range, on_token=on_token,
                               user_id=user_id, selection_override=deterministic_selection)


_OPEN_START = re.compile(
    r"\b(before|prior\s+to|until|till|up\s+to)\s+(?:the\s+)?(?:(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]+)\s+(\d{4})|"
    r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})|(\d{4})-(\d{2})-(\d{2}))\b", re.I)


def _open_start_range(user_query, db_range):
    """"... before 1 October 2026" / "until 2026-09-30": the recorded history start up to that date.

    "before D" ends the day before D; "until/up to D" includes D. Returns None when the phrase is absent,
    the date cannot be read, or no recorded history precedes it (the normal flow then reports that)."""
    m = _OPEN_START.search(user_query or "")
    if not m or not db_range.get("min_date"):
        return None
    if re.search(r"\b(from|between|since|after|starting)\b|\d{4}", (user_query or "")[:m.start()], re.I):
        return None                      # an explicit start was given ("from 1 March up to 31 March")
    months = {name.lower(): i for i, name in enumerate(_calendar.month_name) if name}
    months.update({name.lower(): i for i, name in enumerate(_calendar.month_abbr) if name})
    try:
        if m.group(2):
            day = _date(int(m.group(4)), months[m.group(3).lower()], int(m.group(2)))
        elif m.group(5):
            day = _date(int(m.group(7)), months[m.group(5).lower()], int(m.group(6)))
        else:
            day = _date(int(m.group(8)), int(m.group(9)), int(m.group(10)))
    except (KeyError, ValueError):
        return None
    if m.group(1).lower().startswith(("before", "prior")):
        day -= _timedelta(days=1)
    start = db_range["min_date"]
    start = start if isinstance(start, _date) else _date.fromisoformat(str(start)[:10])
    if day < start:
        return None
    end_cap = db_range.get("max_date")
    if end_cap:
        end_cap = end_cap if isinstance(end_cap, _date) else _date.fromisoformat(str(end_cap)[:10])
        day = min(day, end_cap)
    return {"start_date": start.isoformat(), "end_date": day.isoformat()}


def _deterministic_selection_reply(selection):
    """Direct answers that need no analytics function (see llm/analytics_patterns.py)."""
    kind = selection.get("deterministic")
    args = selection.get("arguments") or {}
    if kind == "shift_unsupported":
        from analytics.shift_analytics import SUPPORTED_METRICS
        from llm.answer_builder import METRIC_LABEL, and_list
        label = METRIC_LABEL.get(args.get("metric"), args.get("metric") or "this measure")
        reply = (f"{label[:1].upper() + label[1:]} is not calculated per shift. Shift-wise results are available "
                 f"for {and_list([METRIC_LABEL.get(m, m) for m in SUPPORTED_METRICS])}.")
        return _plain_reply(reply)
    if kind == "shift_configuration":
        try:
            rows = get_service().repo.shift_rows()
        except ManufacturingSourceUnavailable:
            raise
        except Exception:
            rows = None
        if not rows:
            return _error_response("The FactoryDB shift configuration could not be read.")
        from llm.answer_builder import and_list
        parts = []
        for r in rows:
            start, end = r["start"], r["end"]
            s = start.strftime("%H:%M") if hasattr(start, "strftime") else str(start)
            e = end.strftime("%H:%M") if hasattr(end, "strftime") else str(end)
            parts.append(f"shift {r['name']} from {s} to {e}")
        who = (f"{_machine_name_only(args['machine_id'])}, like every other machine," if args.get("machine_id")
               else "Every machine")
        reply = (f"{who} works to the {len(rows)} shifts configured in FactoryDB: " + and_list(parts) + ". "
                 "A shift that ends at or after midnight belongs to the production day on which it starts.")
        return {"intent": "manufacturing", "reply": reply, "needs_params": False, "needs_machine": False,
                "needs_dates": False, "missing_machine_params": [], "pending_state": None, "function_name": None,
                "raw_data": {"state": "SUCCESS", "data": {"shifts": [dict(r, start=str(r["start"]), end=str(r["end"]))
                                                                     for r in rows]}},
                "summary": "", "recommendations": [], "follow_ups": [], "error": False, "arguments": args}
    if kind == "erp_capabilities":
        reply = ("I can work with two ERP datasets that FactoryDB holds. The first is the imported production orders: "
                 "order number, material, operation, planned quantity and the ERP's own order status. The second is "
                 "the production tasks FactoryDB records when those orders are run: machine, planned date, execution "
                 "start and finish, produced quantity, rejected quantity with its reason, and task status.\n\n"
                 "From these I can list the orders and tasks of a machine for a period, compare planned with "
                 "produced quantity per task, show rejected quantities per task and show task statuses. I cannot "
                 "filter by order creation date, give order-level totals across operations, or trace a task to "
                 "individual machine counter readings, because FactoryDB records none of these links.")
        return {"intent": "manufacturing", "reply": reply, "needs_params": False, "needs_machine": False,
                "needs_dates": False, "missing_machine_params": [], "pending_state": None, "function_name": None,
                "raw_data": None, "summary": "", "recommendations": [], "follow_ups": [], "error": False,
                "arguments": {}}
    if kind == "placeholder_period":
        try:
            rng = get_db_date_range()
            span = (f" Recorded history runs from {rng['min_date']} to {rng['max_date']}."
                    if rng.get("min_date") and rng.get("max_date") else "")
        except ManufacturingSourceUnavailable:
            raise
        except Exception:
            span = ""
        if args.get("erp"):
            text = ("Please give the start and end dates for the orders (for example \"orders imported between "
                    "1 March 2026 and 31 March 2026\").")
        else:
            metric = args.get("metric") or "the metric"
            text = (f"Please name the machine and the start and end dates to analyse {metric} for; the assistant does not "
                    "pick a period on its own. To find periods with zero recorded production, ask for daily "
                    "production of a machine over a date range.")
        return _error_response(text + span)
    if kind == "which_machines":
        return _plain_reply(
            "Which machines do you mean? Only one machine has come up so far - please name the machines to compare "
            "in your question.")
    if kind == "maintenance_not_available":
        return _error_response(
            "I don't support maintenance analysis. You can ask about downtime and its reasons, alarms or setup "
            "time for a machine and period instead.")
    if kind == "unsupported_shift_metric":
        from analytics.shift_analytics import SUPPORTED_METRICS
        from llm.answer_builder import METRIC_LABEL, and_list
        metric = args.get("metric") or "this metric"
        available = and_list([METRIC_LABEL.get(m, m) for m in SUPPORTED_METRICS])
        return _error_response(
            f"Shift-wise {metric} is not available: the assistant has no verified FactoryDB per-shift calculation for "
            f"{metric}, and it does not split daily values between shifts. Shift-wise results are available for "
            f"{available}; {metric} can be shown for the machine over a period.")
    return _error_response("This request could not be handled.")


def _say_fetching(function_name, arguments):
    """The live status line while the data is read: "Getting OEE for HMC-2, 19 Nov 2026…" (no-op without a
    listener; never fails a request)."""
    from llm.pipeline_log import progress
    if not progress.active():
        return
    try:
        from dashboard.ui import analysis_label
        what = analysis_label(function_name, {})
    except Exception:
        what = "data"
    try:
        machines = [arguments[p] for p in MACHINE_PARAMS if arguments.get(p)] + list(arguments.get("machine_ids") or [])
        who = ", ".join(_machine_name_only(m) for m in machines[:3]) + (f" +{len(machines) - 3}" if len(machines) > 3
                                                                           else "")
        if arguments.get("all_authorized_machines") or len(machines) > 3:
            who = f"{len(machines)} machines"
        from llm.answer_builder import period_text
        when = period_text(arguments.get("start_date"), arguments.get("end_date")) if arguments.get("start_date") else ""
        detail = ", ".join(x for x in (who, when) if x)
        progress.doing(f"Getting {what}{' for ' + detail if detail else ''}…")
    except Exception:
        progress.doing("Getting data from FactoryDB…")


def _execute_and_respond(function_name, arguments, user_query="", on_token=None, db_range=None, pre_validated=False, user_id=None):
    """
    pre_validated=True means the caller (_handle_fresh_query /
    _handle_pending_state_query) has already, immediately before this
    call, confirmed all required parameters are present, validated the
    date range/format, confirmed any machine ID exists, AND confirmed
    machine authorization for user_id - so those checks are intentionally
    skipped here rather than repeated, avoiding both a redundant
    get_db_date_range() database round trip and duplicate validation work
    on every request. The dashboard's direct "Run Analysis" button path
    (dashboard/app.py) calls this function without pre-validating first,
    so it keeps the default (False) and still gets the full validation
    -  including authorization - below.

    user_id: the CURRENT authenticated user's ID (see
    backend/authorization.py), or None to skip authorization entirely -
    the default, so every pre-existing (pre-multi-user) caller of this
    function keeps working unchanged. The authenticated Streamlit app
    always supplies a real user_id.
    """
    if isinstance(arguments, dict) and "_also_functions" in arguments:
        return _execute_measure_list(function_name, arguments, user_query, db_range, pre_validated, user_id)
    if function_name == "get_plant_setup_time":
        # the same FactoryDB setup-time service with no machine named: every machine the user may see (answer, chart
        # and exports are the setup-time ones)
        function_name = "get_machine_setup_time"
        arguments = {k: v for k, v in (arguments or {}).items() if k != "machine_id"}
    if not pre_validated:
        missing_machine = get_missing_machine_params(function_name, arguments)
        missing_dates = get_missing_date_params(function_name, arguments)
        missing_all = get_missing_params(function_name, arguments)
        if missing_all:
            return _needs_params_response(function_name, arguments, missing_machine, missing_dates)

        if db_range is None:
            db_range = dict(get_db_date_range())
            db_range["reference_date"] = _application_reference_date()
            db_range["timezone"] = os.environ.get("MFGAI_PLANT_TIMEZONE") or None
            if db_range.get("min_date") is None:
                return _error_response("The FactoryDB database has no machine history yet.", arguments=arguments)
        validation_error = _validate_params(arguments, db_range, function_name)
        if validation_error:
            if "future dates" in validation_error.lower():
                return _future_date_response(function_name, arguments, validation_error)
            return _error_response(validation_error, arguments=arguments)

        machine_error = _validate_machine_existence(function_name, arguments)
        if machine_error:
            return _error_response(machine_error, arguments=arguments)

        authorization_error = _validate_machine_authorization(function_name, arguments, user_id)
        if authorization_error:
            return _error_response(authorization_error, arguments=arguments)

    # ranking has no single machine_id for the check above to catch -
    # restrict the candidate pool itself (see its own docstring). Safe
    # to call unconditionally (idempotent): when pre_validated=True the
    # caller already applied this upstream, and re-intersecting with the
    # same authorized set is a no-op.
    arguments = _apply_ranking_authorization_scope(function_name, arguments, user_id)
    if (function_name == "rank_machines_by_metric" and arguments.get("metric") == "rejection"
            and _REJECTION_RATE_WORDING.search(user_query or "")):
        # "which machine has the higher rejection rate": rejected / produced, not the rejected quantity
        arguments = dict(arguments, metric="rejection_rate")

    # log the selected function and its parameters before execution
    _log_function_selection(function_name, arguments)

    # Routing, resolution, and validation are all finished at this point -
    # print the "AI Pipeline" block now, immediately, and strictly before
    # the backend function runs or any response LLM call is made.
    _pipeline_set(
        function_name=function_name,
        resolved_parameters=dict(arguments),
        missing_parameters=[],
        validation_result="Valid",
        errors=None,
    )
    _print_ai_pipeline()

    # Only forward the parameters this backend function actually declares -
    # 'arguments' may also carry display-only tags (e.g. requested_metric,
    # used purely for response filtering) that calculate_oee() and friends
    # do not accept as keyword arguments.
    tool_args = {k: v for k, v in arguments.items() if k in ALL_DECLARED_PARAMS.get(function_name, [])}
    _pipeline_set(executed_function=function_name)
    if user_id is not None:
        _named = [tool_args[p] for p in MACHINE_PARAMS if tool_args.get(p)] + list(tool_args.get("machine_ids") or [])
        _audit_chatbot(user_id, _named, "allowed", reason=None if _named else "plant_scope", function=function_name)
    # Answer reuse (llm/answer_reuse.py): only now - after validation and authorization - is a recent answer for the
    # same user and the same resolved request looked up; B (same text) returns the whole answer, A (same meaning)
    # skips only the backend.
    reuse_key = answer_reuse.meaning_key(user_id, function_name, arguments) if answer_reuse.enabled(user_id) else None
    if reuse_key:
        hit = answer_reuse.get_response(reuse_key, user_query)
        if hit:
            calculated_at, response = hit
            print(f"[TIMING] Backend: {answer_reuse.describe(calculated_at)} - whole answer")
            _print_ai_function_selection(function_name, tool_args)
            response = answer_reuse.with_calculated_note(response, calculated_at)
            if on_token and response.get("reply"):
                on_token(response["reply"])
            return response
    reused = answer_reuse.get_result(reuse_key) if reuse_key else None
    if reused:
        calculated_at, result = reused
        print(f"[TIMING] Backend: {answer_reuse.describe(calculated_at)}")
    else:
        _say_fetching(function_name, tool_args)
        with _stage("Backend", pipeline_key="Backend"):
            # the signed-in user goes to every analysis; llm/tool_executor.py passes it on to those that use it. A
            # separate list here once missed get_shift_analytics, whose shift-wise production then ran without a user and
            # was refused as "not authorized".
            result = execute_tool(function_name, tool_args, user_id=user_id)
        calculated_at = time.time()
    reuse_ttl = (answer_reuse.ttl_seconds(tool_args, result, (db_range or {}).get("reference_date")
                                          or _application_reference_date())
                 if reuse_key and answer_reuse.reusable_result(result) else 0)
    if reuse_ttl and not reused:
        answer_reuse.put_result(reuse_key, result, reuse_ttl)

    # Backend execution just finished - print the separate "AI Function
    # Selection" block now, per spec, distinct from the AI Pipeline block
    # above and from the [TIMING] summary printed at the very end.
    _print_ai_function_selection(function_name, tool_args)

    if result.get("status") == "no_data" or str(result.get("state") or "").upper() == "NO_DATA":
        # Missing data is stated exactly as the backend established it (never re-worded by the LLM, never zero).
        result = dict(result, status="error", state="NO_DATA")
    if result.get("status") == "error":
        _pipeline_set(validation_result=f"backend error: {result.get('message')}", errors=result.get("message"))
        response = _tool_error_response(function_name, arguments, result, user_query)
    else:
        response = _tool_success_response(function_name, arguments, result, user_query, on_token)
    if reuse_ttl:
        answer_reuse.put_response(reuse_key, user_query, response, calculated_at, reuse_ttl)
    return answer_reuse.with_calculated_note(response, calculated_at) if reused else response


# AUTHENTICATED PRODUCTION ENTRY POINTS
# process_query() and _execute_and_respond() above are the internal
# pipeline core: they accept user_id=None and, in that case, skip
# machine authorization entirely (see _validate_machine_authorization's
# docstring) - this is what keeps every pre-existing test and internal/
# script caller working unchanged.
# The two functions below are the ONLY functions dashboard/app.py (the
# real, end-user-facing production surface) is allowed to call. They
# REQUIRE a real, truthy user_id and fail closed - returning an explicit
# access-denied response - if one is missing, BEFORE the internal
# pipeline is ever reached at all. This is the "separate internal
# unrestricted function from authenticated production entry point"
# architecture: a caller can never accidentally reach protected machine
# data through these two functions without a verified user_id, no matter
# what user_id defaults to further down the call stack.

def _is_authorized(user_id, machine_id):
    """Fail-closed wrapper: an unexpected error while checking authorization is a DENIAL. A FactoryDB outage is not an
    authorization result and propagates to become the controlled outage reply."""
    from backend.authorization import is_machine_authorized
    try:
        return bool(is_machine_authorized(user_id, machine_id))
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        logging.getLogger("mfgai.security").exception("authorization check failed; denying")
        return False


def _unauthenticated_pipeline_allowed():
    """The internal pipeline (no user) exists for automated tests only. It is DENIED unless the environment explicitly
    sets MFGAI_ALLOW_UNAUTHENTICATED_PIPELINE=1 (fail-closed, U-12)."""
    return os.environ.get("MFGAI_ALLOW_UNAUTHENTICATED_PIPELINE") == "1"


def _audit_chatbot(user_id, machine_ids, outcome, reason=None, function=None):
    """Record a chatbot allow/deny decision. Auditing never breaks a request."""
    try:
        from backend import security
        security.audit_chatbot_access(user_id, machine_ids, outcome, reason=reason, function=function)
    except Exception:
        logging.getLogger("mfgai.security").exception("chatbot audit failed")


def _access_denied_response():
    return {
        "intent": "access_denied",
        "reply": "Access denied: no authenticated user was found for this request.",
        "needs_params": False,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": None,
        "function_name": None,
        "raw_data": None,
        "summary": "",
        "recommendations": [],
        "follow_ups": [],
        "arguments": {},
        "error": True,
    }


def _plain_reply(text):
    return {"intent": "conversational", "reply": text, "needs_params": False, "needs_machine": False,
            "needs_dates": False, "missing_machine_params": [], "pending_state": None,
            "recommendations": [], "follow_ups": []}


def _early_reply(user_query):
    """Questions MFGAI answers honestly without routing: empty input, predictions, comparisons missing a machine."""
    q = (user_query or "").strip()
    if not q:
        return _plain_reply("Ask me about a machine's OEE, utilization, production, downtime, rejections, setup "
                            "time or alarms - for example \"OEE for VC-9 last week\".")
    if re.search(r"\b(predict\w*|forecast\w*|projection|will\s+(?:produce|make|run)|next\s+(?:week|month)'?s?\s+exact|"
                 r"\d+\s*%\s*certain\w*|guarantee\w*)\b", q, re.I):
        return _plain_reply("I can't predict future production or guarantee a figure - I only report what FactoryDB "
                            "has recorded. I can show recorded history instead, such as recent daily or weekly output "
                            "for that machine, which you could use as a guide.")
    if re.search(r"\b(compare|comparison|versus|vs\.?)\b", q, re.I):
        from llm.function_selector import extract_machine_mentions
        ids = extract_machine_mentions(q, allow_fallback_span=False)
        if len(ids) == 1:
            name = _machine_name_only(ids[0])
            label = name if name.casefold() == ids[0].casefold() else f"{name} ({ids[0]})"
            tokens = {ids[0].casefold(), name.casefold()}
            mentions = sum(len(re.findall(re.escape(t), q, re.I)) for t in tokens if t)
            if mentions >= 2:
                return _plain_reply(f"That compares {label} with itself. Which other machine should I compare it with?")
            if re.search(r"\b(with|against|vs\.?|versus|and)\s*(?:another\s+machine|a\s+machine|\W*)$", q, re.I) \
                    or re.search(r"\banother\s+machine\b", q, re.I):
                return _plain_reply(f"Which machine should I compare {label} with? Tell me the second machine and "
                                    "I'll keep the same period.")
    return None


def _unknown_machine_note(user_query):
    """(note, question to answer): the note names machines written in the question that FactoryDB does not have
    (with the closest configured name); the question to answer is the question without them, or None when no
    machine that does exist is left. (None, question) when every named machine exists."""
    from llm.answer_builder import and_list
    try:
        unknown = get_resolver().unknown_names(user_query)
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        return None, user_query
    if not unknown:
        return None, user_query
    remaining = user_query
    for written, _closest in unknown:
        token = re.escape(written)
        remaining = (re.sub(r"\s*(?:,|\band\b|&|\bor\b)\s*" + token + r"\b", "", remaining, count=1, flags=re.I)
                     if re.search(r"(?:,|\band\b|&|\bor\b)\s*" + token, remaining, re.I)
                     else re.sub(token + r"\s*(?:,|\band\b|&|\bor\b)?\s*", "", remaining, count=1, flags=re.I))
    remaining = re.sub(r"\s{2,}", " ", remaining).strip()
    names = and_list([w.upper() for w, _ in unknown])
    closest = [f"{w.upper()}: {c}" for w, c in unknown if c]
    hint = (f" The closest configured name{'s are' if len(closest) > 1 else ' is'} "
            + and_list([c.split(': ', 1)[1] if len(closest) == 1 else c for c in closest]) + "." if closest else "")
    single = len(unknown) == 1
    try:
        others = extract_machine_mentions(remaining, allow_fallback_span=False)
    except Exception:
        others = []
    if not others:
        return (f"There is no machine called {names} in FactoryDB.{hint} Ask again with the machine's configured name."
                if single else f"There are no machines called {names} in FactoryDB.{hint} Ask again with the "
                "machines' configured names."), None
    return (f"There is no machine called {names} in FactoryDB, so it is not included.{hint}" if single
            else f"There are no machines called {names} in FactoryDB, so they are not included.{hint}"), remaining


_MACHINE_ID_TEXT = re.compile(r"(?<![A-Za-z0-9])_[A-Z0-9]{8,}(?![A-Za-z0-9])")
_MACHINE_ID_IN_BRACKETS = re.compile(r"\s*\(\s*(_[A-Z0-9]{8,})\s*\)")


def hide_machine_ids(text):
    """Text for users without internal machine IDs: "HMC -2 (_FACTORY00001D01M01)" -> "HMC -2", and a bare ID ->
    the machine's name. An ID with no known name is kept (it is then the only way to tell the machine)."""
    if not isinstance(text, str) or "_" not in text:
        return text

    def bracketed(m):
        mid = m.group(1)
        name = _machine_name_only(mid)
        if not name or name == mid:
            return m.group(0)
        before = text[max(0, m.start() - len(name) - 6):m.start()]
        return "" if name.casefold() in before.casefold() else (" " if m.start() else "") + f"({name})"

    out = _MACHINE_ID_IN_BRACKETS.sub(bracketed, text)

    def bare(m):
        name = _machine_name_only(m.group(0))
        return name if name and name != m.group(0) else m.group(0)
    return _MACHINE_ID_TEXT.sub(bare, out)


def _for_users(response):
    """What the user sees: the data system's internal brand replaced by neutral wording and the product name
    (branding.py - the single place where both are configured), and no internal machine IDs in the text. Only the
    text is changed (reply, summary, recommendations): the result data keeps its IDs for charts, exports and
    follow-up questions."""
    from branding import neutral_deep
    if not isinstance(response, dict):
        return response
    out = neutral_deep(response)
    for key in ("reply", "summary"):
        if isinstance(out.get(key), str):
            out[key] = hide_machine_ids(out[key])
    if isinstance(out.get("recommendations"), list):
        out["recommendations"] = [hide_machine_ids(r) for r in out["recommendations"]]
    return out


def _neutral_tokens(on_token):
    """The streaming callback with the same user-facing wording as the final answer."""
    if not on_token:
        return on_token
    from branding import neutral
    return lambda text: on_token(neutral(text))


def process_query_for_user(user_query, user_id, chat_history=None, pending_state=None, on_token=None):
    result = _process_query_for_user(user_query, user_id, chat_history, pending_state, _neutral_tokens(on_token))
    waiting_for = (pending_state or {}).get("function")
    if user_id and isinstance(result, dict) and waiting_for and waiting_for in (
            (result.get("pending_state") or {}).get("function"), result.get("function_name")):
        # the typed reply answered the waiting part of a mixed question: the next queued part is asked now
        result = continue_queued_parts(result, pending_state, user_id=user_id)
    return _for_users(result)


def _process_query_for_user(user_query, user_id, chat_history=None, pending_state=None, on_token=None):
    """
    THE authenticated production entry point for a chat query. Requires a
    real, truthy user_id - fails closed with an explicit access-denied
    response if one is missing, without touching the internal pipeline,
    the router, or any backend function at all. dashboard/app.py must
    call this, never process_query() directly, for any real end-user
    request.
    """
    if not user_id:
        return _access_denied_response()
    user_query = user_query if isinstance(user_query, str) else ("" if user_query is None else str(user_query))
    early = None if pending_state else _early_reply(user_query)
    if early:
        return early
    # A named machine that FactoryDB does not have is reported, never swapped for a similar one; the rest of the
    # question is answered for the machines that do exist.
    unknown_note, asked_query = _unknown_machine_note(user_query) if not pending_state else (None, user_query)
    if unknown_note and asked_query is None:
        return _plain_reply(unknown_note)
    response = process_query(
        asked_query, chat_history=chat_history, pending_state=pending_state,
        on_token=on_token, user_id=user_id,
    )
    if unknown_note and isinstance(response, dict):
        response = dict(response, reply=f"{unknown_note}\n\n{response.get('reply') or ''}".strip())
        if response.get("summary"):
            response["summary"] = f"{unknown_note}\n\n{response['summary']}"
    # A question waiting for its period (or machine) keeps its own wording, so the answer given after the user picks
    # a date is still the answer to THAT question (e.g. "which component is lowest"), not a generic one.
    new_pending = response.get("pending_state") if isinstance(response, dict) else None
    if isinstance(new_pending, dict) and new_pending.get("function") and not new_pending.get("user_query"):
        original = (pending_state or {}).get("user_query") if isinstance(pending_state, dict) else None
        new_pending["user_query"] = original or user_query
    return response


def execute_and_respond_for_user(function_name, arguments, user_id, user_query="", on_token=None, db_range=None,
                                 pending_state=None):
    """
    THE authenticated production entry point for the dashboard's direct
    "Run Analysis" button path. Same fail-closed contract as
    process_query_for_user() above - requires a real, truthy user_id.
    ``pending_state``: the picker this run answers; its queued mixed-question parts are asked next.
    """
    if not user_id:
        return _access_denied_response()
    result = _execute_and_respond(
        function_name, arguments, user_query, _neutral_tokens(on_token),
        db_range=db_range, pre_validated=False, user_id=user_id,
    )
    return _for_users(continue_queued_parts(result, pending_state, user_id=user_id))


_DETERMINISTIC_LAYOUT_FUNCTIONS = {"calculate_oee", "get_machine_downtime", "get_machine_setup_time",
                                   "investigate_machine_performance", "compare_machine_analytics",
                                   "rank_machines_by_metric"}


def _tool_error_response(function_name, arguments, result, user_query=""):
    """Build a response for a non-success tool state without discarding partial data."""
    is_partial = str(result.get("state") or "").upper() == "PARTIAL"
    reply = f"⚠️ {result.get('message', 'Analysis failed. Please try again.')}"
    built = None
    if is_partial and isinstance(result.get("data"), (dict, list)) and result["data"]:
        # A partial result still answers the question from its recorded values: the question-aware answer leads
        # with the finding and states the coverage limitation once, inside the answer (no separate banner).
        built = _question_aware_answer(function_name, arguments, result, result["data"], user_query)
    if built:
        reply = built
    elif is_partial and isinstance(result.get("data"), (dict, list)) and result["data"]:
        # Partial results still carry verified values (e.g. rejected quantity without a rate): show them, in the
        # same deterministic layout as a complete result where one exists (OEE percentages, downtime hours...).
        body = None
        fleet_result = isinstance(result.get("data"), dict) and isinstance(result["data"].get("machines"), dict)
        if function_name in _DETERMINISTIC_LAYOUT_FUNCTIONS and not fleet_result:
            try:
                body = generate_response(function_name, arguments, result, "")[0]
            except Exception:
                body = None
        reply += "\n\n" + (body or _deterministic_data_answer(function_name, arguments, result))
    return {
        "intent": "manufacturing",
        "reply": reply,
        "needs_params": False,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": None,
        "function_name": function_name,
        "raw_data": result,
        "summary": "",
        "recommendations": [],
        "follow_ups": [],
        "arguments": arguments,
        # PARTIAL uses legacy status="error" but contains valid available
        # data. Keep the UI on its structured state path so it can label and
        # render those records instead of taking the terminal error branch.
        "error": not is_partial
    }


def _tool_success_response(function_name, arguments, result, user_query="", on_token=None):
    """Build the final response shape for a successfully executed tool call."""
    # add display names alongside raw machine IDs for readability
    result = _enrich_with_display_names(result)

    # The backend only ever returns structured analytics (result/data above).
    # Every user-facing sentence is
    # generated here, in exactly ONE LLM call that receives the user's
    # actual question plus the structured data and returns both the
    # conversational reply and any recommendations in a single inference.
    with _stage("Result Formatting and Response Generation", pipeline_key="Result Formatting and Response Generation"):
        summary, recs = generate_response(function_name, arguments, result, user_query, on_token)

    # (the counting method is not named in production answers: the answer explains differences in plain words)

    follow_ups = FOLLOW_UPS.get(function_name, [])

    return {
        "intent": "manufacturing",
        "reply": summary,
        "needs_params": False,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": None,
        "function_name": function_name,
        "raw_data": result,
        "summary": summary,
        "recommendations": recs,
        "follow_ups": follow_ups,
        "arguments": arguments,
        "error": False
    }


def _enrich_with_display_names(result):
    """
    Add machine_display_name fields alongside machine_id in result data
    for human-readable reports: the configured machine name.
    """
    resolver = get_resolver()
    data = result.get("data")
    if not data:
        return result

    def _enrich_record(record):
        if not isinstance(record, dict):
            return record
        enriched = dict(record)
        for key in ("machine_id",):
            if key in enriched and enriched[key]:
                mid = enriched[key]
                display_key = "machine_display_name"
                enriched[display_key] = resolver.get_display_name(mid)
        return enriched

    if isinstance(data, dict):
        data = _enrich_record(data)
        for key, val in data.items():
            if isinstance(val, list):
                data[key] = [_enrich_record(r) for r in val]
        result = dict(result)
        result["data"] = data
    elif isinstance(data, list):
        result = dict(result)
        result["data"] = [_enrich_record(r) for r in data]

    return result


# Topic modules split out of this file; their names are re-exported so existing imports keep working.
from llm.pipeline_log import (  # noqa: E402,F401
    _FUNCTION_METRIC, _FUNCTION_SCOPE, _MACHINE_PARAM_KEYS, _PARAMETER_DISPLAY_ORDER,
    _QUERY_INTENT_LABELS, _ROUTE_INTENT_LABELS, _detect_metric_and_scope, _format_parameters,
    _format_status, _log_backend_field_count, _pipeline_add_timing, _pipeline_ctx,
    _pipeline_intent_label, _pipeline_machines, _pipeline_parameter_source_lines, _pipeline_set,
    _pipeline_start, _print_ai_function_selection, _print_ai_pipeline, _print_timing,
    _stage,
)
from llm.reply_text import (  # noqa: E402,F401
    _BANNED_SUMMARY_PHRASES, _BANNED_SUMMARY_WORDS, _BANNED_SUMMARY_WORD_PATTERNS, _DANGLING_LINE_ENDINGS,
    _DOWNTIME_FUNCTIONS, _DOWNTIME_REASON_FIELD, _LEADING_ENUM_RE, _RECOMMENDATION_HEADING_RE,
    _ROOT_CAUSE_UNKNOWN_REPLY, _SENTENCE_END_RE, _SUMMARY_HEADING_RE,
    _finalize_complete_summary, _is_complete_recommendation_line, _parse_combined_reply, _parse_recommendation_reply,
    _sanitize_summary, _why_query_missing_root_cause,
)
from llm.conversation import (  # noqa: E402,F401
    _CONVERSATIONAL_FALLBACK, _CONVERSATIONAL_GUIDANCE, _OUT_OF_SCOPE_REPLIES, _REFUSAL_INTENTS,
    _build_conversational_prompt, generate_conversational_response,
)


# Topic modules split out of this file; their names are re-exported so existing imports keep working.
from llm.prompt_data import (  # noqa: E402,F401
    _COMPARE_COLUMNS, _MACHINE_ID_FIELD_LABELS, _PERCENT_KEY_HINTS, _PROMPT_SKIP_KEYS,
    _REPLY_NUMBER_RE, _SENTENCE_LABEL_FIXES, _compact_data_for_prompt, _compact_list_field,
    _compact_record_lines, _compact_scalar, _comparison_answer, _deterministic_data_answer,
    _downtime_answer, _duration_text, _duration_unit, _humanize_key,
    _investigation_answer, _machine_field_line, _resolve_machine_display, _sentence_label,
    _source_numbers, _ungrounded_reply_numbers, _value_phrases,
)
from llm.response_prompt import (  # noqa: E402,F401
    _ACTION_ADVICE_PATTERN, _ANALYSIS_FACTUAL_RULE, _ANSWER_STYLE_BY_INTENT, _ANSWER_STYLE_COMMON_TAIL,
    _EXPLICIT_ADVICE_REQUEST_PATTERN, _EXPLICIT_DATE_RANGE_PATTERN, _FULL_DATASET_PATTERN,
    _LEADING_PREPOSITION_PATTERN, _MACHINE_REF_RULE, _MONTH_NAMES, _MONTH_RANGE_PATTERN, _NATURAL_TONE_RULE,
    _NO_JARGON_RULE, _RECOMMENDATION_SECTION_RULE,
    _RELATIVE_PERIOD_PATTERN, _SENTENCE_SPLIT_RE, _SINGLE_MONTH_PATTERN, _TIME_SCOPE_PATTERNS,
    _YES_NO_PATTERN, _answer_style_rule,
    _build_response_prompt, _detect_query_intent, _detect_time_scope_phrase,
    _split_sentences, _time_scope_rule,
)
from llm.ranking_reply import (  # noqa: E402,F401
    _ORDINAL_LABELS, _RANKING_GROUNDING_RULE, _RANKING_METRIC_LABELS, _RANKING_METRIC_UNITS,
    _UNIT_WORDS, _format_ranking_reply, _format_ranking_reply_core, _format_ranking_value,
    _ranking_facts_for_prompt, _ranking_summary, _ranking_unit_mismatch, generate_ranking_response,
)
from llm.date_params import (  # noqa: E402,F401
    _OPTIONAL_DATE_FILTER_FUNCTIONS, _PRODUCTION_FUNCTIONS, _TREND_WORDS,
    _application_reference_date, _apply_undated_period_default, _contextual_date_range, _default_production_method,
    _future_date_response, _machine_complete_dataset_range, _production_order_date_basis, _production_order_date_basis_prompt,
    _production_output_date_basis, _production_output_date_basis_prompt, _query_has_date_expression, _resolve_dates_from_query,
    _validate_params, undated_period_policy,
)


# Topic modules split out of this file; their names are re-exported so existing imports keep working.
from llm.response_generation import (  # noqa: E402,F401
    _MULTI_CALL_LABELS, _humanized, _machine_name_only, _question_aware_answer,
    generate_multi_response, generate_response,
)
from llm.request_scope import (  # noqa: E402,F401
    _named_machines_selection,
    _ambiguous_status_selection,
    FOLLOW_UPS, MACHINE_SCOPE_TYPES, SCOPE_LABELS, SCOPE_SELECTION_TYPES,
    _ASKABLE_METRIC_NAMES, _FAMILY_STATUS_WORDS, _FOLLOWUP_OPENER, _FRESH_REQUEST_SIGNAL_PATTERN,
    _FRESH_TOPIC_SIGNAL_PATTERN, _PAST_STATUS_WORDS, _PLANT_FUNCTION_FOR, _PLANT_SCOPED_FUNCTIONS,
    _ambiguous_machine_message, _ambiguous_machine_missing, _apply_machine_family, _apply_ranking_authorization_scope,
    _asked_utilization, _early_authorization_check, _family_selection, _log_function_selection,
    _log_pipeline, _looks_like_fresh_request, _machine_function_for_query, _metric_clarification,
    _metric_plant_function, _plant_scope_from_context, _plant_scoped, _requires_scope_selection,
    _resolve_machine_params, _scope_selection_response, _status_history_selection, _validate_machine_authorization,
    _validate_machine_existence, get_missing_date_params, get_missing_machine_params, get_missing_params,
)
from llm.standard_responses import (  # noqa: E402,F401
    _METRIC_DISPLAY_LABEL, _PROMPT_FIELD_ALLOWLIST, _SUMMARY_MAX_ROWS, _check_same_machine,
    _error_response, _needs_machine_choice_response, _needs_params_response, _non_manufacturing_response,
    _period_comparison_response, _prune_fields, _trim_for_llm_context,
)
from llm.question_choices import (  # noqa: E402,F401
    ENGLISH_ONLY_REPLY, MULTI_ANALYTICS_REPLY, SHIFT_MEASURE_OPTIONS, _CAPABILITY_LABEL, _SHIFT_COMPARE_WORDS,
    _SHIFT_PAIR, _answer_mixed, _chosen_option, _is_non_english,
    _mixed_plan, _run_chosen_option, _shift_measure_choice, continue_queued_parts,
)
from llm.measure_plans import (  # noqa: E402,F401
    MAX_SHIFT_SECTIONS, _MEASURE_SCOPE_KEYS, _REJECTION_RATE_WORDING, _answer_machines_plan,
    _answer_measure_list, _answer_shift_plan, _combined_measure_response, _execute_measure_list,
    _measure_arguments, _measure_list_plan, _not_per_shift_note, _not_per_shift_sentence,
    _plant_when_every_machine, _with_measure_list, _with_note,
)
