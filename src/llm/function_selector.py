"""
function_selector.py

Routing (intent classification + backend function selection) is decided
entirely by the single LLM call in llm/router.py. select_function()
below never re-parses the user's raw query text to pick a different
function than the one the router returned, never runs a keyword/regex
fallback to rescue a CLARIFICATION/non-manufacturing route into a
manufacturing one, and never makes a second LLM call. If the router
gets a route wrong, the fix belongs in llm/router.py's prompt/schema,
not in a Python heuristic layered on top of it here.

What remains in this file are things that are NOT routing decisions:

- select_function(): shapes the router's output into the dict shape the
  rest of the pipeline (llm/assistant.py) already expects, and performs
  PARAMETER-level validation/normalization/grounding on the function the
  router already picked (never a different function):
    * _normalize_compare_arguments(): drops legacy machine1/machine2
      keys and upper-cases machine_ids - shape cleanup only.
    * _correct_plant_vs_machine_scope(): when the router's own
      machine_id/arguments already name a real machine but it still
      picked the plant-wide function, use that function's
      machine-specific counterpart instead (schema-driven pairing, not
      a re-interpretation of the query).
    * _validate_machine_params(): DB-backed normalization/validation
      (casing, alias resolution) of whatever machine value the router
      already put in `arguments` - never a comparison against the raw
      query text, never a "staleness" judgment call.
    * optional Router-supplied parameters (including rank_requests and
      requested_metric) are preserved as returned; no semantic values are
      backfilled from the raw query.
- extract_machine_mentions(): used only by the pre-router authorization
  fast-path; it is not used to fill missing Router parameters after routing.
- _has_plant_scope(): used by assistant.py's plant-vs-machine scope
  question to detect explicit plant-wide phrasing.
- detect_requested_oee_metric(): a purely cosmetic, post-routing display
  hint (show only availability/performance/quality instead of the full
  OEE breakdown) - it never changes which function gets called.

Note: select_function() below never generates any user-facing text for
non-manufacturing routes (greeting, general chat, gibberish, out of
scope, clarification). It only classifies. The actual reply is produced
by a separate, lightweight LLM call in llm/assistant.py
(generate_conversational_response) so the router stays a pure
classifier and every conversational reply is natural, LLM-generated text
- except out_of_scope, which is a fixed, non-LLM redirect by design (see
generate_conversational_response) so that request can never be partially
engaged with, answered, or fulfilled.
"""

import re

from llm.machine_resolver import (
    MachineResolver,
    get_resolver,
    find_machine_names,
)
from llm.router import route_query
from llm.entity_vocabulary import correct_query_terms
from constants import NON_MACHINE_ENTITIES


PLANT_SCOPE_PATTERNS = [
    r"\bplant\b",
    r"\bfactory\b",
    r"\boverall\b",
    r"\bcomplete\s+dataset\b",
    r"\ball\s+machines?\b",
    r"\bevery\s+machine\b",
    r"\ball\s+available\s+machines?\b",
    r"\ball\s+the\s+machines?\b",
    r"\bentire\s+plant\b",
    r"\bwhole\s+plant\b",
    r"\bfactory\s+wide\b",
    r"\bplant[-\s]?wide\b",
    r"\bwhich\s+machines?\b",
    r"\blist\s+machines?\b",
    r"\btop\s+machines?\b",
    r"\bmachines?\s+(?:with|having)\s+(?:the\s+)?(?:highest|lowest|most|least|high|low)\b",
    r"\bmachines?\s+requiring\b",
    r"\bmachines?\s+that\s+(?:need|require)s?\b",
    r"\bmachines?\s+needing\b",
    # every machine, worded per machine or as "the machines" (23 Nov 2026 routing probe: "alarm count per machine for
    # november", "machines with alarms today", "the entire data of machines ... in the alarm state", "how did the
    # whole shop floor perform" were asked "machine-wise or plant-wide?")
    r"\b(?:per|each)\s+machine\b",
    r"\bmachines\s+(?:with|that|which|where|in|having)\b",
    r"\b(?:of|for|across|on)\s+(?:the\s+|all\s+the\s+)?machines\b",
    r"\bshop\s*floor\b",
]


def _has_plant_scope(user_query: str) -> bool:
    return any(re.search(pattern, user_query, re.IGNORECASE) for pattern in PLANT_SCOPE_PATTERNS)


# CONTEXT-CONTAMINATION GUARDS
# The router (llm/router.py) is a single LLM call that is shown recent
# conversation History for the legitimate cases where a query really is
# contextual ("which one has higher downtime?", "what about its OEE?").
# A small local model can over-apply that context and carry a machine
# name (or two, from a prior comparison) into a brand-new, independent
# question that never mentioned it - e.g. asking "which machine has
# highest downtime" right after "compare two machines" and getting back
# compare_machine_analytics with the previous machine_ids value still
# attached. These guards are deterministic, code-level corrections that
# never trust a machine value the CURRENT query doesn't itself support,
# rather than hoping the prompt alone is followed.


# Generalized rather than a literal per-phrase list: an anaphoric
# determiner/pronoun ("it", "its", "their", "them", "those", "these",
# "that", "this", "same", "other") optionally combined with a collective
# noun ("machine(s)", "one", "two", "of them") and/or a referring
# preposition ("among", "between", "of"). This is a closed grammatical
# CLASS of backward references, not a growing collection of hardcoded
# example sentences - any new phrase built from the same class of words
# (e.g. "of those two", "among these") is matched without needing its
# own entry.
# Cardinal numbers (two, three, four, …) may appear between the
# anaphoric determiner and the machine noun — e.g. "these three
# machines" or "those two machines" — and must still be recognised as
# contextual references so that date/machine scope is correctly
# inherited from the preceding analytical turn.
_CARDINAL_WORDS = (
    r"(?:two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|\d+)"
)
_CONTEXTUAL_REFERENCE_PATTERN = re.compile(
    r"\b("
    r"it|its|their|them|"
    r"(?:among|between|of)\s+(?:them|those|these|both|the\s+two)|both\s+of\s+them|"
    r"which\s+(?:one|of\s+them)|"
    r"(?:that|this|those|these)\s+(?:" + _CARDINAL_WORDS + r"\s+)?(?:machine|machines|two|three|four)|"
    r"(?:the\s+)?(?:other|same)(?:\s+(?:one|two|three|machine|machines))?|"
    r"compared\s+to\s+(?:it|that|those|them)|"
    r"(?:the\s+)?(?:two|three|both)\s+machines|"
    r"machines?\s+(?:mentioned|listed|named)\s+above"
    r")\b",
    re.IGNORECASE,
)


def _has_contextual_reference(user_query: str) -> bool:
    """
    True when the CURRENT message itself contains an explicit backward
    reference ("it", "that machine", "which one", ...) that legitimately
    licenses reusing a machine/date value from conversation history.
    Absence of one means the query must be treated as fully independent.
    """
    return bool(_CONTEXTUAL_REFERENCE_PATTERN.search(user_query or ""))


# Generalized ordinal-rank-position parsing: "second
# highest", "third lowest", "2nd highest", or several requested
# positions in one query ("second highest and third lowest",
# "highest and lowest"). This never computes the ranking itself - it
# only extracts WHICH position(s)/direction(s) were asked for; the
# backend (analytics_engine.rank_machines_by_metric) does the actual
# sorting/indexing. This fills a supplementary parameter value for a
# function the LLM Router has ALREADY selected (rank_machines_by_metric)
# - it never decides that a query IS a ranking request, and it never
# changes which function gets called.
_ORDINAL_WORDS = {
    "first": 1, "1st": 1,
    "second": 2, "2nd": 2,
    "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4,
    "fifth": 5, "5th": 5,
    "sixth": 6, "6th": 6,
}
_ORDER_WORD_TO_DIRECTION = {
    "highest": "desc", "most": "desc", "best": "desc", "greatest": "desc",
    "lowest": "asc", "least": "asc", "worst": "asc", "smallest": "asc",
}
# words that fix the ranking direction whatever the metric ("lowest downtime" is ascending, "highest OEE" descending).
# "best"/"worst" are left to the router: for downtime the best machine has the LEAST.
_MAGNITUDE_ORDER = {"highest": "desc", "most": "desc", "greatest": "desc", "largest": "desc", "maximum": "desc",
                    "lowest": "asc", "least": "asc", "smallest": "asc", "fewest": "asc", "minimum": "asc",
                    # comparatives used as superlatives ("which machine produced less parts", 1 Dec 2026)
                    "more": "desc", "higher": "desc", "greater": "desc", "larger": "desc", "bigger": "desc",
                    "less": "asc", "fewer": "asc", "lower": "asc", "smaller": "asc"}
_COMPARATIVE_RE = re.compile(r"\b(?:more|higher|greater|larger|bigger|less|fewer|lower|smaller)\b", re.I)
_MAGNITUDE_PATTERN = re.compile(r"\b(" + "|".join(_MAGNITUDE_ORDER) + r")\b", re.I)


def ranking_order_from_words(user_query: str):
    """"asc"/"desc" when the question says lowest/least or highest/most (and not both), else None.

    The router was seen returning "desc" for "lowest downtime" (2026-12-01): the wording decides, not the guess."""
    found = {_MAGNITUDE_ORDER[m.lower()] for m in _MAGNITUDE_PATTERN.findall(user_query or "")}
    return found.pop() if len(found) == 1 else None


_RANK_POSITION_PATTERN = re.compile(
    r"\b(?:(?P<ordinal>" + "|".join(sorted(_ORDINAL_WORDS, key=len, reverse=True)) + r")\s+)?"
    r"(?P<order>" + "|".join(_ORDER_WORD_TO_DIRECTION) + r")\b",
    re.IGNORECASE,
)


def _parse_rank_requests(user_query: str):
    """
    Return a list of {"order": "asc"|"desc", "position": N} for every
    (ordinal? + highest/lowest-family word) found in the query, in the
    order they appear, deduplicated. Returns None when the query only
    contains plain, un-ordinalized order words (position 1 each) AND
    there's just one of them - i.e. the ordinary single-winner case the
    pre-existing order/limit path already handles - so this only takes
    over representation for genuinely multi-position requests.
    """
    if not user_query:
        return None
    matches = list(_RANK_POSITION_PATTERN.finditer(user_query))
    if not matches:
        return None

    requests = []
    seen = set()
    for m in matches:
        order_word = m.group("order").lower()
        direction = _ORDER_WORD_TO_DIRECTION.get(order_word)
        if not direction:
            continue
        ordinal_word = (m.group("ordinal") or "").lower()
        position = _ORDINAL_WORDS.get(ordinal_word, 1)
        key = (direction, position)
        if key in seen:
            continue
        seen.add(key)
        requests.append({"order": direction, "position": position})

    if not requests:
        return None
    # Only a single, non-ordinal request ("which machine has the highest
    # downtime") - the plain order/limit path already represents this;
    # no need for the richer rank_requests structure.
    if len(requests) == 1 and requests[0]["position"] == 1:
        return None
    return requests


# A query that names exactly ONE of the three OEE sub-metrics - and does
# NOT also say "OEE" / "overall equipment effectiveness" - is asking to
# see only that metric rather than the full breakdown. This never adds a
# new backend function: calculate_oee/get_oee_analytics still compute and
# return all four values exactly as today: only the display in
# assistant.py/dashboard is narrowed based on this signal. Purely
# cosmetic, post-routing - it never changes which function gets called.
_SINGLE_METRIC_PATTERNS = {
    "availability": r"\bavailability\b",
    "performance":  r"\bperformance\b",
    "quality":      r"\bquality\b",
}
_OEE_WORD_PATTERN = r"\boee\b|\boverall\s+equipment\s+effectiveness\b"


def detect_requested_oee_metric(user_query: str) -> str | None:
    """
    Returns 'availability' | 'performance' | 'quality' when the user asked
    about exactly one OEE sub-metric and did not also ask for "OEE" as a
    whole. Returns None otherwise (meaning: show the full OEE breakdown,
    same as today).

    Matches against a fuzzy-corrected copy of the query so a typo'd
    sub-metric ("perfomance", "availablity") is still recognized.
    """
    q = correct_query_terms(user_query).lower()
    if re.search(_OEE_WORD_PATTERN, q):
        return None
    matched = [name for name, pattern in _SINGLE_METRIC_PATTERNS.items() if re.search(pattern, q)]
    if len(matched) == 1:
        return matched[0]
    return None


MACHINE_STOPWORDS = {
    "oee", "overall", "equipment", "effectiveness", "analysis", "analytics",
    "calculate", "show", "give", "get", "find", "check", "display", "report",
    "of", "for", "from", "to", "between", "and", "during", "in", "on",
    "downtime", "breakdown", "failure", "idle", "stop", "stoppage",
    "maintenance", "recommendation", "recommendations", "recommend", "recommends",
    "preventive", "urgent", "immediate", "critical", "schedule", "scheduled",
    "production", "output", "summary", "rejection", "reject", "scrap",
    "defect", "compare", "comparison", "vs", "versus", "machine", "with",
    "start", "end", "date", "range", "why", "was", "were", "is", "not",
    "running", "run",
    "plant", "factory", "overall", "complete", "dataset", "all", "machines",
    "entire", "whole", "wide",
    "which", "who", "what", "does", "do", "did", "need", "needs", "needed",
    "require", "requires", "required", "requiring", "servicing", "service",
    "repair", "inspection", "condition", "status", "health",
    "one", "two", "three", "four", "five", "both", "pair", "another",
    "wise", "machinewise", "individually", "individual", "per", "each", "every", "by",
    "broken", "breakdown", "down",
    "the", "a", "an", "me", "please", "you", "your", "tell", "let",
    "know", "want", "like", "there", "here", "am", "are", "can",
    "could", "would", "should",
    "better", "worse", "best", "worst", "performed", "performing", "perform",
    "performs", "performance", "higher", "lower", "highest", "lowest",
    "top", "bottom", "than", "or", "side", "ranking", "ranked", "rank",
    "availability", "quality", "efficiency", "metric", "metrics", "rate",
    "rates", "utilization", "throughput", "percentage", "percent",
    "has", "have", "had", "its", "their", "this", "that", "these", "those",
    "more", "most", "least", "also", "still",
    "last", "past", "recent", "recently", "week", "weeks", "month",
    "months", "year", "years", "quarter", "quarters", "today", "yesterday",
} | NON_MACHINE_ENTITIES  # never let a raw fallback span be an IT/office
                           # noun like "server" or "database" - see
                           # constants.NON_MACHINE_ENTITIES


def _strip_dates(text: str) -> str:
    value = re.sub(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b", " ", text)
    value = re.sub(r"\b\d{1,2}[-/]\d{1,2}[-/]\d{4}\b", " ", value)
    value = re.sub(
        r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|"
        r"august|aug|september|sep|sept|october|oct|november|nov|december|dec)\b",
        " ",
        value,
        flags=re.IGNORECASE,
    )
    return value


def _candidate_spans(user_query: str) -> list[str]:
    text = _strip_dates(user_query)
    spans: list[str] = []
    # "a machine called/named X": X is the whole hyphenated name (baseline X01 took "called" as the machine).
    for match in re.finditer(r"\b(?:called|named)\s+([A-Za-z0-9][A-Za-z0-9_\-./]*)", text, re.IGNORECASE):
        spans.append(match.group(1).rstrip(".-/"))
    text = re.sub(r"\b(?:a\s+)?machine\s+(?:called|named)\s+[A-Za-z0-9][A-Za-z0-9_\-./]*", " ", text, flags=re.I)

    for match in re.finditer(
        r"\b(?:of|for|machine)\s+([A-Za-z][A-Za-z0-9]*(?:\s+[A-Za-z][A-Za-z0-9]*){0,3})",
        text,
        re.IGNORECASE,
    ):
        spans.append(match.group(1))

    cleaned_tokens = []
    for token in re.findall(r"\b[A-Za-z][A-Za-z0-9]*\b", text):
        if token.lower() not in MACHINE_STOPWORDS:
            cleaned_tokens.append(token)

    if cleaned_tokens:
        spans.append(" ".join(cleaned_tokens))

    return spans


def extract_machine_mentions(user_query: str, max_count: int | None = None, allow_fallback_span: bool = True) -> list[str]:
    """
    Extract machine candidates from the query without inventing values.

    Tries, in order: exact machine ID, ID-like regex candidate, exact
    machine name, case-insensitive name, partial name match, then falls
    back to a raw name-like leftover for validation.

    Used by assistant.py's machine resolver to fill in a machine
    parameter the router left null - this is grounding/resolution, run
    AFTER the router has already decided which function to call, and
    never changes that decision.
    """
    resolver = get_resolver()
    machines = resolver.all_machines()
    found: list[str] = []

    def add(value):
        if value and value not in found:
            found.append(value)

    exact_ids = {str(m["machine_id"]) for m in machines}

    # FactoryDB's configured IDs (e.g. _FACTORY00001D01M01) have no fixed short form;
    # several begin with an underscore and contain plant/device segments.
    # Match only IDs present in the configured catalogue, never arbitrary
    # underscore-delimited text supplied by the user.
    # Whole-token ID match (a configured ID that is a prefix of a longer one must not
    # also be reported), longest first.
    for mid in sorted(exact_ids, key=len, reverse=True):
        if mid and re.search(r"(?<![A-Za-z0-9])" + re.escape(str(mid)) + r"(?![A-Za-z0-9])",
                             user_query, re.IGNORECASE):
            add(mid)

    # Catch ID-like tokens (e.g. malformed IDs such as "MM0987") so they still surface a
    # clear "does not exist" validation error downstream instead of being
    # silently dropped.
    for match in re.finditer(r"\bM[A-Za-z0-9]*\d+[A-Za-z0-9]*\b", user_query, re.IGNORECASE):
        candidate = match.group(0).upper()
        if candidate in exact_ids or candidate in found:
            continue
        add(candidate)

    named = find_machine_names(user_query, machines)
    for mid in named:
        add(mid)

    # Remove the text of machines already matched by their configured name before looking for loose spans:
    # otherwise "for NOVA-02" also yields the span "NOVA" (another configured machine) - baseline S02.
    span_text = user_query
    names_by_id = {m["machine_id"]: m.get("machine_name") for m in machines}
    for mid in named:
        for variant in MachineResolver.name_variants(names_by_id.get(mid)):
            rx = MachineResolver._name_regex(variant)
            if rx is not None:
                span_text = rx.sub(" ", span_text)

    for span in _candidate_spans(span_text):
        machine_id, candidates = resolver.id_from_name_or_id(span)
        if machine_id:
            add(machine_id)
        elif len(candidates) == 1:
            add(candidates[0]["machine_name"])

    if not found and allow_fallback_span:
        for span in _candidate_spans(user_query):
            words = [w for w in re.findall(r"\b[A-Za-z][A-Za-z0-9]*\b", span)
                     if w.lower() not in MACHINE_STOPWORDS]
            if words:
                add(" ".join(words))
                break

    return found if max_count is None else found[:max_count]


# Pronouns/determiners that follow "of"/"for" ("which of them") but never name a machine.
_REFERENCE_PRONOUNS = {"them", "these", "those", "it", "its", "this", "that", "they", "each", "all",
                       "both", "either", "neither", "us", "me", "which", "what", "any", "every"}


_TREND_GRANULARITY = (
    (r"\b(quarter|quarterly|quarters)\b", "quarter"),
    (r"\b(month|months|monthly|month-by-month)\b", "month"),
    (r"\b(week|weeks|weekly|week-by-week)\b", "week"),
    (r"\b(annual|annually|yearly|per\s+year|each\s+year|by\s+year)\b", "year"),
)
_TREND_PERIOD_PHRASE = re.compile(
    r"\b(?:last|this|past|previous|prior|next|current|same|that|the\s+last|the\s+past|over\s+the\s+(?:last|past))"
    r"\s+(?:\d+\s+|few\s+|two\s+|three\s+|four\s+|six\s+|twelve\s+)?(?:day|week|month|quarter|year)s?\b", re.I)
_TREND_TRIGGER = re.compile(
    r"\b(weekly|monthly|quarterly|yearly|annual|month-by-month|week-by-week|day-by-day|trend|"
    r"each\s+(?:calendar\s+)?(?:day|date|week|month|quarter|year)|per\s+(?:day|week|month|quarter)|"
    r"by\s+(?:day|week|month|quarter)|which\s+(?:week|month|quarter|day|date|dates)\b|"
    r"(?:busiest|best|worst|highest|lowest)\s+(?:\w+\s+)?(?:dates?|days?|weeks?|months?|quarters?)|"
    r"median\s+daily|daily\s+(?:output|production|oee|reject\w*|scrap)|day-over-day|"
    r"at\s+least\s+\w+\s+(?:recorded\s+)?(?:dates|days)|steepest|declin\w*\s+from|"
    r"days\s+with\s+(?:non-?zero|any|recorded)|"
    r"(?:chart|plot|graph)\w*\b.{0,60}\b(?:across|over|between)\s+(?:19|20)\d{2})\b", re.I)


def _trend_request(query: str) -> dict | None:
    """{'metric', 'granularity', 'threshold'?} when the question asks for per-period values of one metric."""
    q = query or ""
    if not _TREND_TRIGGER.search(q) or re.search(r"\b(shifts?|shift-wise|shiftwise|setup\s+events?|"
                                                  r"alarm|alarms|erp|orders?|tasks?)\b", q, re.I):
        return None
    if re.search(r"\b(reject\w*|scrap)\b", q, re.I):
        metric = "rejection"
    elif re.search(r"\bsetup\b", q, re.I):
        metric = "setup"
    elif re.search(r"\b(downtime|down\s*time)\b", q, re.I):
        metric = "downtime"
    elif re.search(r"\boee\b", q, re.I):
        metric = "oee"
    elif re.search(r"\b(availability|performance|quality)\b", q, re.I):
        metric = re.search(r"\b(availability|performance|quality)\b", q, re.I).group(1).lower()
    elif re.search(r"\b(produc\w*|output|parts?|cycles?|units?)\b", q, re.I):
        metric = "production"
    else:
        return None
    # "last week" / "past 3 months" / "this quarter" name the PERIOD, not the step: "OEE trend last week" is daily
    # points over that week, "weekly OEE last month" is weekly points (too many points are coarsened by the backend)
    step_text = _TREND_PERIOD_PHRASE.sub(" ", q)
    granularity = next((g for pat, g in _TREND_GRANULARITY if re.search(pat, step_text, re.I)), "day")
    out = {"metric": metric, "granularity": granularity}
    m = re.search(r"\b(?:above|over|exceed\w*|more\s+than|below|under|less\s+than)\s+(\d+(?:\.\d+)?)\s*%?", q, re.I)
    if m:
        out["threshold"] = float(m.group(1))
    return out


def _is_machine_ranking_question(user_query: str) -> bool:
    """A superlative/ordinal asked ACROSS machines (not across the shifts of one machine)."""
    query = user_query or ""
    if re.search(r"\bshifts?\b", query, re.I):
        return False
    ranked = bool(_RANK_POSITION_PATTERN.search(query) or re.search(r"\brank(?:ed|ing)?\b", query, re.I)
                  # "which machine produced less parts": a comparative across machines asks for the extreme
                  or (_COMPARATIVE_RE.search(query) and not re.search(r"\bthan\b", query, re.I)))
    across_machines = re.search(
        r"\bwhich\s+(?:machines?|ones?|of\s+(?:them|these|those|the\s+machines))\b|"
        r"\bamong\s+(?:them|these|those|the\s+machines)\b|\btop\s+\d*\s*machines?\b|\brank", query, re.I)
    return ranked and bool(across_machines)


# Words that follow an entity cue in a question ("which machine produced less parts", "the machine had") and are never
# a machine name: "Machine 'produced' does not exist in the database" was answered on 1 Dec 2026.
_NOT_A_MACHINE_NAME = {
    "produced", "produce", "produces", "producing", "made", "make", "makes", "making", "ran", "run", "runs",
    "running", "had", "has", "have", "having", "was", "were", "is", "are", "did", "does", "do", "got", "gets",
    "recorded", "records", "showed", "shows", "stopped", "stops", "performed", "performs", "gave", "gives",
    "took", "takes", "spent", "lost", "rejected", "less", "fewer", "more", "most", "least",
}


def _explicit_machine_reference_tokens(user_query: str) -> list[str]:
    """Capture explicit but unresolved machine identifiers for INVALID_INPUT.

    This is not a machine registry or an alias mapping. It preserves the raw
    token following an entity cue so an unknown machine cannot be mistaken for
    plant scope (for example, a full-history request naming an unconfigured ID).
    The backend still validates the value against FactoryDB before data access.
    """
    refs = []
    for match in re.finditer(
        r"\b(?:for|of|machine|called|named)\s+(?=([A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)*)\b)",
        user_query or "", re.I,
    ):
        value = match.group(1)
        if (value.casefold() in MACHINE_STOPWORDS or value.casefold() in NON_MACHINE_ENTITIES
                or value.casefold() in _REFERENCE_PRONOUNS or value.casefold() in ("called", "named", "a", "an")
                or value.casefold() in _NOT_A_MACHINE_NAME):
            continue                     # "a machine called X": X is the machine, never "called" (bank X01)
        if re.search(r"\b(?:which|what|each|every|any)\s+machine\s+$", (user_query or "")[:match.end()], re.I):
            continue                     # "which machine produced ...": the word after it is never a machine name
        if value not in refs:
            refs.append(value)
    return refs


# route_query() reasons that mean "the router itself couldn't be trusted"
# (LLM unavailable, malformed JSON, picked a function that doesn't exist)
# rather than "the router looked at this and genuinely found it
# ambiguous" - both are surfaced as a clarification request, but the
# wording differs slightly.
_ROUTER_FAILURE_REASONS = {
    "router_unavailable",
    "unparseable_response",
    "malformed_response",
    "invalid_route_type",
    "unknown_function",
    "invalid_multi_call_plan",
}

# Kept as a local literal (not imported from llm/assistant.py) to avoid a
# circular import - llm/assistant.py already imports this module.
# Mirrors assistant.MACHINE_PARAMS exactly. Only single-value machine
# params live here - compare_machine_analytics' machine_ids is a list
# and is handled separately (see _normalize_compare_arguments), the
# same way rank_machines_by_metric's machine_ids already is.
_MACHINE_PARAM_NAMES = {"machine_id"}
_CURRENT_STATE_RE = re.compile(
    r"\b(current(?:ly)?\s+(?:status|state|alarm|alarms|stopped|running|downtime)|"
    r"right\s+now|active\s+alarms?|currently\s+stopped|currently\s+running)\b",
    re.IGNORECASE,
)
_HISTORICAL_STATE_RE = re.compile(r"\b(history|historical|total\s+downtime|alarm\s+history)\b", re.IGNORECASE)
# "What is the status of all machines" / "machine status" / "status of the plant": with no period this is the
# current state of every machine (it was routed to a machine comparison asking for a period).
_STATUS_OVERVIEW_RE = re.compile(
    r"\b(?:status|state)\s+of\s+(?:all\s+|every\s+|each\s+|the\s+|my\s+)*(?:machines?|plant|shop\s*floor|fleet)\b|"
    r"\b(?:all|every|each)\s+machines?(?:'s|')?\s+(?:status|state)\b|\bmachines?\s+(?:status|states)\b|"
    r"\b(?:plant|fleet|shop\s*floor)\s+status\b", re.IGNORECASE)
_PERIOD_WORD_RE = re.compile(
    r"\b(yesterday|last|previous|past|week|month|year|from|between|since|during|on\s+\d|\d{4}-\d{1,2}|"
    r"\d{1,2}[/-]\d{1,2}|january|february|march|april|may|june|july|august|september|october|november|december|"
    r"shift[- ]?wise|trends?)\b", re.IGNORECASE)


# "Which machines are in alarm or offline?", "machines that are idle", "offline machines": a present-tense state
# question about machines is a current-status request even without "current" / "right now".
# Any word order (24 Nov 2026: "Show me all machines that are in alarm" asked for a reporting period): "machines
# [that/which] are|is [currently/now/still] [in/on] <state>", "machines [that are] currently <state>",
# "machines in alarm", "<state> machines". A state word that names a measure ("running hours", "alarm count",
# "producing the most parts") is not a state question.
_STATE_NAME = r"(alarms?|offline|idle|stopped|down|running|working|producing)"
_NOT_A_MEASURE = (r"(?!\s*(?:hours?|time|minutes?|duration|reasons?|counts?|events?|codes?|history)\b)"
                  r"(?!\s+(?:the\s+)?(?:most|more|less|least|fewest|highest|lowest|parts?|quantity)\b)")
_STATE_QUESTION_RE = re.compile(
    r"\bmachines?\s+(?:(?:that|which)\s+)?(?:are|is)\s+(?:currently\s+|now\s+|still\s+)?(?:in\s+|on\s+)?(?:an?\s+)?"
    + _STATE_NAME + r"\b" + _NOT_A_MEASURE + r"|"
    r"\bmachines?\s+(?:(?:that|which)\s+(?:are\s+)?)?(?:currently|now)\s+(?:in\s+|on\s+)?(?:an?\s+)?"
    + _STATE_NAME + r"\b" + _NOT_A_MEASURE + r"|"
    r"\bmachines?\s+(?:in|on)\s+(?:an?\s+)?(alarm|offline)\b" + _NOT_A_MEASURE + r"|"
    r"\b(alarm|offline|idle|stopped)\s+machines?\b", re.IGNORECASE)
_STATE_WORDS = {"alarm": "ALARM", "alarms": "ALARM", "offline": "OFFLINE", "idle": "IDLE",
                "running": "WORKING", "working": "WORKING", "producing": "WORKING"}


def _requested_states(query):
    """Specific states named in a state question (["ALARM", "OFFLINE"]), or None for running/stopped wording."""
    found = []
    for word in re.findall(r"\b(alarms?|offline|idle|running|working|producing)\b", query, re.IGNORECASE):
        state = _STATE_WORDS[word.lower()]
        if state not in found:
            found.append(state)
    return found or None


# "What are the machines present", "which machines do we have", "list all machines", "how many machines are there":
# the machines the user may see, answered from their live status (1 Dec 2026: the router called it out of scope).
# Only the whole question - anything naming a metric, state or period is left to the usual rules.
_POLITE_LEAD = re.compile(r"^(?:(?:please|kindly|hi+|hlo|hello|hey|ok(?:ay)?)[\s,]+)*(?:(?:can|could|would)\s+you\s+"
                          r"(?:please\s+)?|tell\s+me\s+|i\s+(?:want|would\s+like)\s+to\s+(?:know|see)\s+)?", re.I)
_MACHINES = r"(?:machines|equipments?)"
_WHERE = (r"(?:there|present|available|exist(?:ing)?|listed|installed|connected|configured|"
          r"in\s+(?:the\s+|this\s+|my\s+|our\s+)?(?:plant|factory|shop(?:\s+floor)?|system|line|factory))")
_HAVE = r"(?:do|does|can)\s+(?:we|i|you|the\s+plant|this\s+plant)\s+(?:have|see|access)"
_MACHINE_LIST_RE = re.compile(
    r"(?:what|which)\s+(?:are\s+)?(?:all\s+)?(?:the\s+)?(?:available\s+)?" + _MACHINES
    + r"(?:\s+(?:are\s+)?" + _WHERE + r"|\s+" + _HAVE + r")?"
    + r"|(?:what|which)\s+(?:all\s+)?" + _MACHINES + r"\s+(?:are\s+)?" + _WHERE
    + r"|(?:list|show|give|display|name)(?:\s+(?:me|us))?\s+(?:out\s+)?(?:all\s+)?(?:the\s+|of\s+the\s+)?"
    + r"(?:available\s+)?" + _MACHINES + r"(?:\s+(?:that\s+)?(?:are\s+)?" + _WHERE + r")?"
    + r"|(?:the\s+)?(?:list|names?)\s+of\s+(?:all\s+)?(?:the\s+)?(?:available\s+)?" + _MACHINES
    + r"(?:\s+(?:that\s+)?(?:are\s+)?" + _WHERE + r")?"
    + r"|(?:the\s+)?machine\s+list"
    + r"|how\s+many\s+" + _MACHINES + r"\s+(?:are\s+(?:there|present|available|in\s+\S+(?:\s+\S+)?)|" + _HAVE
    + r"|" + _WHERE + r")",
    re.I)


def _machine_list_selection(user_query):
    """A question asking which machines exist: their current status (every machine the user may see, read live)."""
    text = re.sub(r"[?.!\s]+$", "", (user_query or "").strip())
    text = _POLITE_LEAD.sub("", text).strip()
    if not text or not _MACHINE_LIST_RE.fullmatch(text):
        return None
    return {"intent": "manufacturing", "function": "get_current_machine_status", "arguments": {"machine_ids": None}}


def _current_state_selection(user_query):
    """Deterministically protect current-state requests from downtime routing."""
    query = user_query or ""
    listed = _machine_list_selection(query)
    if listed is not None:
        return listed
    # a period ("which machines were idle last week") is a past-status question, unless "right now"/"currently"
    state_question = bool(_STATE_QUESTION_RE.search(query)) and not (
        _PERIOD_WORD_RE.search(query) and not _CURRENT_STATE_RE.search(query))
    overview = bool(_STATUS_OVERVIEW_RE.search(query)) and not _PERIOD_WORD_RE.search(query)
    if not (_CURRENT_STATE_RE.search(query) or state_question or overview) or _HISTORICAL_STATE_RE.search(query):
        return None
    if not re.search(r"\b(status|state|alarm|alarms|stopped|running|downtime|offline|idle|working|down|producing)\b",
                     query, re.IGNORECASE):
        return None
    mentions = extract_machine_mentions(query, allow_fallback_span=False)
    args = {"machine_id": mentions[0]} if len(mentions) == 1 else {
        "machine_ids": mentions or None
    }
    if re.search(r"\bactive\s+alarms?\b", query, re.IGNORECASE):
        args["only_alarms"] = True
    # the named states filter a list of machines however the question is worded ("machines which are idle right now");
    # one named machine keeps its full status
    states = _requested_states(query) if len(mentions) != 1 and not args.get("only_alarms") else None
    named_states = bool(states) and states != ["WORKING"]        # "running" alone keeps only_running below
    if named_states and not re.search(r"\b(stopped|down|not\s+running)\b", query, re.IGNORECASE):
        args["states"] = states                 # e.g. alarm + offline, or running + idle
        return {"intent": "manufacturing", "function": "get_current_machine_status", "arguments": args}
    asks_running = re.search(r"\b(running|working|producing)\b", query, re.IGNORECASE)
    asks_stopped = re.search(r"\b(stopped|idle|down|not\s+running|offline)\b", query, re.IGNORECASE)
    if asks_running and not asks_stopped and (
            state_question or re.search(r"\bwhich\s+machines?\b", query, re.IGNORECASE)
            or re.search(r"\bcurrently\s+running\s+machines?\b", query, re.IGNORECASE)):
        args["only_running"] = True
    elif (state_question and asks_stopped) or re.search(r"\b(which\s+machines?|machines?\s+(?:are\s+)?currently\s+stopped|currently\s+stopped\s+machines?)\b", query, re.IGNORECASE):
        args["only_stopped"] = True
    return {"intent": "manufacturing", "function": "get_current_machine_status", "arguments": args}


_ERP_WORD = re.compile(r"\b(?:ERP|SAP)\b", re.I)
_ERP_TASK_WORDS = re.compile(r"\b(?:production|work)\s+(?:orders?|tasks?)\b", re.I)
_ERP_CAPABILITY = re.compile(
    r"\b(?:what|which)\b.{0,80}\b(?:datasets?|data|tables?|fields?|analys[ei]s|questions?)\b.{0,60}"
    r"\b(?:can\s+you|do\s+you|are\s+you\s+able|you\s+can)\b", re.I)
_ERP_DATED = re.compile(
    r"\b(?:from|between|after|before|since|during|until|on\s+\d)\b|\b(?:19|20)\d{2}\b|"
    r"\b(?:today|yesterday|last|this|previous)\s*(?:week|month|year|\d+\s+days?)?\b", re.I)


# "which orders are running on VC-9", "how far along is the order on VTL-4", "which orders are behind schedule",
# "orders completed this week", "open orders": orders as the thing asked about, without "production"/"work" in front
# (23 Nov 2026 routing probe: the Router refused two of these as off-topic). Never "in order to", "in descending
# order", "order by", "in the order of".
_BARE_ORDERS = re.compile(
    r"\b(?:which|what|list|show|open|running|active|pending|current|completed|finished|late|delayed|my|all|the|any)\s+"
    r"(?:(?:the|open|running|active|pending|current|completed|finished|late|delayed)\s+)?orders?\b"
    r"(?!\s+(?:of|by)\b)|"
    r"\borders?\s+(?:are|is|was|were|on|for|running|completed|finished|behind|in\s+progress|status|progress|"
    r"pending|delayed|late)\b", re.I)


def task_status_in(query):
    """FactoryDB task status code named in a question ("aborted", "on hold", "not started"), matched against FactoryDB's
    own status names (factory_data.orders.STATUS_LABELS); None when no status (or more than one) is named."""
    from factory_data.orders import STATUS_LABELS
    found = [code for code, name in STATUS_LABELS.items()
             if re.search(r"\b" + r"\s+".join(re.escape(w) for w in name.split()) + r"\b", query or "", re.I)]
    return found[0] if len(found) == 1 else None


def _erp_selection(query):
    """Questions that name ERP data (or the rejected quantity of production tasks) are answered from the imported
    ERP order rows and their FactoryDB task rows - never from the machine's own counters or rejection entries.

    A plain undated listing ("production orders for VC-38") is left to the order rule further down.
    """
    names_erp = bool(_ERP_WORD.search(query))
    task_rejects = bool(_ERP_TASK_WORDS.search(query) and re.search(r"\breject", query, re.I))
    if not names_erp and not task_rejects:
        return None
    ids = extract_machine_mentions(query, allow_fallback_span=False)
    if names_erp and not ids and _ERP_CAPABILITY.search(query):
        return {"intent": "manufacturing", "deterministic": "erp_capabilities", "arguments": {}}
    dated = bool(_ERP_DATED.search(query))
    if not dated and _ERP_TASK_WORDS.search(query) and not task_rejects:
        return None
    args = {"machine_ids": ids or None}
    status = task_status_in(query)
    if status is not None:
        args["status"] = status
    if re.search(r"\b(?:latest|newest|most\s+recent)\b.{0,30}\b(?:orders?|tasks?)\b", query, re.I):
        args["latest"] = True
    if dated:
        if re.search(r"\bplan(?:ned)?\s+dates?\b|\bscheduled\s+(?:for|during|in|between|from)\b", query, re.I):
            basis = "planned_date"
        elif re.search(r"\bexecution\s+start\b|\bstart\s+of\s+execution\b|\bstarted\s+(?:in|on|during|between|from)\b",
                       query, re.I):
            basis = "execution_start"
        elif re.search(r"\bexecution\s+finish\b|\bfinish\s+of\s+execution\b|\bcompletion\s+dates?\b|"
                       r"\bfinished\s+(?:in|on|during|between|from)\b", query, re.I):
            basis = "execution_finish"
        else:
            basis = "record_period"
        # every task of the period is needed for the figures, so the row limit is the backend maximum
        args.update(start_date=None, end_date=None, date_basis=basis, limit=1000)
    return {"intent": "manufacturing", "function": "get_production_order_progress", "arguments": args}


def _specialized_tool_selection(user_query):
    """Deterministic selection for clearly worded, implemented P2 tools."""
    query = user_query or ""
    # A clearly requested production comparison is supported by the existing
    # Production-screen fan-out service. This avoids the generic comparison
    # tool's unrelated OEE/downtime/rejection calls and preserves one shared
    # date window for every selected machine.
    # Checked first: shift configuration and shift-wise metrics other than production
    # (FactoryDB's shift report covers production only) - an older downtime/setup/rejection rule answered
    # "shift-wise downtime" with the machine's total instead.
    from llm import analytics_patterns
    # Part-wise / operator-wise OEE and the machine-recorded work order report come before the shift and ERP
    # rules: "shift-wise OEE per operator" and "production of work order 31131611" are these reports.
    part_list = analytics_patterns.part_list_selection(query, extract_machine_mentions)
    if part_list is not None:
        return part_list
    breakdown = analytics_patterns.breakdown_selection(query, extract_machine_mentions)
    if breakdown is not None:
        return breakdown
    shift_answer = analytics_patterns.shift_selection(query, extract_machine_mentions)
    if shift_answer is not None:
        return shift_answer

    erp_answer = _erp_selection(query)
    if erp_answer is not None:
        return erp_answer

    # ERP planned vs actual (

    # Recorded history coverage (first/last recorded date, which machines have records at all).
    if re.search(r"\b(first|earliest|oldest)\b.{0,40}\b(last|latest|newest|most\s+recent)\b.{0,30}\b(record|recorded|"
                 r"data|dates?)\b|\b(record|recorded|data|history)\s+coverage\b|\bhow\s+far\s+back\b|"
                 r"\bmachines?\s+(?:have|has|with)\s+no\s+(?:records|data|history)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        return {"intent": "manufacturing", "function": "get_data_coverage", "arguments": {"machine_ids": ids or None}}

    # Share questions answered by an existing single-machine breakdown:
    # "good parts versus rejected parts", "percentage rejected" -> rejection (production, rejected, good, rate);
    # "fraction of lost time that is setup" -> downtime by reason (setup is one of FactoryDB's downtime reasons).
    one = extract_machine_mentions(query, allow_fallback_span=False)
    if len(one) == 1:
        if re.search(r"\bgood\b.{0,40}\b(versus|vs\.?|and|or)\b.{0,20}\breject\w*|\breject\w*.{0,40}\b(versus|vs\.?)\b"
                     r".{0,20}\bgood\b|\b(percent\w*|share|fraction|proportion|ratio)\b.{0,40}\breject\w*", query, re.I):
            return {"intent": "manufacturing", "function": "get_machine_rejection", "arguments": {"machine_id": one[0]}}
        if re.search(r"\bsetup\b", query, re.I) and re.search(r"\b(fraction|share|percent\w*|proportion|portion)\b", query, re.I) \
                and re.search(r"\b(lost\s+time|downtime|down\s*time|stoppages?|other\s+downtime)\b", query, re.I):
            return {"intent": "manufacturing", "function": "get_machine_downtime", "arguments": {"machine_id": one[0]}}

    # Per-period trends (analytics/trends.py) for named machines: weekly/monthly/quarterly/yearly values, busiest or
    # worst period, median daily value, day-over-day change, days with output, periods above a threshold.
    trend = _trend_request(query)
    if trend:
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if ids:
            args = dict(trend)
            if len(ids) == 1:
                args["machine_id"] = ids[0]
            else:
                args["machine_ids"] = ids
            return {"intent": "manufacturing", "function": "get_metric_trend", "arguments": args}

    # ERP planned vs actual ("planned and actual production quantities for HMC-2 orders", "compare planned and
    # actual quantities for HMC-2 and VC-38"): order/task quantities, never the production-screen summary.
    if re.search(r"\bplanned\b.{0,40}\b(actual|produced|output)\b|\b(actual|produced)\b.{0,40}\bplanned\b", query, re.I) \
            or re.search(r"\b(machine\s+)?orders?\b", query, re.I) and re.search(r"\b(planned|ordered|actual)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        return {"intent": "manufacturing", "function": "get_production_order_progress",
                "arguments": {"machine_ids": ids or None}}

    production_compare = bool(
        re.search(r"\b(compare|comparison|versus|vs\.?)\b", query, re.I)
        and re.search(r"\b(total\s+)?production\b|\boutput\b", query, re.I)
    )
    if production_compare:
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) >= 2:
            return {"intent": "manufacturing", "function": "get_production_summary",
                    "arguments": {"machine_ids": ids, "calculation_method": "production_screen"}}

    # "Why is OEE low on HMC-2?", "What is causing production losses on VC-9?", "Show complete manufacturing
    # performance for HMC-2": an evidence investigation across OEE, time states, downtime, setup, alarms, rejection.
    # "Production (performance) overview / summary" of one machine: production totals, good parts and shift
    # breakdown (Production screen) - not the loss investigation, which has no production totals.
    if re.search(r"\bproduction\b.{0,25}\b(overview|summary|report)\b|\b(overview|summary)\s+of\s+production\b", query, re.I) \
            and not re.search(r"\b(why|cause\w*|explain|investigat\w*|loss(?:es)?|compare|comparison|versus|vs\.?)\b",
                              query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "get_machine_production_summary",
                    "arguments": {"machine_id": ids[0], "calculation_method": "production_screen"}}

    investigation = (
        re.search(r"\b(why|cause[sd]?|causing|reasons?\s+for|root\s+cause|explain|investigat\w*|diagnos\w*|"
                  r"contribut\w*|driv(?:e|es|ing|er|ers))\b", query, re.I)
        and re.search(r"\b(oee|performance|availability|production|output|losses?|lost|low|efficiency|"
                      r"productivity)\b", query, re.I)
    ) or re.search(r"\b(complete|overall|full|total|entire)\s+(?:manufacturing\s+|machine\s+|production\s+)?"
                   r"performance\b|\bperformance\s+(?:summary|overview|report|picture)\b|"
                   r"\bproduction\s+loss(?:es)?\b", query, re.I)
    if investigation and not _is_machine_ranking_question(query) \
            and not re.search(r"\b(compare|comparison|versus|vs\.?)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "investigate_machine_performance",
                    "arguments": {"machine_id": ids[0]}}

    # Shift-wise analysis of one machine (analytics/shift_analytics.py): OEE family, downtime, rejection or production
    # per configured shift. Several metrics including OEE use the OEE family, whose rows also carry parts/rejected.
    shift_q = re.search(r"\b(shifts?|shift-wise|shiftwise|shift\s+by\s+shift|overnight)\b", query, re.I)
    if shift_q:
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            wanted = [m for m, pat in (("oee", r"\boee\b"), ("availability", r"\bavailability\b"),
                                       ("performance", r"\bperformance\b"), ("quality", r"\bquality\b"),
                                       ("downtime", r"\b(downtime|down\s*time|stoppages?)\b"),
                                       ("rejection", r"\b(reject\w*|scrap)\b"),
                                       ("production", r"\b(produc\w*|output|parts?|good\s+parts?)\b"))
                      if re.search(pat, query, re.I)]
            oee_family = [m for m in wanted if m in ("oee", "availability", "performance", "quality")]
            metric = "oee" if (len(wanted) > 1 and oee_family) else (wanted[0] if wanted else None)
            if metric is None:
                pass                                   # no metric named: the per-shift production rules below decide
            elif metric == "production":
                return {"intent": "manufacturing", "function": "get_machine_production_summary",
                        "arguments": {"machine_id": ids[0], "calculation_method": "production_screen"}}
            else:
                return {"intent": "manufacturing", "function": "get_shift_analytics",
                        "arguments": {"machine_id": ids[0], "metric": metric}}

    # Maintenance priorities / recommendations are not offered (removed on review): a maintenance, servicing or
    # inspection question gets a short "not available" answer instead of another analysis.
    if re.search(r"\b(maintenance|maintain|inspect(?:ion)?|servic(?:e|ing)|preventive)\b", query, re.I) \
            and not re.search(r"\b(compare|comparison|versus|vs\.?)\b", query, re.I):
        return {"intent": "manufacturing", "function": None, "deterministic": "maintenance_not_available",
                "arguments": {}}

    # Alarm history / counts / codes for one machine (current alarms are routed before this block).
    if re.search(r"\b(alarms?|alarm\s+codes?|notifications?)\b", query, re.I) \
            and not _is_machine_ranking_question(query) \
            and not re.search(r"\b(compare|comparison|versus|vs\.?|downtime|oee)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "get_machine_alarm_history",
                    "arguments": {"machine_id": ids[0]}}

    if re.search(r"\b(rejection\s+rate|reject(?:ion|ed)?\s+percentage|scrap\s+rate)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "get_machine_rejection",
                    "arguments": {"machine_id": ids[0]}}

    # "How many parts were rejected on HMC-2": a rejection question about one machine. Without this the
    # word "parts" sent it to the production-summary block below.
    rejection_words = re.search(r"\b(reject(?:ed|ion|ions|s)?|scrap(?:ped)?)\b", query, re.I)
    if rejection_words and not re.search(r"\b(compare|comparison|versus|vs\.?|oee|downtime)\b", query, re.I) \
            and not _is_machine_ranking_question(query):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "get_machine_rejection",
                    "arguments": {"machine_id": ids[0]}}

    if (re.search(r"\b(downtime|down\s*time|stoppage|stoppages)\b", query, re.I)
            and not re.search(r"\b(oee|production|rejection|setup|alarm|alarms)\b", query, re.I)):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        compare = bool(re.search(r"\b(compare|comparison|versus|vs\.?|across)\b", query, re.I))
        plant_scope = bool(re.search(
            r"\b(plant|factory|plant\s*[- ]?wide|factory\s*[- ]?wide|overall|all\s+machines|"
            r"across\s+(?:all\s+)?machines)\b", query, re.I))
        if compare and len(ids) >= 2:
            # compare_machine_analytics keeps a machine when one metric (e.g. rejection) is missing (baseline V14).
            return {"intent": "manufacturing", "function": "compare_machine_analytics",
                    "arguments": {"machine_ids": ids}}
        if plant_scope:
            return {"intent": "manufacturing", "function": "get_downtime_analytics",
                    "arguments": {}}
        if ids:
            return {"intent": "manufacturing", "function": "get_machine_downtime",
                    "arguments": {"machine_id": ids[0]}}
        if compare:
            return {"intent": "manufacturing", "function": "get_downtime_analytics",
                    "arguments": {}}
    shift_request = re.search(
        r"\b(each|per|by|every)\s+(?:(?:configured|defined|individual|single|production)\s+)?shifts?\b|"
        r"\bshiftwise\b|\bshift-wise\b|"
        r"\b(highest|most\s+productive|best)[-\s]+(?:production[-\s]+)?shift\b|"
        r"\bwhich\s+shift\b.{0,80}\b(highest|most)\s+(?:production|parts?|units?|output)\b",
        query, re.I)
    # "Which shift performs best on VC-9?" / "compare shifts": FactoryDB reports production per configured shift
    # (Production screen), so shift performance is answered from that per-shift production.
    shift_performance = re.search(
        r"\bwhich\s+shift\b.{0,60}\b(best|worst|better|highest|lowest|most|least|top|perform\w*)\b|"
        r"\b(compare|comparison\s+of)\s+(?:all\s+)?(?:the\s+)?(?:configured\s+)?shifts\b|\bshift\s+(?:performance|comparison)\b",
        query, re.I)
    if shift_performance and not re.search(r"\b(oee|downtime|alarm|alarms|rejection|setup)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "get_machine_production_summary",
                    "arguments": {"machine_id": ids[0], "calculation_method": "production_screen"}}
    if re.search(r"\b(production|output|produced?|parts?|units?)\b", query, re.I) and shift_request:
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        if len(ids) == 1:
            return {"intent": "manufacturing", "function": "get_machine_production_summary",
                    "arguments": {"machine_id": ids[0], "calculation_method": "production_screen"}}
        if ids:
            return {"intent": "manufacturing", "function": "get_production_summary",
                    "arguments": {"machine_ids": ids, "calculation_method": "production_screen"}}
    output_request = re.search(
        r"\bproduction[- ]output\b|\boutput records?\b|\bproduction records?\b|"
        r"\brecorded (?:production|output|rejection)(?: quantities?)?\b|"
        r"\b(?:output|rejection) quantities?\b", query, re.I)
    if output_request:
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        args = {"machine_ids": ids or None}
        if re.search(r"\bplanned?\s+date\b|\bplan(?:ned)?\s+dates?\b", query, re.I):
            args["date_basis"] = "planned_date"
        elif re.search(r"\bexecution\s+start\b|\bstart\s+of\s+execution\b", query, re.I):
            args["date_basis"] = "execution_start"
        elif re.search(r"\bexecution\s+finish\b|\bfinish\s+of\s+execution\b|\bcompletion\s+date\b", query, re.I):
            args["date_basis"] = "execution_finish"
        if re.search(r"\bfrom\b|\bbetween\b|\bafter\b|\bbefore\b|\bsince\b|\bduring\b|\bon\s+\d", query, re.I):
            args["start_date"] = None
            args["end_date"] = None
        return {"intent": "manufacturing", "function": "get_production_output", "arguments": args}
    # plain "orders" only when no placeholder period is named ("orders imported between two dates" asks for the dates)
    if re.search(r"\b(production\s+orders?|work\s+orders?|production\s+tasks?)\b", query, re.I) or (
            _BARE_ORDERS.search(query) and not analytics_patterns._PLACEHOLDER_PERIOD.search(query)):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        args = {"machine_ids": ids or None}
        # Order-side fields (planned/ordered quantity, material, operation) live in the imported ERP
        # order rows; a question about them must keep the order join even when it says "tasks".
        needs_order_fields = re.search(
            r"\b(?:planned\s+(?:vs\.?|versus|quantit\w*|qty|amount)|plan\s+(?:vs\.?|versus)|ordered|"
            r"material|operations?\s+(?:text|description)|versus|vs\.?|compar\w*)\b", query, re.I)
        task_request = (re.search(r"\b(tasks?|task\s+list|work\s+cent(?:re|er)s?)\b", query, re.I)
                        and not re.search(r"\borders?\b", query, re.I) and not needs_order_fields)
        if task_request:
            args["tasks_only"] = True
        named_status = task_status_in(query)
        if named_status is not None:
            args["status"] = named_status                      # "aborted tasks", "orders on hold"
        if re.search(r"\b(latest|newest|most\s+recent)\b", query, re.I):
            args["latest"] = True
        order_match = re.search(
            r"\b(?:order\s+(?:number|no\.?)\s*|order\s*#\s*)([A-Z0-9][A-Z0-9_-]{3,})\b|"
            r"\border\s+(\d{4,})\b", query, re.I)
        if order_match:
            args["order"] = order_match.group(1) or order_match.group(2)
        has_date_filter = bool(re.search(
            r"\b(from|between|after|before|since|during|on|in)\b|"
            r"\b\d{1,2}[-/]\d{1,2}[-/]\d{4}\b|\b\d{4}-\d{1,2}-\d{1,2}\b", query, re.I))
        if has_date_filter and re.search(r"\b(created?|creation|issued|imported)\b", query, re.I):
            # Import/closure/planning timestamps are not an order-created date.
            args["date_basis"] = "order_created"
        elif re.search(r"\b(completed|completion)\b", query, re.I):
            args["date_basis"] = "execution_finish"
            args["status"] = 2  # FactoryDB UI maps status 2 to COMPLETED (status 3 is ABORTED).
        elif re.search(r"\b(planned|scheduled|plan date|schedule date)\b", query, re.I):
            args["date_basis"] = "planned_date"
        elif re.search(r"\b(execution start|started|start of execution)\b", query, re.I):
            args["date_basis"] = "execution_start"
        elif re.search(r"\b(executed|execution|produced)\b", query, re.I):
            args["date_basis"] = None  # ask which execution boundary defines the requested period
        if re.search(r"\b(from|between|after|before|since|during|on\s+\d)\b", query, re.I):
            args["start_date"] = None
            args["end_date"] = None
        return {"intent": "manufacturing", "function": "get_production_order_progress", "arguments": args}
    if re.search(r"\bsetup\s+(?:history|time|duration|hours?)\b|\b(?:time|duration)\s+for\s+setup\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        args = ({"machine_id": ids[0]} if len(ids) == 1 else
                {"machine_ids": ids} if ids else {"machine_id": None})
        return {"intent": "manufacturing", "function": "get_machine_setup_time", "arguments": args}

    # Deterministic generalized routing for plain production-volume questions.
    # This uses the same catalogue-backed machine extraction and existing
    # Production-screen tool for totals, trends, comparisons, and plant scope.
    # Record/order requests are handled by their source-specific tools above.
    production_metric = bool(re.search(r"\b(production|produced|parts?|output|throughput)\b", query, re.I))
    if production_metric and _is_machine_ranking_question(query):
        # "Which machine produced the second highest ...", "Which of them has the lowest production?":
        # ranking ACROSS machines belongs to the router's rank_machines_by_metric decision
        # (including its contextual machine_ids), not to a production-summary call.
        return None
    if production_metric and not re.search(r"\b(production\s+(?:records?|tasks?|orders?)|output records?)\b", query, re.I):
        ids = extract_machine_mentions(query, allow_fallback_span=False)
        unresolved_refs = [] if ids else _explicit_machine_reference_tokens(query)
        comparison = bool(re.search(r"\b(compare|comparison|versus|vs\.?)\b", query, re.I))
        plant_scope = _has_plant_scope(query)
        selected_machines = ids or unresolved_refs
        if selected_machines and (comparison or len(selected_machines) > 1):
            return {"intent": "manufacturing", "function": "get_production_summary",
                    "arguments": {"machine_ids": selected_machines, "calculation_method": "production_screen"}}
        if len(selected_machines) == 1:
            return {"intent": "manufacturing", "function": "get_machine_production_summary",
                    "arguments": {"machine_id": selected_machines[0], "calculation_method": "production_screen"}}
        if plant_scope:
            return {"intent": "manufacturing", "function": "get_production_summary",
                    "arguments": {"calculation_method": "production_screen"}}
    return None


def _is_non_machine_entity_value(value) -> bool:
    """
    True when `value` (a raw machine-param value the router extracted
    from the user's own wording) names only known non-machine IT/office
    nouns - e.g. "server", "the database" - and nothing that could be a
    real machine ID/name/alias. This is a last-resort guard: even if the
    router mis-decides route_type=FUNCTION_CALL for a query like "why
    was the server down" (despite the routing prompt now instructing it
    not to), this stops that value from ever being resolved/validated as
    a manufacturing machine.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    words = re.findall(r"[A-Za-z0-9]+", value.lower())
    if not words:
        return False
    return all(w in NON_MACHINE_ENTITIES for w in words)


# A query beginning with "why", "why was/is/did/were/does/do", "reason
# for", or "cause of". NOT used for routing here (that is the LLM
# Router's job - see llm/router.py's own "why" rule, which already
# routes these to get_machine_downtime). Kept in this module only
# because llm/assistant.py imports it for a POST-routing, POST-backend-
# execution check: whether a "why"/"reason for"/"cause of" query's
# downtime result came back with no reason/cause breakdown at all, so a
# fixed "no root cause on record" sentence can be shown instead of
# asking the Response LLM to guess a cause the data doesn't contain (see
# assistant.py's _why_query_missing_root_cause).
_WHY_PATTERN = re.compile(
    r"^\s*(why(\s+(was|is|did|were|does|do))?\b|reason\s+for\b|cause\s+of\b)",
    re.IGNORECASE,
)


def _validate_machine_params(function_name, arguments):
    """
    Pure parameter validation for single-machine params - NOT a routing
    decision. This never reads the raw user_query and never compares a
    machine value against the current query's text. It only:
      - normalizes casing/aliasing of whatever machine value the LLM
        Router itself already put in `arguments` (e.g. "tc-28" -> "TC-28",
        or a machine NAME the router used instead of its ID) via the
        existing DB-backed resolver, and
      - clears a value that the resolver cannot match to any real
        machine at all, so it falls through to the normal "please
        specify a valid machine" path downstream instead of being
        silently sent to the backend as garbage.

    Whether a machine value is "stale" (carried over from an earlier,
    unrelated turn) is the LLM Router's own call to make when it reads
    conversation History (see llm/router.py's CONTEXT RULE) - Python
    does not second-guess that by comparing the router's structured
    output against the raw query text.
    """
    arguments = dict(arguments)
    resolver = get_resolver()
    for p in _MACHINE_PARAM_NAMES:
        value = arguments.get(p)
        if not value:
            continue
        resolved_id, candidates = resolver.id_from_name_or_id(str(value))
        if resolved_id:
            arguments[p] = resolved_id
        elif not candidates:
            # Preserve the Router-supplied value so the assistant's
            # authoritative DB existence check can report the invalid
            # machine BEFORE asking for any other missing parameter.
            # Clearing it here would incorrectly turn an invalid machine
            # into a missing-parameter clarification.
            arguments[p] = value
    return arguments


# Plant-wide function -> its machine-specific counterpart. Used only for
# the reconciliation below: the router's OWN structured output can be
# internally inconsistent (it selected a plant-wide function but also
# put a real machine_id in `arguments`) - this reconciles that using
# only the router's own arguments, never the raw query text, and never
# changes the function when the router's arguments carry no machine_id
# at all (that plant-wide choice is left standing, exactly as returned).
_PLANT_TO_MACHINE_FUNCTION = {
    "get_oee_analytics": "calculate_oee",
    "get_downtime_analytics": "get_machine_downtime",
    "get_rejection_analytics": "get_machine_rejection",
    "get_production_summary": "get_machine_production_summary",
    "get_plant_production_summary": "get_machine_production_summary",
}


def _correct_plant_vs_machine_scope(function_name, arguments):
    """
    Reconciles ONLY an internally-inconsistent router response: the
    router picked a plant-wide function but its OWN structured
    `arguments` already carry a real machine_id (e.g. it filled
    machine_id="TC-28" on get_oee_analytics, whose schema doesn't even
    have that parameter). This is schema-constraint enforcement on the
    router's own output, not a semantic decision: it never reads the raw
    query text, never extracts a machine from it, and leaves the
    router's plant-wide choice fully standing whenever its arguments
    don't already name a machine.
    """
    machine_function = _PLANT_TO_MACHINE_FUNCTION.get(function_name)
    if not machine_function:
        return function_name, arguments

    machine_id = arguments.get("machine_id")
    if not machine_id:
        return function_name, arguments

    arguments = dict(arguments)
    return machine_function, arguments


def _normalize_compare_arguments(function_name, arguments):
    """
    Pure parameter normalization for compare_machine_analytics - NOT a
    routing decision and NOT a semantic re-interpretation of the user's
    query. It never reads the raw query text and never changes which
    machines are being compared; it only cleans up the shape of what the
    LLM Router itself already returned:
      - drops the legacy machine1/machine2 keys (compare_machine_analytics'
        schema is machine_ids only - see llm/function_schemas.py), so a
        stale/alternate key from the model can never leak through as a
        dead argument the backend doesn't accept.
      - upper-cases whatever machine_ids the router itself supplied, to
        match the canonical ID format machine_resolver expects.
    Whether the router got the list of machines right is the LLM
    Router's job (see llm/router.py's MULTI-machine comparison examples,
    e.g. "Compare HMC-2, TC-28 and VC-9" -> all three machine_ids),
    not something Python re-derives from the query text.
    """
    if function_name != "compare_machine_analytics":
        return arguments

    arguments = dict(arguments)
    arguments.pop("machine1", None)
    arguments.pop("machine2", None)

    machine_ids = arguments.get("machine_ids")
    if isinstance(machine_ids, list) and machine_ids:
        arguments["machine_ids"] = [str(m).upper() for m in machine_ids if m]

    return arguments


# NOTE: intent classification for GENERAL_CHAT vs OUT_OF_SCOPE is decided
# entirely by the router's own semantic (LLM) judgment in llm/router.py -
# there is deliberately no keyword/phrase whitelist here to re-check or
# override that decision. A hardcoded list of exact phrases ("thanks",
# "who are you", "what can you do", ...) cannot generalize to every
# paraphrase of the same intent (e.g. "what are your capabilities?", "how
# do I use this assistant?"), and would silently reclassify a correctly
# understood request just because it didn't happen to match one of the
# enumerated strings. The router prompt already carries the semantic rule
# ("GENERAL_CHAT = ONLY thanks/bye/ok/yes/cool/who are you/what can you do
# - never entertainment or trivia requests") as guidance for the model's
# own understanding, not as a second, code-side pattern match performed
# after the fact.


def select_function(user_query: str, chat_history=None) -> dict:
    """
    Single entry point used by llm/assistant.py. Makes exactly one LLM
    call (via llm.router.route_query) to decide intent + function +
    arguments, then reshapes that decision into the dict shape the rest
    of the pipeline already expects. Never executes a backend function
    and never normalizes/validates arguments itself.

    Which top-level route_type applies (a manufacturing function call,
    greeting, general chat, out of scope, gibberish, or a genuine
    clarification) is entirely the LLM Router's decision - see
    llm/router.py's STEP 1. This function trusts that decision as given;
    it does not re-parse the raw query text to second-guess or override
    it. If the router misclassifies a query, the fix belongs in the
    router's prompt/schema (llm/router.py), not in a Python heuristic
    here.

    For any non-manufacturing route this returns a classification only -
    "intent" plus a "conversational_intent" label - and no reply text.
    Generating the actual reply is llm/assistant.py's job (see
    generate_conversational_response there), which makes its own
    lightweight LLM call once it knows this classification.
    """
    current_state = _current_state_selection(user_query)
    if current_state is not None:
        return current_state
    specialized = _specialized_tool_selection(user_query)
    if specialized is not None:
        return specialized
    from llm import analytics_patterns
    patterned = analytics_patterns.select(user_query, extract_machine_mentions)
    if patterned is not None:
        return patterned
    route = route_query(user_query, chat_history)
    route_type = route.get("route_type")

    if route_type == "GREETING":
        return {"intent": "conversational", "conversational_intent": "greeting"}

    if route_type == "GENERAL_CHAT":
        return {"intent": "conversational", "conversational_intent": "general_chat"}

    if route_type == "OUT_OF_SCOPE":
        return {"intent": "out_of_scope", "conversational_intent": "out_of_scope"}

    if route_type == "GIBBERISH":
        return {"intent": "gibberish", "conversational_intent": "gibberish"}

    if route_type == "CLARIFICATION":
        reason = route.get("reason") or ""
        # No deterministic Python safety net here anymore: whether this
        # query needs clarification is entirely the LLM Router's call
        # (see llm/router.py's STEP 1, which already treats a named
        # metric, a comparison, or a maintenance/servicing question as a
        # complete FUNCTION_CALL on its own). Python does not re-parse
        # the raw query text to second-guess that verdict - if the
        # router is wrong here, the fix belongs in the router's
        # prompt/schema, not in a regex layer on top of it.
        if reason in _ROUTER_FAILURE_REASONS:
            return {"intent": "incomplete", "conversational_intent": "incomplete"}
        if reason == "multiple_analytics_requested":
            # The router itself already decided this message asks for
            # 2+ distinct manufacturing operations at once - never
            # executed, always a single "please pick one" clarification
            # (see llm/router.py's STEP 1). Python never parses the
            # query text to build/execute multiple calls itself.
            return {"intent": "multi_analytics", "conversational_intent": "multi_analytics"}
        if reason == "multiple_machines_single_operation":
            # Section 6: one metric, but 2+ machines named for a
            # function that only takes a single machine_id, with no
            # explicit request to compare them. The router already chose
            # the single-machine function and listed every machine named
            # (see llm/router.py's own rule) - Python only normalizes the
            # shape of that machine list (casing, non-machine-entity
            # guard), it never guesses which single machine was meant and
            # never decides on its own that this is a comparison.
            machine_ids = route.get("arguments", {}).get("machine_ids") or []
            if isinstance(machine_ids, list):
                machine_ids = [
                    str(m).upper() for m in machine_ids
                    if m and not _is_non_machine_entity_value(m)
                ]
            else:
                machine_ids = []
            other_args = {
                k: v for k, v in (route.get("arguments") or {}).items() if k != "machine_ids"
            }
            return {
                "intent": "multiple_machines_choice",
                "conversational_intent": "multiple_machines_choice",
                "function": route.get("function"),
                "machine_ids": machine_ids,
                "arguments": other_args,
            }
        # reason == "ambiguous_request", or any other genuine
        # can't-tell-which-metric case the router flagged.
        return {"intent": "incomplete", "conversational_intent": "incomplete"}

    # route_type == "FUNCTION_CALL"
    function_name = route.get("function")
    arguments = route.get("arguments") or {}
    if not isinstance(arguments, dict):
        arguments = {}

    # Last-resort guard: never let a FUNCTION_CALL through when the only
    # "machine" value present is actually a known non-machine IT/office
    # noun (e.g. the router extracting machine_id="server" from "why was
    # the server down") - see _is_non_machine_entity_value's docstring.
    # This never fires for a real machine mention (TC-28, "HMC -2",
    # etc), only for values that are entirely made of words in
    # NON_MACHINE_ENTITIES.
    for _param in _MACHINE_PARAM_NAMES:
        if _param in arguments and _is_non_machine_entity_value(arguments.get(_param)):
            return {"intent": "out_of_scope", "conversational_intent": "out_of_scope"}
    _ids_value = arguments.get("machine_ids")
    if isinstance(_ids_value, list) and _ids_value and all(
        _is_non_machine_entity_value(v) for v in _ids_value
    ):
        return {"intent": "out_of_scope", "conversational_intent": "out_of_scope"}

    # Which function/operation this query needs (a comparison, a
    # ranking, a single-metric lookup, ...) is decided entirely by the
    # LLM Router - see llm/router.py's CONTEXT RULE and ranking/
    # comparison examples. Python does not re-inspect the raw query text
    # here to swap in a different function; it only normalizes the shape
    # of the arguments the router already returned for the function it
    # already picked (legacy key cleanup, ID casing).
    arguments = _normalize_compare_arguments(function_name, arguments)

    # Machine-specific routing always outranks plant-wide routing - see
    # _correct_plant_vs_machine_scope's docstring: this reconciles the
    # router's own function+arguments, never the raw query text.
    function_name, arguments = _correct_plant_vs_machine_scope(function_name, arguments)

    # Parameter validation only (DB-backed normalization/existence
    # check) - see _validate_machine_params's docstring. Never compares
    # against the raw query text.
    arguments = _validate_machine_params(function_name, arguments)

    # No semantic extraction happens after routing. Optional semantic
    # parameters such as rank_requests/requested_metric must come from the
    # Router's structured arguments when they are needed. Python preserves
    # them, validates their shape, and passes them downstream; it does not
    # derive them from user_query.

    return {
        "intent": "manufacturing",
        "function": function_name,
        # never let a None/malformed "arguments" value reach the caller -
        # process_query always does `dict(arguments)` on this.
        "arguments": arguments,
    }
