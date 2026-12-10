"""Questions that ask for several measures of the same scope and period at once.

"What is the production and downtime of HMC-2 last week" names two measures joined by "and": each measure is
answered by its own existing function (same machine or plant scope, same period) and the answers are combined into
one reply (llm/assistant.py, multi_analytics_call). Only a plain list of measures qualifies - the measures must be
joined directly by "and", ",", "&", "plus", "as well as" or "along with". Comparisons, rankings, trends, shift-wise
or current-state questions, and questions naming several machines keep their usual single-function handling.
"""
from __future__ import annotations

import re
from typing import List, Optional

# (measure, label, pattern, machine function, plant function or None)
MEASURES = (
    ("oee", "OEE", r"\boee\b|\boverall\s+equipment\s+effectiveness\b", "calculate_oee", "get_oee_analytics"),
    ("production", "Production", r"\bproduction\b|\boutput\b|\bparts\s+produced\b",
     "get_machine_production_summary", "get_production_summary"),
    ("downtime", "Downtime", r"\bdown\s*time\b|\bstoppages?\b", "get_machine_downtime", "get_downtime_analytics"),
    ("rejection", "Rejections", r"\brejections?\b|\brejected\s+parts\b|\bscrap\b",
     "get_machine_rejection", "get_rejection_analytics"),
    ("setup", "Setup time", r"\bsetup\s+time\b|\bset-?ups?\b|\bchangeovers?\b", "get_machine_setup_time", None),
    ("alarms", "Alarms", r"\balarm\s+history\b|\balarms?\b", "get_machine_alarm_history", None),
)
MAX_MEASURES = 4
# Extra arguments a measure's function needs beyond scope and period.
EXTRA_ARGUMENTS = {"get_machine_production_summary": {"calculation_method": "production_screen"},
                   "get_production_summary": {"calculation_method": "production_screen"}}

_QUALIFIER = (r"(?:\s+(?:rate|time|history|summary|count|numbers?|figures?|hours?|details?|data|records?|analysis|"
              r"analytics|reports?|breakdown|overview|stats|statistics))?")
_JOINER = re.compile(r"^" + _QUALIFIER + r"\s*(?:,\s*(?:and\s+)?|and\s+|&\s*|plus\s+|as\s+well\s+as\s+|along\s+with\s+)"
                     r"(?:the\s+|its\s+|their\s+|total\s+)?$", re.I)
_NOT_A_LIST_OF_MEASURES = re.compile(
    r"\b(compare|comparison|versus|vs\.?|which\s+(?:of\s+\w+\s+)?machines?|highest|lowest|most|least|top|best|worst|"
    r"rank\w*|trend\w*|current(?:ly)?|right\s+now|daily|"
    r"day[- ]?wise|per\s+day|each\s+day|why)\b", re.I)
# Shift-wise wording: such a question is answered per configured shift (shift_measures), not as a plain list.
SHIFT_WORDS = re.compile(r"\b(shift[- ]?wise|by\s+shifts?|per\s+shift|(?:for\s+)?each\s+shift|across\s+shifts)\b", re.I)


def _mentions(query: str):
    found = []
    for measure, _label, pattern, _m, _p in MEASURES:
        for match in re.finditer(pattern, query, re.I):
            found.append((match.start(), match.end(), measure))
    found.sort()
    # drop matches nested inside an earlier one (e.g. "alarm" inside "alarm history")
    kept = []
    for item in found:
        if kept and item[0] < kept[-1][1]:
            continue
        kept.append(item)
    return kept


def measures_in(query: str) -> List[str]:
    """The measures a question lists, in order, when it is a plain list of two or more; else []."""
    query = query or ""
    if _NOT_A_LIST_OF_MEASURES.search(query) or SHIFT_WORDS.search(query):
        return []
    return _listed(query, minimum=2)


def measures_named(query: str) -> List[str]:
    """The measure(s) a plain question asks for - one, or a list joined by and / , - used when several machines are
    named ("OEE of HMC-2 and VTL-4", "OEE and downtime of HMC-2 and VTL-4"); [] for comparisons, rankings,
    trends and shift-wise questions, which have their own handling."""
    query = query or ""
    if _NOT_A_LIST_OF_MEASURES.search(query) or SHIFT_WORDS.search(query):
        return []
    return _listed(query, minimum=1)


def shift_measures(query: str) -> List[str]:
    """The measures of a shift-wise question ("downtime and OEE of HMC-2 and VTL-4 yesterday shiftwise"): one
    measure, or a plain list of several; [] when the question is not shift-wise or is not a plain request."""
    query = query or ""
    if not SHIFT_WORDS.search(query):
        return []
    rest = SHIFT_WORDS.sub(" ", query)
    if _NOT_A_LIST_OF_MEASURES.search(rest):
        return []
    return _listed(rest, minimum=1)


def _listed(query: str, minimum: int) -> List[str]:
    spans = _mentions(query)
    if len({m for _, _, m in spans}) < minimum:
        return []
    # every measure mentioned must be part of ONE list joined by and / , / & ...
    for (_, end, measure), (start, _, nxt) in zip(spans, spans[1:]):
        if measure == nxt or not _JOINER.match(query[end:start]):
            return []
    ordered = []
    for _, _, measure in spans:
        if measure not in ordered:
            ordered.append(measure)
    return ordered if len(ordered) <= MAX_MEASURES else []


def label(measure: str) -> str:
    """Display name of a measure; a measure outside this list (e.g. a shift-wise "availability") is shown by its
    answer_builder label."""
    found = next((lbl for m, lbl, *_ in MEASURES if m == measure), None)
    if found:
        return found
    from llm.answer_builder import METRIC_LABEL
    text = METRIC_LABEL.get(measure, measure or "")
    return text[:1].upper() + text[1:]


def function_for(measure: str, plant: bool) -> Optional[str]:
    row = next(r for r in MEASURES if r[0] == measure)
    return row[4] if plant else row[3]


def measure_of(function_name: str) -> Optional[str]:
    return next((r[0] for r in MEASURES if function_name in (r[3], r[4])), None)


def narrowed_query(query: str, measure: str) -> str:
    """The question asked about one measure only: the list of measures is replaced by that measure's own words, so
    each answer is worded for its own measure ("What is the downtime of HMC-2 last week")."""
    spans = _mentions(query or "")
    if len({m for _, _, m in spans}) < 2:
        return query
    own = next((query[s:e] for s, e, m in spans if m == measure), None)
    if own is None:
        return query
    start, end = spans[0][0], spans[-1][1]
    tail = re.match(_QUALIFIER, query[end:], re.I)
    end += tail.end() if tail else 0
    return re.sub(r"\s{2,}", " ", query[:start] + own + query[end:]).strip()
