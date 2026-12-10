"""Dates in a question: period resolution, the complete-dataset default, production date bases,
future/out-of-range handling and parameter validation."""
from __future__ import annotations

import re
from backend.manufacturing_source import get_service
from llm.date_resolver import COMPLETE_DATASET_PATTERNS
from llm.date_resolver import _extract_explicit_dates
from llm.date_resolver import application_today
from llm.date_resolver import requests_custom_range
from llm.date_resolver import resolve_date_range
from llm.date_resolver import resolve_dates
from llm.date_resolver import validate_date_range
from llm.function_selector import _has_contextual_reference
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

def _resolve_dates_from_query(user_query, arguments, db_range):
    """
    Resolve dates from the user's query.

    Priority:
    1. Natural language dates (April, May, April to May, Complete Dataset) -
       these always override any partial or incorrect dates the LLM extracted.
    2. Explicit dates (2026-04-01, 01/04/2026)
    3. Existing arguments (only if nothing new was found)
    """

    args = dict(arguments)

    explicit_dates = _extract_explicit_dates(user_query)
    resolution = resolve_date_range(
        user_query,
        db_range["min_date"],
        db_range["max_date"],
        reference_date=db_range.get("reference_date"),
        timezone=db_range.get("timezone"),
        context_date=args.get("start_date") or args.get("end_date"),
    )
    resolved = ({"start_date": resolution.start_date, "end_date": resolution.end_date}
                if resolution.validation_status in {"valid", "future"} and resolution.start_date else None)

    if requests_custom_range(user_query):
        if resolution.resolution_type == "explicit_range" and resolved:
            args["start_date"] = resolved["start_date"]
            args["end_date"] = resolved["end_date"]
        elif len(explicit_dates) >= 2 and resolved:
            args["start_date"] = resolved["start_date"]
            args["end_date"] = resolved["end_date"]
        elif len(explicit_dates) == 1:
            args["start_date"] = explicit_dates[0]
            args.pop("end_date", None)
        elif resolved:
            # A natural date period such as "custom range in April" is
            # complete user input; a bare "custom range" is not.
            args["start_date"] = resolved["start_date"]
            args["end_date"] = resolved["end_date"]
        else:
            args.pop("start_date", None)
            args.pop("end_date", None)
        return args

    # a range word only opens a range when a date follows it ("from 2026-11-06", "until 6 November"); "trace a task to
    # shop-floor output on 2026-11-06" names one day
    range_words = bool(re.search(r"\b(from|between|until|through|thru|till|to)\s+(?:\w+\s+){0,2}?\d",
                                 user_query, re.IGNORECASE))
    if len(explicit_dates) == 1 and range_words and resolution.resolution_type == "explicit_date":
        # A one-ended range remains incomplete. Do not turn it into a
        # one-day interval or preserve a guessed endpoint from the router.
        endpoint = explicit_dates[0]
        args.pop("start_date", None)
        args.pop("end_date", None)
        if re.search(r"\b(until|through|thru|till)\b", user_query, re.IGNORECASE) and not re.search(r"\b(from|between)\b", user_query, re.IGNORECASE):
            args["end_date"] = endpoint
        else:
            args["start_date"] = endpoint
        return args

    if resolved:
        # replace both dates together - never merge with partially extracted ones
        args["start_date"] = resolved["start_date"]
        args["end_date"] = resolved["end_date"]
        return args

    if len(explicit_dates) == 2:
        args["start_date"] = explicit_dates[0]
        args["end_date"] = explicit_dates[1]

    elif len(explicit_dates) == 1:
        args["start_date"] = explicit_dates[0]
        args["end_date"] = explicit_dates[0]
    elif not _has_contextual_reference(user_query):
        # No date in this message means no date from a stale router/context
        # payload. Only an explicit backward reference licenses reuse.
        args.pop("start_date", None)
        args.pop("end_date", None)

    return args


def _production_output_date_basis(user_query):
    if re.search(r"\bplanned?\s+date\b|\bplan(?:ned)?\s+dates?\b", user_query, re.I):
        return "planned_date"
    if re.search(r"\bexecution\s+start\b|\bstart\s+of\s+execution\b", user_query, re.I):
        return "execution_start"
    if re.search(r"\bexecution\s+finish\b|\bfinish\s+of\s+execution\b|\bcompletion\s+date\b", user_query, re.I):
        return "execution_finish"
    return None


def _production_order_date_basis(user_query):
    has_date_filter = bool(re.search(
        r"\b(from|between|after|before|since|during|on|in)\b|"
        r"\b\d{1,2}[-/]\d{1,2}[-/]\d{4}\b|\b\d{4}-\d{1,2}-\d{1,2}\b", user_query, re.I))
    if has_date_filter and re.search(r"\b(created?|creation)\b", user_query, re.I):
        return "order_created"
    if re.search(r"\b(completed|completion)\b", user_query, re.I):
        return "execution_finish"
    if re.search(r"\b(planned|scheduled|plan date|schedule date)\b", user_query, re.I):
        return "planned_date"
    if re.search(r"\b(execution start|started|start of execution)\b", user_query, re.I):
        return "execution_start"
    return None


def _production_output_date_basis_prompt(function_name, arguments):
    # Production-output records always have a date axis: an explicitly named one, else
    # factory_data.orders.DEFAULT_OUTPUT_DATE_BASIS. There is nothing to ask the user.
    return None


def _production_order_date_basis_prompt(function_name, arguments):
    # A dated task request that names no date axis uses the same default as production-output records
    # (factory_data.orders.DEFAULT_OUTPUT_DATE_BASIS); the answer states it. There is nothing to ask the user.
    if (function_name == "get_production_order_progress" and arguments.get("start_date")
            and arguments.get("end_date") and not arguments.get("date_basis")):
        from factory_data.orders import DEFAULT_OUTPUT_DATE_BASIS
        arguments["date_basis"] = DEFAULT_OUTPUT_DATE_BASIS
    return None


def _machine_complete_dataset_range(user_query, arguments, db_range, function_name=None):
    """Use the selected machine's verified history bounds for production full-history requests."""
    if function_name == "get_production_output":
        return db_range, None
    if not arguments.get("machine_id"):
        return db_range, None
    complete_requested = any(re.search(pattern, str(user_query or "").casefold())
                             for pattern in COMPLETE_DATASET_PATTERNS)
    resolved_scope = resolve_date_range(
        user_query, db_range.get("min_date"), db_range.get("max_date"),
        reference_date=db_range.get("reference_date"), timezone=db_range.get("timezone"),
    )
    has_concrete_date_scope = (resolved_scope.validation_status != "unresolved"
                               and resolved_scope.resolution_type != "complete_dataset")
    # Only questions with established whole-history semantics default to the machine's own recorded span (not the
    # fleet span); every other undated analysis asks the user for the period (undated_period_policy).
    production_request = undated_period_policy(function_name, user_query) == "complete"
    if not complete_requested and (not production_request or has_concrete_date_scope):
        return db_range, None
    if complete_requested and has_concrete_date_scope:
        return db_range, None
    if not complete_requested and arguments.get("start_date") and arguments.get("end_date"):
        # the period is already set (a follow-up such as "and for the day before?" carries the shifted dates):
        # an undated production question defaults to the whole history, an already-dated one does not
        return db_range, None
    machine_range = _core().get_machine_db_date_range(arguments["machine_id"])
    if not machine_range.get("min_date") or not machine_range.get("max_date"):
        if machine_range.get("reason_code") == "NO_ROWS":
            # Verified case (VC-38): the machine is configured but FactoryDB never recorded history for it.
            # That is missing data, not a failed lookup and not a zero result.
            return db_range, (f"No machine history has been recorded in FactoryDB for {_core()._resolve_machine_display(arguments['machine_id'])}, "
                              "so there is no complete dataset to analyse. This is missing data, not a zero result. "
                              f"{machine_range.get('message') or ''} [NO_ROWS]")
        reason = machine_range.get("message") or "no historical coverage was returned for this machine"
        return db_range, ("The complete history of the selected machine could not be determined: "
                          f"{reason} [{machine_range.get('reason_code') or 'NO_COVERAGE'}]")
    scoped = dict(db_range)
    scoped.update({"min_date": machine_range["min_date"], "max_date": machine_range["max_date"]})
    arguments["start_date"], arguments["end_date"] = scoped["min_date"], scoped["max_date"]
    return scoped, None


def _application_reference_date():
    """Use FactoryDB's configured/database clock; only fall back to configured local time."""
    try:
        repo = get_service().repo
        return repo.server_now().date()
    except Exception:
        return application_today()


def _future_date_response(function_name, arguments, validation_error):
    """Do not run future historical queries; reopen existing date controls."""
    cleared = dict(arguments)
    cleared.pop("start_date", None)
    cleared.pop("end_date", None)
    response = _core()._needs_params_response(function_name, cleared, _core().get_missing_machine_params(function_name, cleared),
                                      _core().get_missing_date_params(function_name, cleared),
                                      override_reply=validation_error)
    # The period picked next is answered as a recorded result for that period, never in the original question's
    # forecast wording ("what WILL the OEE be tomorrow" must not become "tomorrow's OEE will be 47%").
    if isinstance(response.get("pending_state"), dict):
        response["pending_state"]["user_query"] = _core()._NATURAL_QUESTION_BY_FUNCTION.get(
            function_name, "Show the recorded results for the chosen period.")
    return response


_PRODUCTION_FUNCTIONS = {
    "get_production_summary", "get_plant_production_summary", "get_machine_production_summary",
}


def _default_production_method(function_name, arguments):
    """Use the FactoryDB Production screen unless a method was explicitly supplied.

    Also gives production-output record requests their default date axis when none was named.
    """
    if function_name == "get_production_output" and not arguments.get("date_basis"):
        from factory_data.orders import DEFAULT_OUTPUT_DATE_BASIS
        return {**arguments, "date_basis": DEFAULT_OUTPUT_DATE_BASIS}
    if (function_name == "get_production_order_progress" and not arguments.get("date_basis")
            and arguments.get("start_date") and arguments.get("end_date")):
        from factory_data.orders import DEFAULT_OUTPUT_DATE_BASIS
        return {**arguments, "date_basis": DEFAULT_OUTPUT_DATE_BASIS}
    if function_name not in _PRODUCTION_FUNCTIONS:
        return arguments
    resolved = dict(arguments)
    if not resolved.get("calculation_method"):
        resolved["calculation_method"] = "production_screen"
    return resolved


def _query_has_date_expression(user_query, db_range):
    """
    True when the user's raw query text names ANY recognizable date or
    date range (explicit date, month name, "this/last month", "complete
    dataset", etc) - the same detection _resolve_dates_from_query itself
    relies on. False means the user gave no date at all, which is the
    one case the undated-period default below is allowed to act on.
    """
    if requests_custom_range(user_query):
        return True
    if resolve_dates(user_query, db_range["min_date"], db_range["max_date"],
                     reference_date=db_range.get("reference_date"), timezone=db_range.get("timezone")):
        return True
    return bool(_extract_explicit_dates(user_query))


def _contextual_date_range(user_query, chat_history, db_range):
    """Return the immediately preceding analytical result's date pair only
    for an explicit follow-up reference that contains no new date scope.

    Chat history is supplied by the current UI session; this does not read
    persistent conversation storage. The first prior analytical result is
    authoritative: if it has no valid complete date pair, do not fall back
    to an older result and accidentally revive stale scope.
    """
    if not _has_contextual_reference(user_query) or _query_has_date_expression(user_query, db_range):
        return None

    from datetime import date

    for turn in reversed(chat_history or []):
        if turn.get("role") != "assistant":
            continue
        result = turn.get("result")
        if not isinstance(result, dict) or not result.get("function_name"):
            continue
        arguments = result.get("arguments") or {}
        start, end = arguments.get("start_date"), arguments.get("end_date")
        if not start or not end:
            return None
        try:
            start_date = date.fromisoformat(str(start))
            end_date = date.fromisoformat(str(end))
        except (TypeError, ValueError):
            return None
        if end_date < start_date:
            return None
        return {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()}
    return None


# Undated rankings ask for a period like every other dated analysis since 20 Nov 2026 (an undated ranking ran over
# ~1,400 days x 37 machines); a follow-up ranking ("among them ...") keeps the previous period.
_OPTIONAL_DATE_FILTER_FUNCTIONS = {"get_production_order_progress", "get_production_output"}

# Wording that asks for a development over time: such a question needs a reporting period chosen by the user.
_TREND_WORDS = re.compile(r"\b(trends?|trending|daily|weekly|monthly|per\s+(?:day|week|month)|by\s+(?:day|week|month)|"
                          r"each\s+(?:day|week|month)|over\s+time|history\s+of)\b", re.I)


def undated_period_policy(function_name, user_query):
    """What an undated question means, decided once for every function (2026-11-06 product decision).

    "complete"  established reporting semantics without a period: total/overall production (its whole recorded
                history). Rankings ask since 20 Nov 2026.
    "optional"  the function takes no period or treats it as an optional filter (current status, ERP listings).
    "ask"       every other date-dependent analysis: the user chooses the period (interactive date selection);
                MFGAI never picks one silently.
    """
    takes_dates = "start_date" in _core().ALL_DECLARED_PARAMS.get(function_name, [])
    if not takes_dates or function_name in _OPTIONAL_DATE_FILTER_FUNCTIONS:
        return "optional"
    if function_name in _PRODUCTION_FUNCTIONS:
        return "ask" if _TREND_WORDS.search(user_query or "") or re.search(
            r"\bshifts?\b|shift[- ]?wise", user_query or "", re.I) else "complete"
    return "ask"


def _apply_undated_period_default(function_name, arguments, user_query, db_range,
                                  preserve_context_dates=False):
    """
    The period of a question that names none, following undated_period_policy:
    "ask" removes dates the Router may have guessed so the date controls are shown; total/overall production
    ("complete") uses the complete dataset (or the machine's own range already supplied); "optional" functions
    keep their arguments. When the user DID name a date (e.g. "in April") the arguments are kept as they are.
    """
    if undated_period_policy(function_name, user_query) == "ask":
        # The user chooses the period (interactive date selection). Dates the Router may have guessed for a question
        # that names none are removed, so the date controls are shown instead of a silently chosen period.
        if _query_has_date_expression(user_query, db_range) or (
                preserve_context_dates and arguments.get("start_date") and arguments.get("end_date")):
            return arguments
        cleared = dict(arguments)
        cleared.pop("start_date", None)
        cleared.pop("end_date", None)
        return cleared
    if function_name in _PRODUCTION_FUNCTIONS:
        if _query_has_date_expression(user_query, db_range):
            return arguments
        if arguments.get("start_date") and arguments.get("end_date"):
            # _machine_complete_dataset_range has already supplied a
            # machine-specific range where a single machine was requested.
            return arguments
        resolved = dict(arguments)
        resolved["start_date"] = db_range.get("min_date")
        resolved["end_date"] = db_range.get("max_date")
        return resolved
    # "optional": no period, or an optional filter - ERP order / output listings without dates list all records
    return arguments


def _validate_params(arguments, db_range, function_name=None):
    """
    Validate all provided parameters in priority order:
    1. Date format
    2. Natural language conversion (already done before this call)
    3. Database date range
    4. Logical date order
    5. Machine ID validity
    Returns an error message string, or None if all valid.
    """
    start = arguments.get("start_date")
    end = arguments.get("end_date")

    if function_name == "get_production_output" and arguments.get("date_basis") is not None and arguments.get("date_basis") not in {
            "planned_date", "execution_start", "execution_finish", "record_period"}:
        return "Production-output date_basis must be planned_date, execution_start, execution_finish, or record_period."
    if function_name == "get_production_order_progress" and arguments.get("date_basis") is not None and arguments.get("date_basis") not in {
            "planned_date", "execution_start", "execution_finish", "order_created", "record_period"}:
        return "Production-task date_basis must be planned_date, execution_start, execution_finish, or order_created."
    if function_name == "get_production_order_progress" and (start or end):
        if not start or not end:
            return "Provide both start_date and end_date for production-task date filtering."
        if arguments.get("date_basis") is None:
            return "Choose planned_date, execution_start, or execution_finish for the production-task date filter."
        try:
            from datetime import date as _date
            s, e = _date.fromisoformat(str(start)[:10]), _date.fromisoformat(str(end)[:10])
        except (TypeError, ValueError):
            return "Production-task dates must be valid ISO calendar dates (YYYY-MM-DD)."
        if e < s:
            return "The production-task end date precedes its start date."
        return None
    if function_name == "get_production_output" and (start or end):
        if not start or not end:
            return "Provide both start_date and end_date."
        if arguments.get("date_basis") is None:
            return "Choose planned_date, execution_start, or execution_finish for the production-output date filter."
        else:
            # Output records have three independent date axes; manufacturing
            # history bounds cannot validate their coverage.
            try:
                from datetime import date as _date
                s, e = _date.fromisoformat(str(start)[:10]), _date.fromisoformat(str(end)[:10])
            except (TypeError, ValueError):
                return "Production-output dates must be valid ISO calendar dates (YYYY-MM-DD)."
            if e < s:
                return "The production-output end date precedes its start date."
            return None

    if start and end:
        error = validate_date_range(start, end, db_range["min_date"], db_range["max_date"],
                                    reference_date=db_range.get("reference_date"),
                                    timezone=db_range.get("timezone"))
        if error:
            return error

    return None
