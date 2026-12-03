"""Questions with several parts, each with its own capability, machine and period.

"OEE of HMC-2 on 2026-11-12 and current status of TC-28", "hmc-2 oee and downtime of vc19 of yesterday",
"OEE of HMC-2 last week and alarms of TC-28 yesterday": the question is split into parts at "and" / "," / "also",
each part keeps its own machine(s) and period, and a part that names no machine or period takes it from the other
parts ("hmc-2 oee and downtime of vc19 yesterday": the OEE is for yesterday too). Each part is then answered by the
normal single-question pipeline - same routing, validation and authorization - and the answers are combined.

A list of measures that share one machine and period ("production and downtime of HMC-2 last week") is not a mixed
question: the existing measure list (llm/multi_measure.py) answers it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional

MAX_PARTS = 6

# where one part ends and the next begins. "with", "vs" and "then" also join the words of ONE analysis ("compare
# HMC-2 with VC-9", "downtime with reasons"); a piece that names no analysis of its own is joined back with the
# exact words it was split at, so those questions read as before.
_SPLIT = re.compile(r"(\s*(?:,?\s*\b(?:and\s+)?compare\s+(?:it|this|that|them|those|these|the\s+same)\s+"
                    r"(?:with|to|against)\b\s*|,\s*(?:and\s+)?(?:also\s+)?(?:then\s+)?|;\s*|\.\s+(?:and\s+)?(?:also\s+)?|"
                    r"\band\s+(?:also\s+)?(?:then\s+)?(?:the\s+)?|&\s*|\balso\b\s*|\bthen\b\s*|\bplus\b\s*|"
                    r"\bas\s+well\s+as\b\s*|\b(?:along|together)\s+with\b\s*|\bwith\b\s*|"
                    r"\b(?:vs\.?|versus|compared\s+(?:to|with)|against)\s*))", re.I)
_STATUS = re.compile(r"\b(status|state|running|offline|in\s+alarm|stopped)\b", re.I)
# words that only frame the question ("what is", "tell me") are not a part of their own
_FILLER = re.compile(r"^\s*(?:what\s+(?:is|was|are|were)|tell\s+me|show(?:\s+me)?|give\s+me|get|and|the)\s*$", re.I)


# Every analysis a question can ask for, most specific first: a match is masked before the next pattern is tried,
# so "part-wise OEE" is part-wise OEE (not also OEE), "status history" is not current status, "work order
# production" is not production. Spelling variants users type ("setuptime", "partwise", "down time") are included.
CAPABILITIES = (
    ("partwise", r"\bpart[\s-]*wise(?:\s+(?:oee|performance))?\b|\b(?:oee|performance)\s+(?:by|per|for\s+each)\s+"
                 r"parts?\b|\bper[\s-]*part\s+oee\b"),
    ("operatorwise", r"\boperator[\s-]*wise(?:\s+(?:oee|performance))?\b|\b(?:oee|performance)\s+(?:by|per|for\s+"
                     r"each)\s+operators?\b"),
    ("workorder", r"\bwork[\s-]*orders?(?:[\s-]*wise)?(?:\s+(?:production|output|progress|summary|count|details?))?\b|"
                  r"\b(?:production|output)\s+(?:by|per)\s+work[\s-]*orders?\b"),
    ("orderprogress", r"\bproduction\s+orders?(?:\s+progress)?\b|\border\s+progress\b"),
    ("statushistory", r"\b(?:status|state)\s+(?:history|breakdown|timeline)\b|\b(?:history|timeline)\s+of\s+"
                      r"(?:the\s+)?(?:status|states)\b|\btime\s+in\s+each\s+state\b"),
    ("coverage", r"\bdata\s+coverage\b|\bcoverage\b|\bdata\s+availability\b"),
    ("downtime", r"\bdown[\s-]*times?\b|\bstoppages?\b|\bidle\s+(?:time|hours?|minutes?)\b|\bdowntime\s+reasons?\b"),
    ("setup", r"\bset[\s-]*ups?(?:[\s-]*times?)?\b|\bchange[\s-]*overs?\b"),
    ("rejection", r"\breject\w*\b|\bscrap\w*\b"),
    ("alarm", r"\balarm[\s-]*history\b|\balarm[\s-]*(?:count|analytics|analysis|codes?|summary)\b|\balarms\b|"
              r"\bnotifications?\b|(?<!\bin\s)\balarm\b"),
    ("status", r"\b(?:current\s+)?(?:status|state)\b|\bin\s+alarm\b|\b(?:running|working|idle|offline|stopped|"
               r"producing)\b"),
    ("oee", r"\boee\b|\boverall\s+equipment\s+effectiveness\b|\bavailability\b|\bperformance\b|\bquality\b"),
    ("production", r"\bproduction(?:\s+(?:summary|count|report|details?))?\b|\boutput\b|\bproduced\b|"
                   r"\bparts?\s+(?:made|produced|count)\b|\bpart\s+count\b"),
)
_CAPABILITY_RE = tuple((key, re.compile(rx, re.I)) for key, rx in CAPABILITIES)
# the measures the existing measure list (llm/multi_measure.py) answers as one combined answer
LISTED_MEASURES = {"oee": "oee", "production": "production", "downtime": "downtime", "rejection": "rejection",
                   "setup": "setup", "alarm": "alarms"}


def capabilities_in(text: str) -> List[str]:
    """Every analysis the text asks for, in the order written (["production", "setup"])."""
    text = text or ""
    found = []
    for key, rx in _CAPABILITY_RE:
        for m in rx.finditer(text):
            found.append((m.start(), key))
        text = rx.sub(lambda m: " " * len(m.group(0)), text)      # masked: never matched again by a wider pattern
    ordered = []
    for _, key in sorted(found):
        if key not in ordered:
            ordered.append(key)
    return ordered


def capability(text: str) -> Optional[str]:
    """The analysis a part asks for ("oee", "partwise", "status", ...; "oee+downtime" for a list), or None."""
    keys = capabilities_in(text)
    return "+".join(keys) if keys else None


_STATE_WORD = re.compile(r"\b(alarms?|offline|idle|stopped|running|working|producing)\b", re.I)
_PERIOD = re.compile(r"\b(yesterday|today|last|previous|past|week|month|year|from|between|since|shift)\b|\b\d{1,2}[-/.]\d{1,2}\b|\b\d{4}\b", re.I)


def states_only(question: str) -> bool:
    """True when every part of the question only names machine states ("Which machines are in alarm and idle",
    "running and offline machines"): one current-status question filtered by those states, never split into a
    status part and a downtime part. A period or a measure in any part keeps the normal split."""
    pieces = [p.strip(" ?.!") for p in _SPLIT.split(question or "")[0::2] if p and p.strip() and not _FILLER.match(p)]
    if len(pieces) < 2 or _PERIOD.search(question or ""):
        return False
    from llm.conversation_context import _families
    # pieces naming only machines ("Which of HMC-2 and VC-9 ...") are fine; at least two must name a state
    return (not any(_families(_STATE_WORD.sub(" ", p)) for p in pieces)
            and sum(1 for p in pieces if _STATE_WORD.search(p)) >= 2)


_WEAK_TERM = re.compile(r"availability|performance|quality|output|produced|units?|status|state|running|working|"
                        r"idle|offline|stopped|producing|coverage|notifications?|alarm|in\s+alarm|parts?\s+\w+", re.I)


def capability_spans(text: str) -> List[tuple]:
    """(start, end, analysis) of every analysis named in the text, in order."""
    text = text or ""
    found = []
    for key, rx in _CAPABILITY_RE:
        for m in rx.finditer(text):
            found.append((m.start(), m.end(), key))
        text = rx.sub(lambda m: " " * len(m.group(0)), text)
    return sorted(found)


def joined_analyses(question: str) -> str:
    """Analyses written next to each other with no joining word ("oee downtime of HMC-2", "oee/downtime") read as a
    list: "oee and downtime of HMC-2"."""
    question = question or ""
    spans = capability_spans(question)
    out, last = [], 0
    for (s1, end, key), (start, e2, nxt) in zip(spans, spans[1:]):
        # only clear analysis names: "availability", "performance", "output" or "status" next to another word are
        # ordinary English ("production orders available" is not production orders and OEE)
        if _WEAK_TERM.fullmatch(question[s1:end].strip()) or _WEAK_TERM.fullmatch(question[start:e2].strip()):
            continue
        if key != nxt and re.fullmatch(r"\s*[/+]?\s*", question[end:start]):
            out.append(question[last:end] + " and ")
            last = start
    return "".join(out) + question[last:]


def split_parts(question: str) -> List[str]:
    """The question's parts, each naming its own analysis; a piece naming none (a second machine, the end of a date
    range) stays with the part before it, joined by the words it was split at."""
    tokens = _SPLIT.split(joined_analyses(question))
    pieces, joiners = tokens[0::2], [""] + tokens[1::2]
    parts: List[str] = []
    prefix = ""
    for piece, joiner in zip(pieces, joiners):
        if not piece or not piece.strip() or _FILLER.match(piece):
            continue
        piece = piece.strip(" ?.!")
        if capability(piece):
            parts.append(f"{prefix} {piece}".strip())
            prefix = ""
        elif parts:
            glue = joiner.strip(" ,;.") or "and"
            parts[-1] = f"{parts[-1]} {glue} {piece}"
        else:
            prefix = f"{prefix} {piece}".strip()          # "For HMC-2, OEE ..." - leads into the first part
    if prefix and parts:
        parts[-1] = f"{parts[-1]} {prefix}"
    return parts


class TooManyParts:
    """A question with more parts than are answered at once (MAX_PARTS): said plainly, nothing is dropped."""

    def __init__(self, count: int):
        self.count = count

    def __bool__(self):
        return True


@dataclass
class Part:
    text: str
    capability: str
    machines: List[str] = field(default_factory=list)
    family: Optional[str] = None
    plant: bool = False
    start: Optional[str] = None
    end: Optional[str] = None
    borrowed: List[str] = field(default_factory=list)

    def question(self, name_of: Callable[[str], str]) -> str:
        """The part as a question of its own, with what it borrowed from the other parts written in; words that
        only link it to another part ("for the same", "compare it with", "its") are left out."""
        text = linked_text(self.text, comparing_machines=len(self.machines) > 1 and "machine" not in self.borrowed)
        if "machine" in self.borrowed and self.machines:
            text += " for " + " and ".join(name_of(m) for m in self.machines)
        if "period" in self.borrowed and self.start:
            text += f" on {self.start}" if self.start == self.end else f" from {self.start} to {self.end}"
        return text


def plan(question: str, *, mentions: Callable[[str], List[str]], dates: Callable[[str], dict],
         family_of: Callable[[str], Optional[str]], plant_scope: Callable[[str], bool],
         force: bool = False) -> Optional[List[Part]]:
    """The parts to answer separately, or None when the question is a single part, or a list of measures for one
    shared scope that the measure list (llm/multi_measure.py) answers in full. ``force``: split even then (the
    router found several analyses in a question no deterministic path took)."""
    texts = split_parts(question)
    if len(texts) < 2 or states_only(question):
        return None
    if len(texts) > MAX_PARTS:
        return TooManyParts(len(texts))
    # the measure list reads the question as written: a list without joining words ("oee downtime") is not one
    # it can read, so those parts are answered one by one
    parts = []
    for text in texts:
        found = dates(text) or {}
        parts.append(Part(text=text, capability=capability(text), machines=list(mentions(text)),
                          family=family_of(text), plant=plant_scope(text) or bool(_SCOPE_FREE.search(text)),
                          start=found.get("start_date"), end=found.get("end_date") or found.get("start_date")))
    # "which machine has the highest downtime and oee": a bare measure right after a ranking is ranked the same way
    # (never "OEE of" a machine borrowed from another part)
    for prev, part in zip(parts, parts[1:]):
        rank = _RANK_PREFIX.match(prev.text)
        if not (rank and prev.plant and not (part.machines or part.family) and part.capability != "status"):
            continue
        if not _RANK_WORD.search(part.text):
            part.text = f"{rank.group(1)} {linked_text(part.text)}"
            part.plant = True
        elif _RANK_START.match(part.text) and _LEAD_IN.match(prev.text):
            # "among them which machines had highest oee and lowest downtime": the second part keeps the shared
            # lead-in ("among them which machines had lowest downtime"), never a bare "lowest downtime"
            part.text = f"{_LEAD_IN.match(prev.text).group(1)} {linked_text(part.text)}"
            part.plant = True
    # what a part leaves out it takes from the nearest part that names it - a period written once at the end
    # ("... of vc19 yesterday") applies to the parts before it. Current status takes no period: without one it is
    # the status right now.
    for i, part in enumerate(parts):
        order = sorted((j for j in range(len(parts)) if j != i), key=lambda j: (abs(j - i), -j))
        if not (part.machines or part.family or part.plant):          # plant / ranking parts never borrow one
            donor = next((parts[j] for j in order if parts[j].machines), None)
            if donor:
                part.machines = list(donor.machines)
                part.borrowed.append("machine")
        if not part.start and part.capability != "status":
            donor = next((parts[j] for j in order if parts[j].start), None)
            if donor:
                part.start, part.end = donor.start, donor.end
                part.borrowed.append("period")
    # "OEE and current status of HMC-2 yesterday": the period written at the end belongs to the other parts - the
    # current status is right now, so its part lends the period and drops it
    for part in parts:
        if part.capability == "status" and part.start and _CURRENT.search(part.text):
            part.text = re.sub(r"\s+", " ", _PERIOD_WORDS.sub(" ", part.text)).strip()
            part.start = part.end = None
    # the same analysis for the same scope asked twice ("availability and performance of HMC-2") is one part
    unique, seen = [], set()
    for part in parts:
        key = (part.capability, tuple(part.machines), part.family, part.plant, part.start, part.end)
        if key not in seen:
            seen.add(key)
            unique.append(part)
    parts = unique
    if len(parts) < 2:
        return None
    scopes = {(tuple(p.machines), p.family, p.plant, p.start, p.end) for p in parts}
    if not force and len(scopes) == 1 and _measure_list_covers(question, parts):
        return None                  # one shared machine and period, every part a listed measure: one combined answer
    return parts


def _measure_list_covers(question: str, parts: List[Part]) -> bool:
    """True when the measure list (llm/multi_measure.py) reads every part of the question - otherwise it would
    answer only some of them, so the parts are answered one by one instead."""
    from llm import multi_measure
    keys = [k for p in parts for k in (p.capability or "").split("+")]
    if not keys or any(k not in LISTED_MEASURES for k in keys):
        return False
    listed = multi_measure.shift_measures(question) or multi_measure.measures_named(question)
    return set(listed) == {LISTED_MEASURES[k] for k in keys}


_RANK_WORD = re.compile(r"\b(?:top|bottom|highest|lowest|best|worst|most|least|maximum|minimum|rank\w*)\b", re.I)
_RANK_PREFIX = re.compile(r"^(.*?\b(?:top\s+\d+\s+machines?\s+(?:by|for|with)|(?:the\s+)?(?:highest|lowest|best|"
                          r"worst|most|least|maximum|minimum)))\s+\w", re.I)
_RANK_WORDS = r"(?:highest|lowest|best|worst|most|least|maximum|minimum|top|bottom)"
_RANK_START = re.compile(r"^\s*(?:the\s+)?" + _RANK_WORDS + r"\b", re.I)
_LEAD_IN = re.compile(r"^(.*?\S)\s+(?:the\s+)?" + _RANK_WORDS + r"\b", re.I)
_CURRENT = re.compile(r"\b(?:current(?:ly)?|now|live)\b", re.I)
_PERIOD_WORDS = re.compile(
    r"\b(?:for\s+|of\s+|on\s+|in\s+)?(?:the\s+)?(?:yesterday|today|(?:last|this|previous|past)\s+(?:\d+\s+)?"
    r"(?:days?|weeks?|months?|years?|shifts?)|\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})\b", re.I)


# a part about the whole plant or a ranking of machines never takes a machine from another part
_SCOPE_FREE = re.compile(r"\b(?:top|bottom|highest|lowest|best|worst|rank\w*|most|least|all\s+(?:the\s+)?machines|"
                         r"every\s+machine|each\s+machine|which\s+machines?|plant|factory|shop\s*floor)\b", re.I)
_LINK_WORDS = (
    re.compile(r"\b(?:for|of|on)\s+the\s+same(?:\s+(?:machine|one|day|date|period|time|range))?\b", re.I),
    re.compile(r"\b(?:and\s+)?compare\s+(?:it|this|that|them|those|these|the\s+same)\s+(?:with|to|against)\b", re.I),
    re.compile(r"\b(?:its|their|it'?s)\b", re.I),
    re.compile(r"^\s*(?:also|then|and)\b", re.I),
)
_COMPARE_WORD = re.compile(r"\b(?:in\s+)?(?:comparison|compare(?:d)?)\b(?:\s+(?:with|to|of))?", re.I)


def linked_text(text: str, comparing_machines: bool = False) -> str:
    """A part's own wording without the words that only tie it to another part. "comparison" is kept when the part
    itself compares several machines ("comparison of HMC-2 and VC-9")."""
    for rx in _LINK_WORDS:
        text = rx.sub(" ", text)
    if not comparing_machines:
        text = _COMPARE_WORD.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" ,.?!")
    return re.sub(r"^(?:of|for|with|to)\s+", "", text, flags=re.I)
