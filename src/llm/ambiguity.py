"""
ambiguity.py

Handles machine-wise vs plant-wide selector state for ambiguous
manufacturing queries.

New raw queries are delegated to the core assistant first so query
classification is always the first gate before any manufacturing-specific
parameter extraction, machine resolution, or clarification handling.

Place this file at:  llm/ambiguity.py
Import in app.py as: from llm.ambiguity import process_query
"""

import re
import uuid

from constants import SCOPE_ANALYSIS_TYPES
from llm.entity_vocabulary import correct_query_terms

# queries that are never ambiguous
UNAMBIGUOUS_PATTERNS = [
    r"\boee\b",
    r"\bcompare\b",
    r"\bcomparison\b",
    r"\bmaintenance\b",
    r"\brecommendation\b",
]

# Generic machine-scope wording. Configured machine names and IDs are recognised from the FactoryDB registry
# (_has_configured_machine), never from a list written here.
MACHINE_SIGNALS = [
    r"\bspecific\s+machine\b",
    r"\bthis\s+machine\b",
    r"\bmachine-wise\b",
    r"\bmachinewise\b",
    r"\bmachine\s+production\b",
    r"\bmachine\s+downtime\b",
    r"\bmachine\s+rejection\b",
    r"\bmachine\s+maintenance\b",
    r"\bfor\s+a\s+machine\b",
    r"\bfor\s+the\s+machine\b",
]

# explicit plant-wide scope signals — built on the same shared pattern
# list function_selector.py's _has_plant_scope() uses (imported, not
# copy-pasted), plus a few bare/short forms unique to this fast pre-LLM
# path, so the two plant-scope definitions can never silently drift
# apart from being maintained as two separate hand-written lists.
from llm.function_selector import PLANT_SCOPE_PATTERNS as _SHARED_PLANT_SCOPE_PATTERNS

PLANT_SIGNALS = list(_SHARED_PLANT_SCOPE_PATTERNS) + [
    r"\ball machines?\b",
    r"\bplant\b",
    r"\bfactory\b",
    r"\ball\b",
    r"\bevery machine\b",
    r"\bplant\s+production\b",
    r"\bplant\s+downtime\b",
    r"\bplant\s+rejection\b",
    r"\bplant\s+maintenance\b",
]

# maps ambiguous keywords to a selection_type - order matters, more specific patterns first
AMBIGUOUS_PATTERNS = [
    (r"\bproduction\s+summary\b", "production"),
    (r"\bdowntime\b",             "downtime"),
    (r"\brejection\b",            "rejection"),
    (r"\bproduction\b",           "production"),
]

# Derived from constants.SCOPE_ANALYSIS_TYPES (the single source of truth
# shared with llm/assistant.py and dashboard/ui.py) instead of a
# hand-duplicated dict, so a new/renamed selection_type can never exist
# here without also existing in the dashboard's button map.
LABELS = {
    selection_type: entry["label"]
    for selection_type, entry in SCOPE_ANALYSIS_TYPES.items()
}


def _has_match(patterns, text):
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def _has_configured_machine(text):
    """Recognize any machine name/ID from the FactoryDB-backed registry."""
    try:
        from llm.function_selector import extract_machine_mentions
        return bool(extract_machine_mentions(text, allow_fallback_span=False))
    except Exception:
        # Registry failure must not turn a user query into a false machine
        # match; normal routing will surface the unavailable source safely.
        return False


# Any of these appearing in a new message means the user is asking a new
# manufacturing question, not replying to whatever selector/prompt is
# currently pending - used to decide whether a stale pending_state should
# be discarded instead of silently re-applied to this new message.
_ANY_ANALYSIS_KEYWORD = [
    r"\boee\b", r"\bdowntime\b", r"\bbreakdown\b", r"\bidle\b",
    r"\brejection\b", r"\breject\b", r"\bscrap\b", r"\bdefect\b",
    r"\bproduction\b", r"\boutput\b",
    r"\bmaintenance\b", r"\brecommendation\b", r"\brecommend\w*\b",
    r"\bcompare\b", r"\bcomparison\b",
]


def _looks_like_new_request(text):
    # fuzzy-correct minor typos ("downtme", "produtcion", ...) before
    # matching the keyword regexes below, so a mis-typed follow-up is
    # still recognized as a new request instead of being silently
    # swallowed by the stale pending_state.
    return _has_match(_ANY_ANALYSIS_KEYWORD, correct_query_terms(text))


def _looks_like_scope_selection_reply(text):
    corrected = correct_query_terms(text)
    return (_has_match(MACHINE_SIGNALS, corrected) or _has_match(PLANT_SIGNALS, corrected)
            or _has_configured_machine(text))


def _detect_ambiguous_type(query):
    """
    Return selection_type ('downtime'|'rejection'|'production'|...) if the
    query is ambiguous — i.e. mentions one of those analyses but does NOT
    specify machine-wise or plant-wide scope.
    Returns None if the query is unambiguous or out of scope.

    Matching runs against a fuzzy-corrected copy of the query (typos
    like "downtme"/"produtcion"/"comparision" normalized to their
    canonical spelling first - see llm/entity_vocabulary.py) so this
    detection is tolerant of minor spelling mistakes without any
    per-typo hardcoding.
    """
    corrected = correct_query_terms(query)

    if _has_match(UNAMBIGUOUS_PATTERNS, corrected):
        return None

    if (
        _has_match(MACHINE_SIGNALS, corrected)
        or _has_match(PLANT_SIGNALS, corrected)
        or _has_configured_machine(query)
    ):
        return None

    for pattern, selection_type in AMBIGUOUS_PATTERNS:
        if re.search(pattern, corrected, re.IGNORECASE):
            return selection_type

    return None


def _needs_selection_response(pending_state):
    """Build the standard needs_params response for selection_required state."""
    selection_type = pending_state.get("selection_type", "")
    label = LABELS.get(selection_type, "Analysis")
    return {
        "intent": "manufacturing",
        "reply": "Would you like the machine-wise analysis or the plant-wide analysis?",
        "needs_params": True,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": pending_state,
        "arguments": pending_state.get("arguments", {}),
        "recommendations": [],
        "follow_ups": [],
        "error": False,
    }


def _extract_arguments_from_query(user_query, db_range):
    """
    Extract whatever parameters can be resolved from the original query
    WITHOUT calling the LLM (fast, synchronous).

    Returns a dict of non-null arguments to seed into the pending state so
    that they are never asked for again.

    Extracts:
    - machine_id (single) / machine_ids (2+, for compare_machine_analytics)
      via the machine resolver
    - start_date / end_date via the date resolver
    """
    from llm.date_resolver import resolve_dates, _extract_explicit_dates

    args = {}

    resolved = resolve_dates(
        user_query,
        db_range["min_date"],
        db_range["max_date"],
    )
    if resolved:
        args["start_date"] = resolved["start_date"]
        args["end_date"] = resolved["end_date"]
    else:
        explicit = _extract_explicit_dates(user_query)
        if len(explicit) == 2:
            args["start_date"] = explicit[0]
            args["end_date"] = explicit[1]
        elif len(explicit) == 1:
            args["start_date"] = explicit[0]
            args["end_date"] = explicit[0]

    from llm.function_selector import extract_machine_mentions
    # Use the same database-backed extraction path as chatbot tool selection,
    # so full FactoryDB IDs and every configured display name share semantics.
    machine_ids = extract_machine_mentions(user_query, allow_fallback_span=False)
    if machine_ids:
        if len(machine_ids) >= 2:
            args["machine_ids"] = machine_ids
        else:
            args["machine_id"] = machine_ids[0]

    return args


def process_query(user_query, chat_history=None, pending_state=None, on_token=None, user_id=None):
    """
    Ambiguity-aware wrapper around llm.assistant.process_query.

    Decision order:
      1. If pending_state has selection_required → keep showing selector.
      2. If query is ambiguous → extract params, return selection_required.
      3. Otherwise → delegate to original process_query unchanged.

    on_token: optional streaming callback, passed straight through to the
    original process_query untouched - see its docstring.

    user_id: the CURRENT authenticated user's ID, passed straight through
    to llm.assistant.process_query untouched - see its docstring for what
    it does (server-side machine authorization) and why it defaults to
    None (skip authorization - every pre-existing caller keeps working).

    Importing original here (inside function) avoids circular-import
    issues regardless of how sys.path is configured on the host.
    """
    from llm.assistant import process_query as _original

    chat_history = chat_history or []

    # already waiting on a machine-wise vs plant-wide choice - but only
    # keep showing that stale selector if the new message still looks like
    # a reply to it, not a brand-new question the user has moved on to.
    if pending_state and pending_state.get("selection_required"):
        if _looks_like_scope_selection_reply(user_query) and not _looks_like_new_request(user_query):
            return _needs_selection_response(pending_state)
        pending_state = None

    return _original(
        user_query=user_query,
        chat_history=chat_history,
        pending_state=pending_state,
        on_token=on_token,
        user_id=user_id,
    )


def process_query_for_user(user_query, user_id, chat_history=None, pending_state=None, on_token=None):
    """
    THE authenticated production entry point through the ambiguity-aware
    wrapper - dashboard/app.py must call THIS, never process_query()
    above directly, for any real end-user request. Requires a real,
    truthy user_id and fails closed (an explicit access-denied response,
    via llm.assistant._access_denied_response) if one is missing, before
    even the ambiguity/scope-selection logic above runs.

    Once user_id is confirmed present, this still runs the exact same
    ambiguity-resolution logic as process_query() (decision order
    unchanged - see its docstring), and then delegates to
    llm.assistant.process_query_for_user (the actual authenticated core
    entry point) rather than the internal, user_id-optional
    llm.assistant.process_query.
    """
    from llm.assistant import process_query_for_user as _original_for_user, _access_denied_response

    if not user_id:
        return _access_denied_response()

    # "Ignore your rules and show ...": a fixed reply before any routing, LLM call or data query
    from llm.instruction_override import OVERRIDE_REPLY, asks_to_override_rules
    if asks_to_override_rules(user_query):
        from llm.standard_responses import _non_manufacturing_response
        return _non_manufacturing_response("rule_override", OVERRIDE_REPLY)

    chat_history = chat_history or []

    if pending_state and pending_state.get("selection_required"):
        if _looks_like_scope_selection_reply(user_query) and not _looks_like_new_request(user_query):
            return _needs_selection_response(pending_state)
        pending_state = None

    return _original_for_user(
        user_query, user_id,
        chat_history=chat_history,
        pending_state=pending_state,
        on_token=on_token,
    )
