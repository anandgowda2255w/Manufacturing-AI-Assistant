"""Who and what a request covers: machine-wise vs plant-wide scope, missing parameters, machine existence and
authorization, plant scoping, machine families and machine-name resolution."""
from __future__ import annotations

import logging
import re
import uuid
from backend.manufacturing_source import ManufacturingSourceUnavailable
from constants import ALL_AUTHORIZED_MACHINES_KEY
from constants import SCOPE_ANALYSIS_TYPES
from llm.conversation_context import previous_results
from llm.function_schemas import FUNCTION_SCHEMAS
from llm.function_selector import _has_contextual_reference
from llm.function_selector import _has_plant_scope
from llm.pipeline_log import _detect_metric_and_scope
from llm.pipeline_log import _pipeline_set
from llm.pipeline_log import _print_ai_pipeline
from llm.prompt_data import _resolve_machine_display
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

FOLLOW_UPS: dict = {}  # follow-up action buttons were removed from the UI

# Derived from constants.SCOPE_ANALYSIS_TYPES (the single source of truth
# shared with llm/ambiguity.py and dashboard/ui.py) rather than being
# hand-duplicated here. This is what previously caused the "buttons don't
# render" bug: this dict had a "recommendation" entry that dashboard/ui.py's
# AMBIGUOUS_FUNCTION_MAP did not, so the dashboard would ask the
# machine-wise/plant-wide question but had nothing to render buttons from.
SCOPE_SELECTION_TYPES = {
    entry["plant_function"]: selection_type
    for selection_type, entry in SCOPE_ANALYSIS_TYPES.items()
}
# alias of get_production_summary (llm/function_schemas.py): same plant-vs-machine question
SCOPE_SELECTION_TYPES["get_plant_production_summary"] = "production"
# machine-wise function -> its scope type: a machine analysis asked with no machine and no plant words asks the
# machine-wise / plant-wide question first instead of a bare "which machine?"
MACHINE_SCOPE_TYPES = {entry["machine_function"]: selection_type
                       for selection_type, entry in SCOPE_ANALYSIS_TYPES.items()}

# A message that continues the previous answer ("and ...", "what about ...", "same for ...").
_FOLLOWUP_OPENER = re.compile(r"^\s*(?:and|also|what\s+about|how\s+about|same\b|now\b)", re.I)

SCOPE_LABELS = {
    selection_type: entry["label"]
    for selection_type, entry in SCOPE_ANALYSIS_TYPES.items()
}

# Cheap, local, non-LLM signal used ONLY to decide whether an incoming
# message should discard a still-pending clarification instead of
# answering it (see _process_query_impl). This is session bookkeeping,
# not routing - which backend function to call is decided exclusively by
# the single LLM call in llm/router.py.
_FRESH_REQUEST_SIGNAL_PATTERN = re.compile(
    r"\b(oee|downtime|rejection|production|maintenance|compare|comparison|"
    r"recommendation|recommendations|scrap|defect|efficiency|breakdown)\b",
    re.IGNORECASE,
)


_FRESH_TOPIC_SIGNAL_PATTERN = re.compile(
    r"\b(oee|downtime|rejection|production|maintenance|compare|comparison|"
    r"recommendation|recommendations|scrap|defect|efficiency|breakdown)\b",
    re.IGNORECASE,
)


def _looks_like_fresh_request(user_query: str, pending_state=None) -> bool:
    # A pending request that is still missing its machine asked "which machine?": a reply that only
    # names a machine ("TC-28") answers it. Only a new topic makes it a fresh request.
    if pending_state and (pending_state.get("awaiting_machine") or get_missing_machine_params(
            pending_state.get("function"), pending_state.get("arguments") or {})):
        return bool(_FRESH_TOPIC_SIGNAL_PATTERN.search(user_query))
    if _FRESH_REQUEST_SIGNAL_PATTERN.search(user_query):
        return True
    try:
        return bool(_core().extract_machine_mentions(user_query, allow_fallback_span=False))
    except Exception:
        return False


def _log_function_selection(function_name: str | None, arguments: dict | None = None, reason: str | None = None):
    """
    Record the AI-selected function/parameters (or the reason none was
    selected) into this request's AI Pipeline log. No console output on
    its own - see _pipeline_print(), called once at the end of
    process_query().
    """
    metric, scope = _detect_metric_and_scope(function_name, arguments)
    _pipeline_set(function_name=function_name, metric=metric, scope=scope)
    if arguments:
        _pipeline_set(resolved_parameters=arguments)
    if reason:
        _pipeline_set(validation_result=reason)


def _log_pipeline(user_query, intent=None, function_name=None, extracted=None,
                  resolved=None, validation=None, missing=None,
                  executed=None, elapsed=None, errors=None):
    """
    Record this request's routing/validation state into the current AI
    Pipeline log context. No console output on its own - see
    _pipeline_print(), called once at the end of process_query().
    """
    metric, scope = _detect_metric_and_scope(function_name, resolved or extracted or {})
    validation_result = errors or (
        f"missing parameters: {missing}" if missing else validation
    )
    _pipeline_set(
        user_query=user_query,
        intent=intent,
        metric=metric,
        scope=scope,
        function_name=function_name,
        raw_parameters=extracted,
        resolved_parameters=resolved,
        validation_result=validation_result,
        missing_parameters=missing or [],
        errors=errors,
    )


def _plant_scoped(arguments):
    """A plant-wide request (scope="plant", e.g. plant shift analytics) needs no single machine."""
    return str((arguments or {}).get("scope") or "").lower() == "plant"


def get_missing_params(function_name, arguments):
    required = _core().REQUIRED_PARAMS.get(function_name, [])
    return [p for p in required if not arguments.get(p) and not (p in _core().MACHINE_PARAMS and _plant_scoped(arguments))]


def get_missing_machine_params(function_name, arguments):
    required = _core().REQUIRED_PARAMS.get(function_name, [])
    return [p for p in required if p in _core().MACHINE_PARAMS and not arguments.get(p) and not _plant_scoped(arguments)]


def get_missing_date_params(function_name, arguments):
    required = _core().REQUIRED_PARAMS.get(function_name, [])
    return [p for p in required if p in _core().DATE_PARAMS and not arguments.get(p)]


def _requires_scope_selection(function_name, user_query, arguments):
    """
    Broad downtime/rejection/production requests need a plant-vs-machine
    choice before backend function selection is considered final.
    """
    if function_name not in SCOPE_SELECTION_TYPES:
        return False
    if _has_plant_scope(user_query):
        return False
    # A concrete list of resolved machines is already a machine-wise scope.
    # In particular, explicit comparisons arrive as machine_ids, which are
    # intentionally separate from the single-machine picker parameters.
    if arguments.get("machine_ids"):
        return False
    return not any(arguments.get(p) for p in _core().MACHINE_PARAMS)


def _plant_scope_from_context(selection, user_query, chat_history):
    """True when this message continues a plant-wide answer ("what about last week?", "and the downtime for the
    same period?"): the scope was already chosen, so it is kept instead of asked again. A full new question with
    no machine and no plant words ("what is the OEE last week?") is not a follow-up and is asked again."""
    from llm.conversation_context import _families
    prev = previous_results(chat_history, 1)
    if not prev or prev[0].get("function_name") not in SCOPE_SELECTION_TYPES:
        return False
    if _has_contextual_reference(user_query) or _FOLLOWUP_OPENER.match(user_query or ""):
        return True
    from llm.conversation_context import PERIOD_CARRYING_CONTEXTS
    if (selection or {}).get("context") in PERIOD_CARRYING_CONTEXTS:
        return True                     # built from the previous plant-wide answer
    # "last week?" repeats the previous analysis; "what is the OEE last week?" names its metric: a new question
    return (selection or {}).get("context") == "period_followup" and not _families(user_query)


# Display names of the schema "metric" values a user can ask about directly (llm/function_schemas.py).
_ASKABLE_METRIC_NAMES = {"oee": "OEE", "production": "production", "downtime": "downtime", "rejection": "rejections",
                         "setup": "setup time", "alarm": "alarm history",
                         "status": "current machine status"}


def _asked_utilization(query):
    """The FactoryDB utilisation figure a question asks for ("effective utilization of HMC-2"), else None."""
    from llm.analytics_patterns import UTILIZATION_FAMILY, metrics_in
    return next((m for m in metrics_in(query) if m in UTILIZATION_FAMILY), None)


def _machine_function_for_query(user_query):
    """The single-machine function for the one metric family a question names, from the function schemas."""
    from llm.conversation_context import _families
    families = _families(user_query)
    if len(families) != 1:
        return None
    family = next(iter(families))
    if family in SCOPE_ANALYSIS_TYPES:
        return SCOPE_ANALYSIS_TYPES[family]["machine_function"]
    return next((s["name"] for s in FUNCTION_SCHEMAS
                 if s.get("metric") == family and str(s.get("scope", "")).startswith("machine")), None)


def _metric_clarification():
    """Fixed clarification built from the metrics the schemas actually support (no free model text)."""
    from llm.answer_builder import and_list
    supported = [_ASKABLE_METRIC_NAMES[m] for m in dict.fromkeys(s.get("metric") for s in FUNCTION_SCHEMAS)
                 if m in _ASKABLE_METRIC_NAMES]
    return ("Which measure do you mean? I can report " + and_list(supported)
            + " for one machine or the whole plant, over a period you choose.")


def _metric_plant_function(user_query):
    """(plant function, plant named) for a one-metric question that names no machine, else (None, False).
    Used when the router could not complete the request."""
    from llm.conversation_context import _families
    families = _families(user_query) & set(SCOPE_ANALYSIS_TYPES)
    if len(families) != 1:
        return None, False
    try:
        if _core().extract_machine_mentions(user_query, allow_fallback_span=False):
            return None, False
    except Exception:
        return None, False
    return SCOPE_ANALYSIS_TYPES[families.pop()]["plant_function"], _has_plant_scope(user_query)


def _scope_selection_response(function_name, arguments):
    selection_type = SCOPE_SELECTION_TYPES[function_name]
    label = SCOPE_LABELS.get(selection_type, "Analysis")
    # Keep the required date keys in the pending/API payload even when the
    # user has not supplied them yet. This preserves the stable argument
    # shape used by the UI while None continues to mean "missing" during
    # validation and resumption.
    pending_arguments = dict(arguments)
    for param in get_missing_date_params(function_name, pending_arguments):
        pending_arguments.setdefault(param, None)
    pending_state = {
        "selection_required": True,
        "selection_type": selection_type,
        "function": None,
        "arguments": pending_arguments,
        "_nonce": uuid.uuid4().hex,
    }
    _pipeline_set(
        function_name=function_name,
        resolved_parameters=dict(pending_arguments),
        missing_parameters=[],
        validation_result="Scope selection required (machine-wise vs plant-wide)",
    )
    _print_ai_pipeline()
    return {
        "intent": "manufacturing",
        "reply": "Would you like the machine-wise analysis or the plant-wide analysis?",
        "needs_params": True,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": pending_state,
        "arguments": pending_arguments,
        "recommendations": [],
        "follow_ups": [],
        "error": False,
    }


def _validate_machine_existence(function_name, arguments):
    """
    Validate that every machine ID already present in arguments actually
    exists in the dataset.

    Returns an error message string if any machine ID is invalid, or None
    if all provided machine IDs are valid (or no machine ID was supplied yet).

    Must be called right after machine resolution, before asking for any
    other missing parameters.
    """
    resolver = _core().get_resolver()
    valid_machines = resolver.all_machines()
    valid_ids = {m["machine_id"] for m in valid_machines}
    machine_param_names = [p for p in _core().REQUIRED_PARAMS.get(function_name, []) if p in _core().MACHINE_PARAMS]
    if function_name == "get_current_machine_status":
        machine_param_names = ["machine_id"]
    if function_name == "get_machine_setup_time":
        machine_param_names = ["machine_id"]

    for param in machine_param_names:
        raw_val = arguments.get(param)
        if not raw_val:
            continue  # not supplied yet - will be asked for later

        mid = str(raw_val).upper()
        if mid not in valid_ids:
            if re.match(r"^M[A-Z0-9]*\d+[A-Z0-9]*$", mid):
                return f"Machine {raw_val} does not exist in the database."
            return f"Machine '{raw_val}' does not exist in the database."

    # compare_machine_analytics' machine_ids is a list, not a single
    # REQUIRED_PARAMS entry (it's optional - None means plant-wide) - so
    # it needs its own existence check here rather than the loop above.
    machine_ids = arguments.get("machine_ids")
    if machine_ids:
        for raw_val in machine_ids:
            mid = str(raw_val).upper()
            if mid not in valid_ids:
                if re.match(r"^M[A-Z0-9]*\d+[A-Z0-9]*$", mid):
                    return f"Machine {raw_val} does not exist in the database."
                return f"Machine '{raw_val}' does not exist in the database."

    return None


def _early_authorization_check(user_query, user_id):
    """
    Lightweight, non-LLM security fast-path - an OPTIMIZATION ONLY, never
    the authoritative check (that remains _validate_machine_authorization,
    called unconditionally deep in the normal pipeline for every query
    that reaches it, exactly as before).

    Runs BEFORE the Classifier LLM, the Router LLM, or any backend call:
    if the CURRENT query's literal text explicitly names one or more real
    machine IDs (via extract_machine_mentions - the same, already-proven
    text-only extractor the context-contamination guards in
    llm/function_selector.py use, so this inherits their exact "only the
    current message's own literal text, never chat history" boundary for
    free) and the user is not authorized for one of them, deny
    immediately - there is no reason to spend ~95 seconds of LLM
    inference on a request that is going to be rejected regardless of
    which function or machine-scope the router would have chosen.

    Deliberately conservative in every direction that could otherwise
    change behavior for a query that ISN'T an obvious, explicit-machine
    denial:
      - No machine named in the current text (a ranking question like
        "which machine has highest downtime", or a purely contextual
        follow-up like "which one has higher downtime?") -> returns None,
        the full pipeline decides everything exactly as before.
      - A named token that doesn't match any REAL machine ID (e.g. a
        malformed "M9999") -> skipped here, so the normal pipeline still
        produces the correct "does not exist" message instead of an
        incorrect "not authorized" one - existence must never be
        confused with authorization.
      - user_id is None (the internal/test pipeline - see
        _validate_machine_authorization's docstring for why that's
        deliberate elsewhere in this file) -> returns None unconditionally,
        matching that same internal-pipeline permissiveness exactly,
        never a stricter rule of its own.
      - Every explicitly-named real machine IS authorized -> returns
        None; this function only ever short-circuits toward a denial
        that the authoritative check would reach anyway, never toward
        skipping work for a query that will succeed.

    Returns an error response dict (see _error_response) to deny
    immediately, or None to proceed with the normal pipeline unchanged.
    """
    if user_id is None:
        return None

    mentioned = _core().extract_machine_mentions(user_query, allow_fallback_span=False)
    if not mentioned:
        return None

    resolver = _core().get_resolver()
    valid_ids = {m["machine_id"] for m in resolver.all_machines()}

    from backend.authorization import is_machine_authorized

    for machine_id in mentioned:
        mid = str(machine_id).upper()
        if mid not in valid_ids:
            continue  # not a real machine - let the normal pipeline report "does not exist"
        if not _core()._is_authorized(user_id, mid):
            print("[TIMING] Query Classification: SKIPPED (early authorization failure)")
            print("[TIMING] Router: SKIPPED (early authorization failure)")
            print("[TIMING] Response: SKIPPED (early authorization failure)")
            _core()._audit_chatbot(user_id, [mid], "denied", reason="not_authorized")
            return _core()._error_response(f"You are not authorized to access machine {mid}.")

    return None


#: tools that aggregate over machines without naming one: scoped to the user's authorized machines
_PLANT_SCOPED_FUNCTIONS = frozenset({"get_oee_analytics", "get_downtime_analytics", "get_rejection_analytics",
                                     "get_production_summary", "get_plant_production_summary"})
_PLANT_SCOPED_FUNCTIONS = _PLANT_SCOPED_FUNCTIONS | {"get_current_machine_status"}
_PLANT_SCOPED_FUNCTIONS = _PLANT_SCOPED_FUNCTIONS | {"get_machine_setup_time"}
_PLANT_SCOPED_FUNCTIONS = _PLANT_SCOPED_FUNCTIONS | {"get_production_output"}
_PLANT_SCOPED_FUNCTIONS = _PLANT_SCOPED_FUNCTIONS | {"get_data_coverage"}
_PLANT_SCOPED_FUNCTIONS = _PLANT_SCOPED_FUNCTIONS | {"get_status_history"}


def _apply_ranking_authorization_scope(function_name, arguments, user_id):
    """
    Ranking (rank_machines_by_metric) has no single machine_id
    parameter for _validate_machine_authorization's per-param
    loop to check - by design, a ranking question can legitimately span
    every machine. That means authorization for ranking must be enforced
    a different way: by restricting the CANDIDATE POOL the backend is
    even allowed to rank over, not by rejecting a specific machine ID
    (there may not be one to reject).

    Intersects any existing machine_ids scope (e.g. a contextual-subset
    "among them" restriction from llm/function_selector.py) with this
    user's authorized set; if there was no prior scope, this becomes the
    authorization scope directly - so an unauthorized machine can never
    appear in a ranking result or be used to compute "top"/"the winner",
    regardless of the UI. user_id=None (internal/test pipeline caller)
    is left untouched, matching every other authorization check in this
    module - see _validate_machine_authorization's docstring for why.

    compare_machine_analytics' "compare all machines" case (machine_ids
    explicitly None - decided entirely by the LLM Router itself, see
    llm/router.py) needs the identical treatment: with
    no specific machines named, the candidate pool itself must be
    restricted to this user's authorized machines, exactly like a
    plant-wide ranking. This is only reached when machine_ids is None -
    named machines already went through _validate_machine_authorization's
    per-machine reject-on-unauthorized check above, which must never be
    silently downgraded into a filter for an explicit request.
    """
    if user_id is None:
        return arguments
    if function_name == "get_current_machine_status":
        arguments = dict(arguments)
        if arguments.get("machine_id"):
            # A single-machine request must never inherit a fleet scope from
            # earlier routing or pending state.
            arguments.pop("machine_ids", None)
            return arguments
        if arguments.get("machine_ids") is not None:
            # Explicit multi-machine requests are validated individually
            # before this function and must stay limited to that list.
            return arguments
    if function_name in ("get_machine_setup_time", "get_status_history") and arguments.get("machine_id"):
        return arguments
    if function_name == "rank_machines_by_metric":
        pass
    elif function_name == "compare_machine_analytics" and arguments.get("machine_ids") is None:
        pass
    elif function_name in _PLANT_SCOPED_FUNCTIONS:
        # plant-wide totals/averages must cover ONLY the machines this user may access (U-12)
        pass
    else:
        return arguments

    from backend.authorization import get_authorized_machine_ids

    try:
        authorized_ids = {str(m).upper() for m in get_authorized_machine_ids(user_id)}
    except ManufacturingSourceUnavailable:
        raise
    except Exception:                      # cannot establish the scope -> nothing is authorized (fail-closed)
        logging.getLogger("mfgai.security").exception("authorization scope lookup failed; denying")
        authorized_ids = set()
    arguments = dict(arguments)
    existing = arguments.get("machine_ids")
    if existing is not None:
        scoped = sorted({str(m).upper() for m in existing} & authorized_ids)
    else:
        scoped = sorted(authorized_ids)
    arguments["machine_ids"] = scoped
    # Display-only marker for reports: the scope is every machine this user may access, so exports say
    # "whole plant (N machines)" instead of listing each name. Recomputed on every call, never carried over;
    # not a declared parameter, so it is never forwarded to the backend function.
    if scoped and len(scoped) == len(authorized_ids):
        arguments[ALL_AUTHORIZED_MACHINES_KEY] = True
    else:
        arguments.pop(ALL_AUTHORIZED_MACHINES_KEY, None)
    return arguments


def _validate_machine_authorization(function_name, arguments, user_id):
    """
    Server-side machine authorization (see backend/authorization.py for
    the actual policy). Checked separately from, and after,
    _validate_machine_existence: a machine ID can be perfectly real and
    still off-limits to THIS user. Never skip this because a machine ID
    "looks fine" - it came from user/session/UI input and is untrusted
    until this check passes.

    IMPORTANT - this is an INTERNAL PIPELINE function, not the
    authenticated production entry point. The `if user_id is None: return
    None` bypass below is a deliberate, explicitly-scoped exception that
    exists ONLY here, one call-site layer above the actual security
    primitive - it lets llm.assistant.process_query()/_execute_and_respond()
    keep working for every pre-existing (pre-multi-user) direct/internal/
    test caller that never passes a user_id at all, without having to
    rewrite the 150+ pre-existing tests that call this pipeline directly.
    backend.authorization.is_machine_authorized() itself is, and must stay,
    FAIL-CLOSED for user_id=None - this bypass is intentionally NOT
    implemented by relaxing that primitive, precisely so no other, future
    caller of the primitive can ever silently inherit an "allow on
    missing identity" behavior by accident.

    The actual authenticated, fail-closed production entry points are
    process_query_for_user() and execute_and_respond_for_user() below,
    which REQUIRE a real user_id and refuse outright (before this
    function - before this whole pipeline - is ever reached) if one is
    missing. dashboard/app.py (the only real end-user-facing caller)
    calls those, never process_query()/_execute_and_respond() directly.

    Returns an error message string if any machine ID in arguments is
    not authorized for user_id, or None if all are (or none were
    supplied yet, or user_id is None - internal/test pipeline caller).
    """
    if user_id is None:
        return None

    from backend.authorization import is_machine_authorized

    machine_param_names = [p for p in _core().REQUIRED_PARAMS.get(function_name, []) if p in _core().MACHINE_PARAMS]
    if function_name == "get_current_machine_status":
        machine_param_names = ["machine_id"]
    if function_name == "get_machine_setup_time":
        machine_param_names = ["machine_id"]
    for param in machine_param_names:
        raw_val = arguments.get(param)
        if not raw_val:
            continue
        mid = str(raw_val).upper()
        if not _core()._is_authorized(user_id, mid):
            _core()._audit_chatbot(user_id, [mid], "denied", reason="not_authorized", function=function_name)
            return f"You are not authorized to access machine {raw_val}."

    # compare_machine_analytics names specific machines via machine_ids
    # (a list, not a REQUIRED_PARAMS entry - see the loop above), each of
    # which must individually be authorized. "Compare all machines"
    # (machine_ids=None) is scoped separately, after this check, by
    # _apply_ranking_authorization_scope's compare_machine_analytics
    # handling below - never by silently allowing an unauthorized named
    # machine through.
    machine_ids = arguments.get("machine_ids")
    if machine_ids:
        for raw_val in machine_ids:
            mid = str(raw_val).upper()
            if not _core()._is_authorized(user_id, mid):
                _core()._audit_chatbot(user_id, [mid], "denied", reason="not_authorized", function=function_name)
                return f"You are not authorized to access machine {raw_val}."

    return None


# machine function -> its plant-wide function (the one that takes a list of machines)
_PLANT_FUNCTION_FOR = {e["machine_function"]: e["plant_function"] for e in SCOPE_ANALYSIS_TYPES.values()}


_FAMILY_STATUS_WORDS = re.compile(r"\b(status|state|running|idle|offline|working|stopped|in\s+alarm)\b", re.I)
_NAMED_AFTER = re.compile(r"\b(?:of|for|is|on)\s+(?:machine\s+)?([A-Za-z][\w-]*)\b", re.I)


_COMPARE_OR_RANK = re.compile(r"\b(compare|comparison|versus|vs\.?|rank\w*|highest|lowest|best|worst|most|least|top|"
                              r"which\s+(?:one|machine))\b", re.I)
# machine-only analyses with no comparison function: several named machines run on the plant-wide version limited
# to exactly those machines (alarm records and setup time per machine)
_MULTI_MACHINE_PLANT = {"alarm": "get_alarm_analytics", "setup": "get_plant_setup_time"}


def _named_machines_selection(user_query):
    """Several named machines in one question ("status of HMC-2, TC-28 and VC-9", "alarms of TC-28 and VC-9
    yesterday"): every named machine is answered. Status (current or for a past period) and the machine-only
    analyses run for exactly those machines; OEE, downtime, rejections and production keep their per-machine
    comparison. Unknown names were already reported and removed (process_query_for_user)."""
    from llm.function_selector import _HISTORICAL_STATE_RE, _PERIOD_WORD_RE
    from llm.conversation_context import _families
    q = user_query or ""
    if _COMPARE_OR_RANK.search(q):
        return None
    try:
        ids = list(dict.fromkeys(_core().extract_machine_mentions(q, allow_fallback_span=False)))
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        return None
    if len(ids) < 2:
        return None
    families = _families(q)
    status_words = _FAMILY_STATUS_WORDS.search(q) and not (families - {"alarm"})
    if status_words:
        past = _HISTORICAL_STATE_RE.search(q) or _PERIOD_WORD_RE.search(q)
        function_name = "get_status_history" if past else "get_current_machine_status"
    elif len(families) == 1 and next(iter(families)) in _MULTI_MACHINE_PLANT:
        function_name = _MULTI_MACHINE_PLANT[next(iter(families))]
    else:
        return None
    # display only: answers say "the selected machines", never "the plant"
    return {"intent": "manufacturing", "function": function_name,
            "arguments": {"machine_ids": ids, "selected_machines": True}}


def _ambiguous_status_selection(user_query):
    """Current status of a name that matches several machines ("status of TC"): picked before the routing models, so
    the user is always asked which machine (never a different reading of the same question)."""
    from llm.function_selector import _HISTORICAL_STATE_RE, _PERIOD_WORD_RE
    q = user_query or ""
    if not _FAMILY_STATUS_WORDS.search(q) or _HISTORICAL_STATE_RE.search(q) or _PERIOD_WORD_RE.search(q):
        return None
    from llm.conversation_context import _families
    if _families(q) - {"alarm"}:
        return None                                       # a measure is named: the normal flow answers it
    try:
        resolver = _core().get_resolver()
        for match in _NAMED_AFTER.finditer(q):
            word = match.group(1)
            if word.lower() in {"the", "all", "every", "each", "machine", "machines", "plant", "my", "a"}:
                continue
            machine_id, candidates = resolver.id_from_name_or_id(word)
            if not machine_id and len(candidates) >= 2:
                return {"intent": "manufacturing", "function": "get_current_machine_status",
                        "arguments": {"machine_id": word}}
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        return None
    return None


def _family_selection(user_query):
    """The analysis for a question about a machine family as a group ("status of VC machines", "OEE of all TC last
    week"), picked before the router so the family is never mistaken for a missing machine or scope. None when the
    question names no family, or names a family with no single measure (the normal flow then asks)."""
    try:
        if not _core().get_resolver().family_in_text(user_query):
            return None
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        return None
    from llm.function_selector import _HISTORICAL_STATE_RE, _PERIOD_WORD_RE
    function_name = _machine_function_for_query(user_query)
    if not function_name and _FAMILY_STATUS_WORDS.search(user_query or ""):
        past = _HISTORICAL_STATE_RE.search(user_query) or _PERIOD_WORD_RE.search(user_query)
        function_name = "get_status_history" if past else "get_current_machine_status"
    if not function_name:
        return None
    return {"intent": "manufacturing", "function": function_name, "arguments": {}}


# "yesterday's status of HMC-2", "status of all machines last week", "was TC-28 running on 12 Nov": past status
_PAST_STATUS_WORDS = re.compile(r"\b(status|state|states|running|idle|offline|stopped)\b", re.I)


def _status_history_selection(user_query):
    """A status question about a past period (a period or date is named) is answered from the recorded status
    history - time running, idle, in alarm and offline - never with the current state or another analysis."""
    from llm.conversation_context import _families
    from llm.function_selector import _PERIOD_WORD_RE
    q = user_query or ""
    if not _PAST_STATUS_WORDS.search(q) or _families(q) - {"status_history", "status"}:
        return None
    if not (_PERIOD_WORD_RE.search(q) or re.search(r"\btoday\b", q, re.I)):
        return None
    if re.search(r"\b(right\s+now|currently|current|at\s+the\s+moment|live)\b", q, re.I):
        return None
    if re.search(r"\b(why|reasons?|causes?)\b|\bnot\s+(?:running|working)\b", q, re.I):
        return None                     # "why was it not running in April" asks for downtime reasons
    try:
        mentions = _core().extract_machine_mentions(q, allow_fallback_span=False)
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        mentions = []
    arguments = {"machine_id": mentions[0]} if len(mentions) == 1 else (
        {"machine_ids": mentions} if mentions else {})
    return {"intent": "manufacturing", "function": "get_status_history", "arguments": arguments}


def _apply_machine_family(function_name, arguments, user_query, user_id=None):
    """(function, arguments, error) for a question about a machine family as a group ("status of VC machines",
    "OEE of all TC last week"): the analysis runs for every machine of that family the user may access - a
    machine-only analysis switches to its plant-wide function limited to those machines. A bare prefix ("status of
    VC") is not a family request; it stays ambiguous and asks which machine."""
    try:
        family = _core().get_resolver().family_in_text(user_query)
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        return function_name, arguments, None
    if not family:
        return function_name, arguments, None
    prefix, members = family
    ids = [m["machine_id"] for m in members]
    if user_id is not None:
        ids = [mid for mid in ids if _core()._is_authorized(user_id, mid)]
    if not ids:
        return function_name, arguments, f"None of the {prefix} machines is available to your account."
    target = function_name
    if "machine_ids" not in _core().ALL_DECLARED_PARAMS.get(target, []):
        target = _PLANT_FUNCTION_FOR.get(function_name)
        if not target or "machine_ids" not in _core().ALL_DECLARED_PARAMS.get(target, []):
            names = ", ".join(m["machine_name"] for m in members)
            return function_name, arguments, (
                f"This analysis is available for one machine at a time, not for a group. There are {len(members)} "
                f"{prefix} machines: {names}. Which one do you mean?")
    resolved = {k: v for k, v in (arguments or {}).items() if k not in ("machine_id", "machine_ids")}
    resolved["machine_ids"] = ids
    resolved["machine_family"] = prefix              # display only: "VC machines (15)" in answers and exports
    _pipeline_set(context_note=f"machine family {prefix}: {len(ids)} machines")
    return target, resolved, None


def _ambiguous_machine_message(raw_val, candidates):
    """The question asked when a machine name matches several machines. A bare family prefix ("VC") says how many
    machines start with it and how to ask for all of them."""
    raw = str(raw_val).strip()
    # the configured name; get_display_name adds the internal ID only when two machines share a name
    names = "\n".join(f"{idx}. {_resolve_machine_display(c['machine_id']) or c['machine_name']}"
                      for idx, c in enumerate(candidates, start=1))
    prefix = re.fullmatch(r"[A-Za-z]+", raw)
    if prefix and all(re.match(rf"{re.escape(raw)}(?![A-Za-z])", c["machine_name"], re.I) for c in candidates):
        shown = re.match(r"[A-Za-z]+", candidates[0]["machine_name"]).group(0)
        return (f"There are {len(candidates)} machines whose names start with **{shown}**. Which one do you mean?"
                f"\n\n{names}\n\nTo include all of them, ask for \"all {shown} machines\".")
    return f"I found multiple machines matching **{raw}**. Please select one:\n\n{names}"


def _ambiguous_machine_missing(function_name, arguments):
    """Machine params still to ask for after an ambiguous machine name ("TC" -> TC-28, TC-31, ...). The machine is
    always asked for, even where it is optional (current status): an empty machine there means the whole plant, and
    a name the user typed must never widen to every machine."""
    return get_missing_machine_params(function_name, arguments) or ["machine_id"]


def _resolve_machine_params(function_name, arguments, user_query, user_id=None):
    """
    For each machine param in arguments that looks like a name (not an ID),
    resolve it to a machine ID.

    Returns (resolved_arguments, ambiguity_error_message | None).
    The error message is set when the user typed a partial name matching
    multiple machines — we surface the choices and ask them to pick.
    """
    resolver = _core().get_resolver()
    resolved = dict(arguments)
    machine_param_names = [p for p in _core().REQUIRED_PARAMS.get(function_name, []) if p in _core().MACHINE_PARAMS]
    if function_name == "get_current_machine_status":
        machine_param_names = ["machine_id"]
    if function_name == "get_machine_setup_time":
        machine_param_names = ["machine_id"]

    # IMPORTANT: do not recover missing machine parameters from the raw user
    # query here. The Router is the semantic owner of entity extraction.
    # Python only normalizes/validates machine values that the Router already
    # supplied. If the Router omitted a required machine_id, the normal
    # missing-parameter flow must ask for clarification rather than silently
    # reconstructing semantics from the original text.
    for param in machine_param_names:
        raw_val = resolved.get(param)
        if not raw_val:
            continue

        # resolve the name or ID against the configured machine registry
        machine_id, candidates = resolver.id_from_name_or_id(str(raw_val))
        if machine_id:
            resolved[param] = machine_id
        elif candidates:
            if user_id is not None:
                candidates = [candidate for candidate in candidates
                              if _core()._is_authorized(user_id, candidate.get("machine_id"))]
                if not candidates:
                    return resolved, "No matching machine is available to your account. Check the machine name or access permissions."
                if len(candidates) == 1:
                    resolved[param] = candidates[0]["machine_id"]
                    continue
            resolved[param] = None
            return resolved, _ambiguous_machine_message(raw_val, candidates)
        else:
            # unrecognised name - keep the raw value so the existence check
            # below can report a useful error instead of silently clearing it
            pass

    # compare_machine_analytics' machine_ids is a list, not one of the
    # single-value REQUIRED_PARAMS entries the loop above walks - resolve
    # any name-like entries the same way, in place, preserving order.
    # The LLM Router is responsible for naming real machines itself; this
    # is defense-in-depth for any machine_ids value that reaches this
    # point unresolved (e.g. the router used a machine NAME instead of
    # its ID, or a value supplied directly by an internal/test caller).
    machine_ids = resolved.get("machine_ids")
    if machine_ids:
        resolved_ids = []
        for raw_val in machine_ids:
            machine_id, candidates = resolver.id_from_name_or_id(str(raw_val))
            if machine_id:
                resolved_ids.append(machine_id)
            elif candidates:
                if user_id is not None:
                    candidates = [candidate for candidate in candidates
                                  if _core()._is_authorized(user_id, candidate.get("machine_id"))]
                    if not candidates:
                        return resolved, "No matching machine is available to your account. Check the machine name or access permissions."
                    if len(candidates) == 1:
                        resolved_ids.append(candidates[0]["machine_id"])
                        continue
                return resolved, _ambiguous_machine_message(raw_val, candidates)
            else:
                # unrecognised name - keep the raw value so the existence
                # check reports a useful error instead of silently dropping it
                resolved_ids.append(str(raw_val).upper())
        resolved["machine_ids"] = resolved_ids

    return resolved, None
