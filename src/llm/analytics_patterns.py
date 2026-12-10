"""Deterministic routing for clearly worded analytics questions (2026-11-05 question-bank run).

The LLM Router answered 48 of 143 bank questions with an unnecessary clarification ("which metric?",
"which machine?", "which time frame?") and took 50-120 s for many of them (Groq free-tier rate limit).
These patterns name a metric and/or configured machines explicitly, so no LLM is needed:

* rankings        "Which machine has the highest availability?"         -> rank_machines_by_metric
* comparisons     "Compare HMC-2 and VC-38", "Compare OEE across ..."    -> compare / ranking by metric
* single metric   "Show OEE trend for VC-38", "How many alarms on VC-38" -> that metric's function
* performance     "How efficiently is VTL-4 operating?"                  -> investigate_machine_performance
* shift-wise metrics    "Which configured shift has the best OEE on HMC-2?"  -> get_shift_analytics (OEE family,
  downtime, rejection; FactoryDB's OEE/downtime calculations over its configured shift windows). Shift-wise
  setup and alarms have no verified FactoryDB shift calculation -> an explicit "not supported" answer.

Machines come only from the configured registry (``extract_machine_mentions``). "All three machines",
"all machines" and "these machines" without named machines mean the user's authorized fleet.
Dates are never set here: the date stage resolves them (no date = complete available history).
"""
from __future__ import annotations

import re
from typing import Callable, Optional

METRIC_PATTERNS = (
    ("effective_utilization", r"\beffective\s+utili[sz]ation\b"),
    ("capacity_utilization", r"\bcapacity\s+utili[sz]ation\b"),
    ("utilization", r"(?<!effective\s)(?<!capacity\s)\butili[sz](?:ation|ed)\b"),
    ("rejection", r"\b(reject\w*|scrap\w*)\b"),
    ("setup", r"\b(setups?|changeovers?)\b"),
    ("alarms", r"\b(alarms?|notifications?)\b"),
    # "how much was VC-9 down last week" (past tense only: "is VC-9 down" asks for its current state)
    ("downtime", r"\b(downtime|down\s*time|idle|stoppages?|lost\s+time|time\s+lost)\b|"
                 r"\b(?:was|were|been|went)\s+(?:[\w-]+\s+){0,2}down\b"),
    ("availability", r"\bavailability\b"),
    ("quality", r"\bquality\b"),
    ("performance", r"\bperformance\b"),
    ("oee", r"\b(oee|efficiency)\b"),                 # "what was the efficiency of HMC-2 yesterday" (Router: OEE)
    ("production", r"\b(production|produced?|parts|output|units)\b"),
)
OEE_FAMILY = {"oee", "availability", "performance", "quality"}

_COMPARE = re.compile(r"\b(compare|comparison|versus|vs\.?|against)\b", re.I)
_FLEET = re.compile(r"\b(all\s+(?:three|3|the)?\s*machines|these\s+(?:three\s+|3\s+)?machines|"
                    r"across\s+(?:all\s+)?(?:the\s+)?(?:three\s+|3\s+)?machines|every\s+machine|"
                    r"each\s+machine|all\s+three)\b", re.I)
# "which machine produced less parts", "which produced fewer parts yesterday", "which one had more downtime": a
# comparative across machines asks for the extreme. Before 1 Dec 2026 these reached the LLM router on every ask
# (51 s and no answer when Groq rate-limited it); "... more than 500 parts" is a filter, not a ranking (_RANK_THAN).
# ("which one ..." refers back to machines already discussed: left to the follow-up rules, never ranked plant-wide)
_RANK = re.compile(r"\bwhich\s+(?:(?:of\s+(?:the|these)\s+(?:three\s+|3\s+)?)?machines?|(?=produced|made|had|has|"
                   r"ran|recorded|gave))\b.{0,60}?"
                   r"\b(highest|most|lowest|least|best|worst|longest|shortest|top|better|greatest|fewest|"
                   r"less|fewer|lower|smaller|more|higher|greater|larger|bigger)\b", re.I)
_RANK_THAN = re.compile(r"\b(?:less|fewer|lower|smaller|more|higher|greater|larger|bigger)\s+(?:\w+\s+){0,2}than\b", re.I)
_OVERALL = re.compile(r"\b(performs?\s+better|perform\w*\s+best|overall\s+(?:performance|statistics)|"
                      r"needs?\s+the\s+most\s+attention|major\s+performance\s+issues|"
                      r"manufacturing\s+(?:statistics|performance)|complete\s+(?:manufacturing\s+)?performance)\b", re.I)
_SINGLE_PERFORMANCE = re.compile(
    r"\b(how\s+productive|how\s+efficient\w*|losing\s+(?:too\s+much\s+)?time|performance\s+summary|"
    r"manufacturing\s+performance|performance\s+issues|needs?\s+attention|overall\s+statistics|"
    # one machine's whole picture (23 Nov 2026 probe; the Router asked "which measure?"): "what happened on HMC-2
    # yesterday", "full report for VC-38 last week", "everything about NOVA-02 yesterday"
    r"what\s+happened|(?:full|complete|whole)\s+report|everything\s+(?:about|on|for)|all\s+about)\b", re.I)
_SHIFT_WISE = re.compile(r"\b(shift[- ]?wise|by\s+shift|per\s+shift|each\s+(?:configured\s+)?shift|"
                         r"every\s+(?:configured\s+)?shift|which\s+(?:configured\s+)?shift|"
                         r"shifts?\s+(?:with|has|had|have)\s+the\s+(?:highest|lowest|best|worst|most|least))\b", re.I)
# Shift-wise metrics with a FactoryDB-backed per-shift-window calculation (analytics/shift_analytics.py).
SHIFT_METRICS = {"oee", "availability", "performance", "quality", "utilization", "downtime", "rejection"}
_SHIFT_CONFIG = re.compile(r"\b(?:show|list|what\s+are)\b.{0,20}\b(?:configured\s+)?shifts\b(?!.{0,40}\b("
                           r"production|produced|oee|downtime|setup|alarms?|reject\w*)\b)", re.I)


# --- wordings found by the 23 Nov 2026 routing probe (scripts/e2e/question_bank_extra.json): each reached the LLM
# classifier + router (2-4 s, 50-120 s under the Groq free-tier limit) although the question is unambiguous ---------
# Rankings worded without "which machine ... highest": "top 3 machines by OEE", "bottom 5 machines by availability",
# "lowest OEE machine", "best machine yesterday", "rank machines by idle time", "leaderboard of machines by output",
# "which 2 machines had the highest rejection".
_RANK_WORDING = re.compile(
    r"\b(?:top|bottom)\s+\d+\s+machines?\b|"
    r"\b(?:best|worst|lowest|highest|least|most)\s+(?:[a-z-]+\s+){0,2}machines?\b(?!\s+(?:status|state))|"
    r"\brank\w*\s+(?:all\s+|the\s+|my\s+)*machines\b|\bmachines?\s+ranked\b|\bleaderboard\b|"
    r"\bwhich\s+\d+\s+machines\b", re.I)
_RANK_LIMIT = re.compile(r"\b(?:top|bottom|which|best|worst)\s+(\d{1,2})\s+machines\b", re.I)
_RANK_ASC = re.compile(r"\b(bottom|lowest|least|fewest|shortest|worst|less|fewer|lower|smaller)\b", re.I)
# The plant as a whole with one measure and no machine named: "plant OEE this month", "how much did the plant
# produce last week", "plant rejection rate for november", "total changeovers in the plant", "plant availability".
_PLANT_WORDS = re.compile(r"\b(plant|factory|shop\s*floor|whole\s+(?:plant|factory|shop))\b", re.I)
_TREND_OR_SPLIT = re.compile(r"\b(trends?|daily|weekly|monthly|per\s+(?:day|week|month|machine)|by\s+(?:day|week|month|"
                             r"machine)|each\s+(?:day|week|month|machine)|over\s+time|shifts?|shift[- ]?wise)\b", re.I)
PLANT_FUNCTION = {"oee": "get_oee_analytics", "availability": "get_oee_analytics", "performance": "get_oee_analytics",
                  "quality": "get_oee_analytics", "downtime": "get_downtime_analytics",
                  "rejection": "get_rejection_analytics", "production": "get_production_summary",
                  "alarms": "get_alarm_analytics", "setup": "get_plant_setup_time"}
# Alarms across the machines, past or today ("alarm count per machine for november", "machines with alarms today",
# "the entire data of machines ... in the alarm state"): the plant-wide alarm analysis (per machine inside). The
# Router asked "machine-wise or plant-wide?" for all three. Current alarms ("which machines are in alarm") are
# answered from the live status by an earlier rule.
_MACHINES_PLURAL = re.compile(r"\bmachines\b|\bper\s+machine\b|\beach\s+machine\b|\bevery\s+machine\b", re.I)
# The plant as a whole without a measure ("how is the plant doing today", "plant summary for yesterday"): the
# all-machine comparison, as "give me a summary of all machines this month" already is.
_PLANT_SUMMARY = re.compile(r"\b(?:summary|overview|report|doing|perform\w*|going)\b", re.I)
# FactoryDB's shift report is per-shift production (Production screen): "shift report for NOVA-02 yesterday".
_SHIFT_REPORT = re.compile(r"\bshift\s+(?:report|summary|overview)\b", re.I)
# The current state of ONE named machine without "current"/"right now": "is HMC-2 working?", "hmc2 status",
# "what is VTL-4 doing now", "show me live status of VC-38".
_ONE_MACHINE_STATUS = re.compile(r"\b(status|state|doing|working|running|live)\b", re.I)


def ranking_limit(query: str) -> Optional[int]:
    m = _RANK_LIMIT.search(query or "")
    return int(m.group(1)) if m and 0 < int(m.group(1)) <= 50 else None


_PLACEHOLDER_PERIOD = re.compile(
    r"\b(between\s+(?:two|2|some|certain|the)\s+dates|(?:for|over|in)\s+a\s+(?:period|range|time)\s+"
    r"(?:where|when|in\s+which)|(?:some|a\s+certain|any)\s+(?:period|date\s+range))\b", re.I)
_ALL_RECORDS = re.compile(r"\b(?:all\s+(?:the\s+)?(?:available\s+)?(?:records|data|history)|"
                          r"everything\s+recorded)\b", re.I)


def metrics_in(query: str):
    return [name for name, pattern in METRIC_PATTERNS if re.search(pattern, query or "", re.I)]


def _primary_metric(found):
    for name in ("effective_utilization", "capacity_utilization", "utilization", "availability", "quality",
                 "performance"):
        if name in found:
            return name
    return found[0] if found else None


SINGLE_FUNCTION = {
    "production": ("get_machine_production_summary", {"calculation_method": "production_screen"}),
    "oee": ("calculate_oee", {}), "availability": ("calculate_oee", {"requested_metric": "availability"}),
    "performance": ("calculate_oee", {"requested_metric": "performance"}),
    "quality": ("calculate_oee", {"requested_metric": "quality"}),
    "downtime": ("get_machine_downtime", {}), "rejection": ("get_machine_rejection", {}),
    "setup": ("get_machine_setup_time", {}), "alarms": ("get_machine_alarm_history", {}),
    # FactoryDB's utilisation figures come from the same OEE calculation
    "utilization": ("calculate_oee", {"requested_metric": "utilization"}),
    "effective_utilization": ("calculate_oee", {"requested_metric": "effective_utilization"}),
    "capacity_utilization": ("calculate_oee", {"requested_metric": "capacity_utilization"}),
}
UTILIZATION_FAMILY = {"utilization", "effective_utilization", "capacity_utilization"}


def _selection(function, **arguments):
    return {"intent": "manufacturing", "function": function, "arguments": arguments}


def _shift_metric_selection(metric, ids):
    if metric in SHIFT_METRICS:
        return _selection("get_shift_analytics", metric=metric, machine_id=ids[0] if len(ids) == 1 else None)
    return {"intent": "manufacturing", "function": None, "deterministic": "unsupported_shift_metric",
            "arguments": {"metric": metric, "machine_ids": ids}}


def shift_selection(query: str, extract: Callable) -> Optional[dict]:
    """Shift configuration, or an explicit "not supported" for shift-wise metrics other than production."""
    q = query or ""
    if not re.search(r"\bshifts?\b|shift[- ]?wise", q, re.I):
        return None
    ids = extract(q, allow_fallback_span=False)
    if _SHIFT_CONFIG.search(q):
        return {"intent": "manufacturing", "function": None, "deterministic": "shift_configuration",
                "arguments": {"machine_id": ids[0] if len(ids) == 1 else None}}
    metric = _primary_metric(metrics_in(q))
    if _SHIFT_WISE.search(q) and metric and metric != "production":
        return _shift_metric_selection(metric, ids)
    return None


# FactoryDB part-wise / operator-wise OEE and the machine-recorded Work Order report (factory_data/work_order_oee.py).
_PART_WISE = re.compile(r"\b(?:part|product|die|program|item|component)s?[- ]?wise\b|\bpart[- ]?count[- ]?wise\b|"
                        r"\b(?:by|per|for\s+each|each|for\s+every)\s+(?:part|product|program|die|item|component|"
                        r"work\s*-?\s*orders?)s?\b", re.I)
_OPERATOR = re.compile(r"\boperators?\b", re.I)
_WORK_ORDER = re.compile(r"\bwork\s*-?\s*orders?\b|\bworkorders?\b", re.I)
_ERP_ORDER_WORDS = re.compile(r"\b(erp|tasks?|imported|progress|delivery|due|deadline|planned|pending|assigned|"
                              r"not\s+started|in\s+progress|on\s+hold|aborted|completed\s+orders?|order\s+status)\b", re.I)
_ID = r"([A-Za-z]*\d[A-Za-z0-9_-]*)"          # an ID token always contains a digit (never 'for', 'wise', ...)
_WO_ID = re.compile(r"\bwork\s*-?\s*orders?\s*(?:id|no\.?|number|#)?\s*[:#]?\s*" + _ID, re.I)
_PRODUCT_ID = re.compile(r"\b(?:product|part|die)\s*(?:id|no\.?|number|#)?\s*[:#]?\s*" + _ID, re.I)
_OPERATOR_ID = re.compile(r"\boperators?\s*(?:id|no\.?|number|#)?\s*[:#]?\s*" + _ID, re.I)
_PROGRAM_ID = re.compile(r"\bprogram\s*(?:no\.?|number|#)?\s*[:#]?\s*([Oo]\d{2,6}|\d{3,6})\b", re.I)


# FactoryDB Part Count Query: the produced-part list behind the production count (factory_data/production_screen.py).
_PART_LIST = re.compile(
    r"\bpart[- ]?count\s+query\b|\b(?:list|show|display)\b.{0,25}\b(?:produced\s+)?parts\b|\bparts?\s+list\b|"
    r"\b(?:each|every|per|individual)\s+(?:produced\s+)?parts?\b.{0,40}\b(?:cycle|time|duration|start|end)\b|"
    r"\b(?:actual|real|measured)\s+cycle\s+times?\b|\bcycle\s+times?\s+(?:of|for|per)\s+(?:each|every|all)\s+parts?\b|"
    r"\bparts?\s+(?:that\s+)?(?:took|were|was)\s+(?:longer|slower|faster|shorter)\b|"
    r"\b(?:slow|slowest|longest|fastest|quickest)\s+parts?\b|\bpart[- ]by[- ]part\b", re.I)


def part_list_selection(query: str, extract: Callable) -> Optional[dict]:
    """'Part count query', 'list the parts', 'cycle time of each part', 'which parts took longer than the std
    cycle' -> the Production-screen calculation with its per-part list (one machine)."""
    q = query or ""
    if not _PART_LIST.search(q) or set(metrics_in(q)) & (OEE_FAMILY | {"downtime", "rejection", "alarms"}):
        return None
    ids = extract(q, allow_fallback_span=False)
    if len(ids) > 1:
        return None
    return _selection("get_machine_production_summary", machine_id=ids[0] if ids else None,
                      calculation_method="production_screen", part_list=True)


def _first(pattern, q):
    m = pattern.search(q)
    return m.group(1) if m else None


def breakdown_selection(query: str, extract: Callable) -> Optional[dict]:
    """Part-wise OEE, operator-wise OEE and per-work-order production as FactoryDB's reports calculate them.

    * OEE family + operator ("operator-wise OEE", "OEE of operator 9001")          -> get_operator_wise_oee
    * OEE family + part / product / program / work order                           -> get_part_wise_oee
    * work order or "production by part/product" without ERP wording               -> get_work_order_production
      (the work order / product recorded BY THE MACHINE; ERP order progress keeps its own rule)
    "shift-wise / by shift" selects shift granularity, otherwise one row per production day."""
    q = query or ""
    found = metrics_in(q)
    oee_family = bool(set(found) & OEE_FAMILY)
    operator = bool(_OPERATOR.search(q))
    work_order = bool(_WORK_ORDER.search(q))
    # a named product ("for product 100001", "product id 100001") is FactoryDB's work order / part-wise report for it
    part = (bool(_PART_WISE.search(q)) or bool(re.search(r"\b(?:product|part|die)\s*(?:id|no\.?|number|#)\b", q, re.I))
            or bool(_PRODUCT_ID.search(q)))
    if not (operator or work_order or part):
        return None
    if not (operator or work_order) and (_RANK.search(q) or _RANK_WORDING.search(q)):
        return None                                   # "rank machines by parts produced": a ranking, not per part
    if _ERP_ORDER_WORDS.search(q) and not oee_family:
        return None                                   # ERP orders / tasks keep their own rule
    ids = extract(q, allow_fallback_span=False)
    if len(ids) > 1:
        return None                                   # these FactoryDB reports are per machine; leave to the Router
    args = {"machine_id": ids[0] if ids else None,
            "granularity": "shift" if _SHIFT_WISE.search(q) else "day"}
    if oee_family and operator:
        return _selection("get_operator_wise_oee", **args, operator_id=_first(_OPERATOR_ID, q))
    filters = {"product_id": _first(_PRODUCT_ID, q), "work_order_id": _first(_WO_ID, q)}
    if oee_family and (part or work_order):
        return _selection("get_part_wise_oee", **args, **filters, program=_first(_PROGRAM_ID, q))
    other = [mtr for mtr in found if mtr not in ("production",)]
    if (work_order or part) and not other:
        return _selection("get_work_order_production", **args, **filters,
                          operator_id=_first(_OPERATOR_ID, q) if operator else None)
    return None


def select(query: str, extract: Callable) -> Optional[dict]:
    """A deterministic selection for clearly worded questions, or None (the existing rules/Router decide)."""
    q = query or ""
    # A placeholder instead of a period ("between two dates", "a period where ...") names no dates:
    # ask for them directly instead of guessing a range.
    if _PLACEHOLDER_PERIOD.search(q):
        return {"intent": "manufacturing", "function": None, "deterministic": "placeholder_period",
                "arguments": {"metric": _primary_metric(metrics_in(q)),
                              "erp": bool(re.search(r"\b(orders?|tasks?|imported)\b", q, re.I))}}
    if re.search(r"\b(orders?|tasks?|work\s*cent(?:re|er)s?|imported)\b", q, re.I):
        return None                                   # ERP orders/tasks have their own selection rule
    found = metrics_in(q)
    metric = _primary_metric(found)
    ids = extract(q, allow_fallback_span=False)
    fleet = bool(_FLEET.search(q))

    # "Show all available records [before <date>]" with no metric and no single machine: the plant-wide
    # summary of every metric.
    if _ALL_RECORDS.search(q) and not found and len(ids) != 1:
        return _selection("compare_machine_analytics", machine_ids=ids if len(ids) >= 2 else None)

    if _SHIFT_CONFIG.search(q):
        return {"intent": "manufacturing", "function": None, "deterministic": "shift_configuration",
                "arguments": {"machine_id": ids[0] if len(ids) == 1 else None}}

    if _SHIFT_WISE.search(q) and metric and metric not in ("production",):
        return _shift_metric_selection(metric, ids)

    # Rankings across machines ("Which machine has the highest availability / longest downtime?", "top 3 machines
    # by OEE", "bottom 5 machines by availability", "lowest OEE machine", "rank machines by idle time")
    if (_RANK.search(q) or (_RANK_WORDING.search(q) and len(ids) != 1)) and not _SHIFT_WISE.search(q) \
            and not _RANK_THAN.search(q):
        if _OVERALL.search(q) or not metric:
            return _selection("compare_machine_analytics", machine_ids=ids if len(ids) >= 2 else None)
        rank_metric = "oee" if metric == "oee" else metric
        lowest = _RANK_ASC.search(q)                  # same words as before, plus "bottom"
        selection = _selection("rank_machines_by_metric", metric=rank_metric, order="asc" if lowest else "desc",
                               machine_ids=ids if len(ids) >= 2 else None)
        limit = ranking_limit(q)
        if limit:
            selection["arguments"]["limit"] = limit
        return selection

    # Multi-machine comparisons and fleet summaries
    if (_COMPARE.search(q) or _OVERALL.search(q) or fleet) and (len(ids) >= 2 or fleet):
        scope = ids if len(ids) >= 2 else None
        if len(found) == 1 and metric == "production":
            return _selection("get_production_summary", machine_ids=scope, calculation_method="production_screen")
        if len(found) == 1 and metric in ("alarms", "setup", "rejection"):
            return _selection("rank_machines_by_metric", metric=metric, order="desc", machine_ids=scope)
        return _selection("compare_machine_analytics", machine_ids=scope)

    # "Compare HMC-2 with UNKNOWN-MACHINE": keep the unresolved name so validation reports it as unknown
    # instead of the Router asking which machine was meant.
    if _COMPARE.search(q) and len(ids) == 1:
        unknown = [t for t in re.findall(r"\b[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b", q)
                   if not extract(t, allow_fallback_span=False)]
        if unknown:
            return _selection("compare_machine_analytics", machine_ids=[ids[0], unknown[0]])

    # The plant as a whole, one measure, no machine named ("plant OEE this month", "how much did the plant produce
    # last week"): that measure's plant-wide analysis. A trend, a split by day/machine/shift, or several measures
    # keep their own rules / the Router.
    if not ids and found == ["alarms"] and (_MACHINES_PLURAL.search(q) or _PLANT_WORDS.search(q)) \
            and not _COMPARE.search(q) and not re.search(r"\b(trends?|daily|weekly|monthly|over\s+time)\b", q, re.I):
        return _selection("get_alarm_analytics")
    if not ids and not found and _PLANT_WORDS.search(q) and _PLANT_SUMMARY.search(q) \
            and not _TREND_OR_SPLIT.search(q):
        return _selection("compare_machine_analytics", machine_ids=None)
    if len(ids) == 1 and _SHIFT_REPORT.search(q) and not found:
        return _selection("get_machine_production_summary", machine_id=ids[0], calculation_method="production_screen")
    oee_family_only = bool(found) and set(found) <= OEE_FAMILY
    if not ids and _PLANT_WORDS.search(q) and not _COMPARE.search(q) and not _TREND_OR_SPLIT.search(q) \
            and (len(found) == 1 or oee_family_only) and metric in PLANT_FUNCTION:
        function = PLANT_FUNCTION["oee" if oee_family_only and len(found) > 1 else metric]
        extra = {"calculation_method": "production_screen"} if metric == "production" else {}
        # "overall plant performance", "how did the shop floor perform": the plant's OEE (all components), not the
        # performance component - that one only when named as such ("performance rate", "performance %")
        component = metric != "performance" or re.search(r"\bperformance\s+(?:rate|ratio|component|%|percent\w*)\b",
                                                          q, re.I)
        if function == "get_oee_analytics" and metric != "oee" and len(found) == 1 and component:
            extra["requested_metric"] = metric
        return _selection(function, **extra)

    # One machine
    if len(ids) == 1:
        # its current state, without "current"/"right now" ("is HMC-2 working?", "hmc2 status", "what is VTL-4 doing
        # now"): no measure and no period named - a period makes it the status history (earlier rules)
        if not found and _ONE_MACHINE_STATUS.search(q):
            from llm.function_selector import _HISTORICAL_STATE_RE, _PERIOD_WORD_RE
            if not (_PERIOD_WORD_RE.search(q) or _HISTORICAL_STATE_RE.search(q) or _COMPARE.search(q)):
                return _selection("get_current_machine_status", machine_id=ids[0])
        if _SINGLE_PERFORMANCE.search(q) or (_OVERALL.search(q) and not metric):
            return _selection("investigate_machine_performance", machine_id=ids[0])
        if metric in UTILIZATION_FAMILY and not _COMPARE.search(q):
            function, extra = SINGLE_FUNCTION[metric]
            return _selection(function, machine_id=ids[0], **extra)
        if metric in OEE_FAMILY and not _COMPARE.search(q):
            function, extra = SINGLE_FUNCTION["oee" if len({m for m in found if m in OEE_FAMILY}) > 1 else metric]
            return _selection(function, machine_id=ids[0], **extra)
        if metric and not _COMPARE.search(q) and len(found) == 1:
            function, extra = SINGLE_FUNCTION[metric]
            return _selection(function, machine_id=ids[0], **extra)
    return None
