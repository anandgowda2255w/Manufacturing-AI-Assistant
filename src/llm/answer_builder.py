"""Question-aware, deterministic answers built from validated backend results.

Every figure comes from the backend result; nothing is recalculated except deterministic comparisons of returned
values (which value is lowest/highest). The structure adapts to the question:

    direct answer  ->  short explanation  ->  supporting values  ->  limitations (once)

Rules
-----
* Answer the exact question first (e.g. "Performance is the lowest OEE component"), then support it.
* Machines are shown by their configured FactoryDB name; internal machine IDs are not shown in prose.
* A missing value is "not recorded"/"unavailable" - never zero; partial coverage is stated once, in one place.
* No causes, recommendations or operational conclusions are added that the data does not establish
  (e.g. an idle machine is not described as "ready to resume").
* Technical source notes (inline daily-view evaluation, midnight-boundary sampling, 15-minute buckets) stay in the
  result data; they are not repeated in the chat answer.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

# Technical notes that describe HOW FactoryDB data was read, not a limitation the user must act on.
_TECHNICAL_NOTE = re.compile(
    r"(materiali[sz]ed views were unavailable|CreateMachineView|crosses midnight|15-minute|daily views were absent|"
    r"U-0\d|FactoryDB rule\)|inclusive at both ends|both boundary timestamps|search_path|read-only against|"
    r"both adjacent shifts|counted in both days)", re.I)

# Notes that only record WHICH source route produced the (identical) figures - FactoryDB's daily materialized views
# are absent, so their own CreateMachineView SELECT ran directly on machinerealtimehistory. Logged, never shown.
_LOG_ONLY_NOTE = re.compile(r"(materiali[sz]ed views were unavailable|CreateMachineView SELECT)", re.I)
_log = logging.getLogger(__name__)

# Internal reference codes from the FactoryDB parity notes ("(U-02)", "(UNRESOLVED U-03)", ", U-03") mean nothing to a
# user; they are kept in the code and docs only.
_INTERNAL_CODE = re.compile(r"\s*\((?:UNRESOLVED\s+)?U-\d{2}\)|,\s*(?:UNRESOLVED\s+)?U-\d{2}(?=\))")


def strip_internal_codes(text: str) -> str:
    return _INTERNAL_CODE.sub("", text or "")

# Why answers about the same machine and period can show slightly different part counts, in plain words (no method
# or screen names). Checked on HMC-2, July 2026: the day-based total is exactly one part per day higher.
def _days_between(start, end) -> int:
    from datetime import date
    try:
        return (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days + 1
    except (TypeError, ValueError):
        return 0


# Sentences that must reach the user exactly as written (they explain why two answers show different numbers): the
# conversational rewording (llm/humanize.py) leaves everything after this marker untouched, and the marker itself is
# removed before display (split_details) and in exports.
KEEP = "<!--keep-->"


def kept(text: str) -> str:
    return KEEP + text if text else ""


def part_count_note(start, end, total_kind: str) -> str:
    """total_kind "shift": the production answer (counted shift by shift); "daily": OEE / rejection answers."""
    n = _days_between(start, end)
    span = f"these {n} days" if n > 1 else "this day"
    more = f"up to {n} parts" if n > 1 else "1 part"
    if total_kind == "shift":
        return (f"This counts each shift once. OEE and rejection-rate totals also include the reading taken exactly "
                f"at midnight at the end of each day, so for {span} they can show {more} more.")
    return (f"This total includes the reading taken exactly at midnight at the end of each day, so for {span} it can "
            f"be {more} higher than the production count, which counts each shift once.")



COMPONENTS = (("availability", "Availability"), ("performance", "Performance"), ("quality", "Quality"))
METRIC_LABEL = {"oee": "OEE", "availability": "availability", "performance": "performance", "quality": "quality",
                "downtime": "downtime", "production": "production", "rejection": "rejected quantity",
                "rejection_rate": "rejection rate",
                "alarms": "alarm count", "setup": "setup time", "utilization": "utilization",
                "effective_utilization": "effective utilization", "capacity_utilization": "capacity utilization"}
_UTILIZATION = ("utilization", "effective_utilization", "capacity_utilization")
_HIGHER_IS_BETTER = {"oee", "availability", "performance", "quality", "production", *_UTILIZATION}
_SHIFT_OEE_FAMILY = ("oee", "availability", "performance", "quality", "utilization")

_LOW_WORDS = re.compile(r"\b(lowest|weakest|worst|least|poorest|minimum|min|bottleneck|limiting|limit(?:ed|s)?|"
                        r"held\s+back|holds?\s+back|constrain\w*|holding\s+back|"
                        r"drag\w*|biggest\s+loss|main\s+loss)\b", re.I)
_HIGH_WORDS = re.compile(r"\b(highest|strongest|best|most|maximum|max|top)\b", re.I)
_COMPONENT_WORDS = re.compile(r"\b(components?|factors?|element|which\s+of\s+(?:availability|performance|quality))\b",
                              re.I)


def _fmt_pct(v) -> str:
    return "not available" if v is None else f"{float(v):.2f}%"


def _fmt_date(iso) -> str:
    """'2026-06-22' -> '22 Jun 2026' (falls back to the input)."""
    try:
        from datetime import date as _d
        return _d.fromisoformat(str(iso)[:10]).strftime("%d %b %Y").lstrip("0")
    except (TypeError, ValueError):
        return str(iso)


def _fmt_num(v, unit: str = "") -> str:
    if v is None:
        return "not recorded"
    v = float(v)
    text = f"{v:,.0f}" if v.is_integer() else f"{v:,.2f}"
    return f"{text} {unit}".strip()


def fmt_hms(minutes) -> str:
    """A duration as FactoryDB shows it: hh:mm:ss, hours counted on past 24 (2 days 3 h -> "51:00:00")."""
    seconds = int(round(float(minutes) * 60))
    hours, rest = divmod(abs(seconds), 3600)
    return f"{'-' if seconds < 0 else ''}{hours:02d}:{rest // 60:02d}:{rest % 60:02d}"


def fmt_minutes(minutes) -> str:
    """Downtime, setup, offline and alarm durations in answers: hh:mm:ss like FactoryDB's reports (03:00:05), not a
    rounded "3.0 hours" that can hide up to 3 minutes (24 Nov 2026). A question asking for minutes or hours gets
    that unit (duration_formatter)."""
    if minutes is None:
        return "not recorded"
    return fmt_hms(minutes)


_ASKED_MINUTES = re.compile(r"\bmin(?:ute)?s?\b", re.I)
_ASKED_HOURS = re.compile(r"\b(?:hours?|hrs?)\b", re.I)


def _fmt_in_minutes(minutes) -> str:
    if minutes is None:
        return "not recorded"
    minutes = float(minutes)
    return f"{minutes:,.0f} minutes" if minutes >= 1 else fmt_minutes(minutes)


def _fmt_in_hours(minutes) -> str:
    if minutes is None:
        return "not recorded"
    minutes = float(minutes)
    return f"{minutes / 60:,.1f} hours" if minutes >= 6 else fmt_minutes(minutes)


def duration_formatter(query: str):
    """Duration formatter that follows the unit the question asks for ("downtime minutes" -> minutes);
    with no unit (or both) asked, fmt_minutes picks one per value as before."""
    q = query or ""
    wants_min, wants_hr = bool(_ASKED_MINUTES.search(q)), bool(_ASKED_HOURS.search(q))
    if wants_min and not wants_hr:
        return _fmt_in_minutes
    if wants_hr and not wants_min:
        return _fmt_in_hours
    return fmt_minutes


def fmt_value(metric: str, v) -> str:
    if metric in ("oee", "availability", "performance", "quality", "rejection_rate", *_UTILIZATION):
        return _fmt_pct(v)
    if metric in ("downtime", "setup"):
        return fmt_minutes(v)
    if metric == "production":
        return _fmt_num(v, "parts")
    if metric == "rejection":
        return _fmt_num(v, "rejected")
    return _fmt_num(v)


def period_text(start, end) -> str:
    if not start and not end:
        return ""
    s, e = str(start or "")[:10], str(end or "")[:10]
    return f"on {s}" if s == e else f"from {s} to {e}"


#: Separates the main answer from its supporting evidence. The Streamlit chat renders everything after it inside a
#: collapsed "Details and data coverage" expander; nothing is dropped.
DETAILS = "<!--details-->"
# Long per-date listings from the source layer: replaced in the main answer by a counted sentence, kept in details.
_LISTING_NOTE = re.compile(r"^(No historical source rows were present on|No machinerealtimehistory records were found)",
                           re.I)
MAIN_LIMIT_ITEMS = 2
MAIN_LIMIT_CHARS = 240


def limitations_block(items: Iterable[str], details: Optional[Iterable[str]] = None) -> str:
    """The answer's limitations: at most two short, material notes in the main text ("Data coverage"); the rest
    (technical source notes, per-date listings, long evidence and ``details``) goes into the details section."""
    seen, main, more = set(), [], []
    details = [strip_internal_codes(str(d)) for d in (details or []) if d]
    for item in items:
        text = strip_internal_codes(" ".join(str(item or "").split()))
        if not text:
            continue
        if _LOG_ONLY_NOTE.search(text):
            _log.info("source note (not shown to the user): %s", text)
            continue
        key = re.sub(r"[^a-z]", "", text.lower())[:120]
        if key in seen:
            continue
        seen.add(key)
        technical = bool(_TECHNICAL_NOTE.search(text) or _LISTING_NOTE.search(text))
        if technical or len(main) >= MAIN_LIMIT_ITEMS or len(text) > MAIN_LIMIT_CHARS:
            more.append(text if len(text) <= 600 else text[:600].rsplit(" ", 1)[0] + " …")
        else:
            main.append(text)
    out = ""
    if main:
        # written as part of the answer (plain sentences), not as a labelled block
        out = " ".join(t if t.endswith(".") else t + "." for t in main)
    extra = [d for d in (details or []) if d and str(d).strip()]
    if more:
        extra.append("**Source and coverage notes**\n" + "\n".join(f"- {t}" for t in more))
    if extra:
        out = (out + "\n\n" if out else "") + DETAILS + "\n\n" + "\n\n".join(extra)
    return out


def split_details(text: str):
    """(main answer, details or '') - used by the UI and exports."""
    text = (text or "").replace(KEEP, "")
    if not text or DETAILS not in text:
        return text or "", ""
    main, details = text.split(DETAILS, 1)
    return main.strip(), details.strip()


def join(*parts: Optional[str]) -> str:
    return "\n\n".join(p.strip() for p in parts if p and str(p).strip())


def and_list(items: Sequence[str]) -> str:
    """'a', 'a and b', 'a, b and c' - for writing values into a sentence instead of a bullet list."""
    items = [str(i) for i in items if i]
    if len(items) <= 1:
        return items[0] if items else ""
    return ", ".join(items[:-1]) + " and " + items[-1]


def _wants_low(query: str) -> bool:
    return bool(_LOW_WORDS.search(query or ""))


def _wants_high(query: str) -> bool:
    return bool(_HIGH_WORDS.search(query or "")) and not _wants_low(query)


# OEE
# Why OEE has no value, in plain words (reason codes of factory_data/oee.py)
_NO_VALUE_REASONS = {
    "TIME_OR_COUNTER_READINGS_MISSING": (
        "{name} has records for this period, but none of them carry power-on time or part-counter readings: they are "
        "marked 'B' (no signal - the machine was switched off or not sending data). Without power-on time and parts "
        "there is nothing to calculate OEE from. FactoryDB's OEE report lists such a period as 0%."),
}


def _no_value_answer(data, raw, name, when, requested_metric) -> str:
    """OEE (or the asked utilization / component) has no value: say so and why, never just 'not available'."""
    label = METRIC_LABEL.get(requested_metric or "oee", "OEE")
    head = f"**{label[:1].upper() + label[1:]} of {name}** {when} **cannot be calculated**."
    code = str((raw or {}).get("reason_code") or "")
    reason = _NO_VALUE_REASONS.get(code, "").format(name=name)
    if not reason:
        message = str((raw or {}).get("message") or "").strip()
        reason = message or "No OEE inputs were returned for this machine and period."
    return join(head, reason)


def oee_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name: str,
               requested_metric: Optional[str] = None) -> str:
    start, end = data.get("start_date"), data.get("end_date")
    when = period_text(start, end)
    comps = [(key, label, data.get(key)) for key, label in COMPONENTS]
    known = [(k, l, v) for k, l, v in comps if v is not None]
    q = query or ""
    if data.get("oee") is None and not known and data.get(requested_metric or "oee") is None:
        return _no_value_answer(data, raw, name, when, requested_metric)
    asks_component = bool(_COMPONENT_WORDS.search(q)) or (
        sum(bool(re.search(r"\b" + k + r"\b", q, re.I)) for k, _ in COMPONENTS) >= 2)
    headline: str
    if asks_component and known and (_wants_low(q) or _wants_high(q)):
        low = _wants_low(q) or not _wants_high(q)
        target = min(v for _, _, v in known) if low else max(v for _, _, v in known)
        winners = [l for _, l, v in known if v == target]
        word = "lowest" if low else "highest"
        if len(winners) == 1:
            headline = f"**{winners[0]} is the {word} OEE component for {name}** {when}, at **{_fmt_pct(target)}**."
        else:
            headline = (f"**{' and '.join(winners)} are tied as the {word} OEE components for {name}** {when}, "
                        f"at **{_fmt_pct(target)}**.")
        others = [f"{l.lower()} is {_fmt_pct(v)}" for _, l, v in known if l not in winners]
        explanation = (f"By comparison, {and_list(others)}, which gives an overall OEE of "
                       f"{_fmt_pct(data.get('oee'))}." if others else "")
        if low and len(known) == 3 and len(winners) == 1:
            explanation += f" {winners[0]} is therefore what limits OEE the most in this period."
    elif requested_metric in _UTILIZATION:
        label = METRIC_LABEL[requested_metric]
        headline = f"**{label.capitalize()} of {name}** {when} was **{_fmt_pct(data.get(requested_metric))}**."
        others = [f"{METRIC_LABEL[k]} {_fmt_pct(data.get(k))}" for k in _UTILIZATION
                  if k != requested_metric and data.get(k) is not None]
        explanation = ("FactoryDB also reports " + and_list(others) + " for the same period." if others else "")
        basis = data.get("utilization_basis") or {}
        if basis.get("kind") == "factory_data_monthly":
            explanation = (explanation + " " if explanation else "") + (
                f"As in FactoryDB's Monthly Utilization report, the month includes the first production day of the next "
                f"month ({_fmt_date(basis['extra_day'])}), so utilization covers {basis['window_start'][:16]} to "
                f"{basis['window_end'][:16]}.")
    elif requested_metric in ("availability", "performance", "quality"):
        headline = (f"**{requested_metric.capitalize()} for {name}** {when} is "
                    f"**{_fmt_pct(data.get(requested_metric))}**.")
        explanation = ""
    elif data.get("oee_basis") == "daily_average" and data.get("daily"):
        daily = data["daily"]
        headline = (f"**OEE for {name}** {when} is **{_fmt_pct(data.get('oee'))}**, the plain average of "
                    f"{len(daily)} daily OEE values (FactoryDB's 'Average OEE').")
        explanation = "Daily OEE: " + and_list([f"{_fmt_date(x['date'])} {_fmt_pct(x['oee'])}" for x in daily]) + "."
        if len(known) == 3:
            explanation += (f" Averaged the same way, availability is {_fmt_pct(data.get('availability'))}, "
                            f"performance {_fmt_pct(data.get('performance'))} and quality "
                            f"{_fmt_pct(data.get('quality'))}.")
    else:
        headline = f"**OEE for {name}** {when} is **{_fmt_pct(data.get('oee'))}**."
        explanation = ""
        if len(known) == 3:
            lowest = min(known, key=lambda c: c[2])
            explanation = (f"That comes from availability of {_fmt_pct(data.get('availability'))}, performance of "
                           f"{_fmt_pct(data.get('performance'))} and quality of {_fmt_pct(data.get('quality'))}, so "
                           f"{lowest[1].lower()} is the component holding OEE back the most.")
    details = []
    if data.get("oee_basis") == "daily_average" and data.get("pooled"):
        p = data["pooled"]
        details.append(f"**Pooled over the whole period** (all days' times and parts combined, then one OEE): OEE "
                       f"{_fmt_pct(p.get('oee'))}, availability {_fmt_pct(p.get('availability'))}, performance "
                       f"{_fmt_pct(p.get('performance'))}, quality {_fmt_pct(p.get('quality'))}. It differs from the "
                       "daily average because days with more operating time and parts weigh more.")
        if data.get("days_without_value"):
            details.append(f"{data['days_without_value']} day(s) in the period have no daily OEE (no machine "
                           "records) and are left out of the average, not counted as 0.")
    elif str(start or "")[:10] != str(end or "")[:10]:
        explanation = (explanation + " " if explanation else "") + (
            "These figures cover the whole period as one aggregate, not separate daily values.")
    if data.get("no_signal"):
        # every reading was 'B' / 'NA': FactoryDB's report shows 0 % OEE for such a period - say why
        explanation = (f"{name} sent no signal {when}: every record is marked 'B' (switched off or not sending "
                       "data), so there is no power-on time and no part count. As in FactoryDB's OEE report, that "
                       "gives availability 0%, performance 0%, quality 100% and OEE 0%.")
    table = ""
    support = []
    monthly = data.get("utilization_basis") or {}
    if requested_metric in _UTILIZATION and monthly.get("kind") == "factory_data_monthly" and monthly.get("output") is not None:
        # a whole-month utilization question follows FactoryDB's Monthly Utilization report, Total Output included
        support.append(f"FactoryDB's Monthly Utilization report counts {_fmt_num(monthly['output'])} parts (Total "
                       f"Output, including {_fmt_date(monthly['extra_day'])}); the calendar month alone has "
                       f"{_fmt_num(data.get('production_count'))}.")
    elif data.get("production_count") is not None:
        rej = data.get("rejection_count")
        support.append(f"FactoryDB counted {_fmt_num(data['production_count'])} parts in this period"
                       + (f", of which {_fmt_num(rej)} were rejected." if rej else "."))
    limits = []
    warnings = list(raw.get("warnings") or [])
    no_basis_days = [x["date"] for x in (data.get("daily") or []) if x.get("performance_basis_missing")]
    if data.get("oee_basis") == "daily_average" and data.get("daily"):
        if no_basis_days:
            limits.append("Performance is 0% on " + and_list([_fmt_date(d) for d in no_basis_days]) + " because "
                          "FactoryDB has no usable standard cycle time for the programs run that day (std cycle time "
                          "'NA'); this is a configuration gap, not a measured performance of zero.")
    elif not data.get("performance") and (
            any("standard cycle time" in w for w in warnings) or data.get("performance_basis_missing")
            or (data.get("factory") or {}).get("performance_basis_missing")):
        # only when performance really is 0: a period where some programs have 'NA' and others a cycle time has a
        # real performance (HMC -2, 12 Nov 2026: 52.24%)
        limits.append("Performance is 0% because FactoryDB has no usable standard cycle time for the programs run "
                      "(std cycle time 'NA'); this is a configuration gap, not a measured performance of zero.")
    if data.get("daily_average_skipped"):
        limits.append(data["daily_average_skipped"])
    if data.get("production_count") == 0 and data.get("quality") == 100:
        limits.append("Quality shows 100% only because no parts were counted (FactoryDB's zero-production rule); "
                      "this is not evidence of perfect product quality.")
    reason = str(raw.get("reason_code") or "")
    if reason in ("PERIOD_IN_PROGRESS", "DATA_STALE", "FRESHNESS_UNDETERMINED"):
        limits.append("The period is still running, so these are values up to now, not final figures.")
    dig_age = (data.get("factory") or {}).get("newest_record_age_seconds")
    if reason == "DATA_STALE":
        limit_s = (data.get("factory") or {}).get("stale_after_seconds")
        limits.append("The newest machine record was " + (f"{dig_age} s" if dig_age is not None else "older than "
                      "the freshness limit") + " old when calculated" + (f" (freshness limit {limit_s} s)"
                      if limit_s else "") + ", so the most recent seconds may not be included yet.")
    dig = data.get("factory") or {}
    coverage_reason = dig.get("coverage_reason") or data.get("coverage_reason")
    missing_days = dig.get("days_without_records") or data.get("days_without_records")
    total_days = dig.get("requested_days") or data.get("requested_days")
    if missing_days:
        limits.append(f"{missing_days:,}" + (f" of {total_days:,}" if total_days else "") + " days in the period have "
                      "no machine records; the values cover the recorded days only (missing days are not zero).")
    elif coverage_reason == "HISTORICAL_DATES_WITHOUT_RECORDS" or reason == "HISTORICAL_DATES_WITHOUT_RECORDS":
        limits.append("Some days in the period have no machine records; values cover the recorded days only.")
    # the structured sentence above replaces the backend's long per-date list
    limits += [w for w in warnings if "Std cycle time" not in w and "standard cycle time" not in w
               and not w.startswith("No machinerealtimehistory records were found")]
    note = kept(part_count_note(start, end, "daily")) if data.get("production_count") is not None else ""
    return join(headline, explanation, table, " ".join(support), note, limitations_block(limits, details))


# current status
_STATE_TEXT = {"WORKING": "running", "IDLE": "idle (stopped)", "ALARM": "in alarm", "OFFLINE": "offline",
               "UNKNOWN": "in an unknown state"}


def _duration(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    plural = lambda n, w: f"{n} {w}{'s' if n != 1 else ''}"
    if h:
        return plural(h, "hour") + (f" {plural(m, 'minute')}" if m else "")
    return plural(m, "minute") if m else plural(s, "second")


_STOPPED_GROUPS = (("IDLE", "Idle"), ("ALARM", "In alarm"), ("OFFLINE", "Offline"))


_STATE_WORD = {"WORKING": "running", "IDLE": "idle", "ALARM": "in alarm", "OFFLINE": "offline"}
# running machines are named only while the list is short; idle machines are grouped by reason once there are more
# than a few (alarm and offline machines are always named: they need attention)
_NAMED_RUNNING_MAX = 6
_IDLE_BY_REASON_MIN = 3


def status_filter_answer(rows: Sequence[Dict[str, Any]], name_of: Callable[[str], str], mode: str,
                         checked: Optional[int] = None, states: Optional[Sequence[str]] = None) -> str:
    """'Which machines are stopped / running / in alarm or offline right now?' - confirmed machines counted against
    every machine checked, grouped by state; machines without a confirmed current state listed apart, never counted."""
    def label(row):
        return row.get("machine_name") or name_of(row.get("machine_id"))

    if mode == "states" and states:
        wanted = tuple(states)
        word = " or ".join(_STATE_WORD.get(s, s.lower()) for s in wanted)
    else:
        wanted = ("WORKING",) if mode == "running" else tuple(s for s, _ in _STOPPED_GROUPS)
        word = "running" if mode == "running" else "stopped"
    confirmed = [r for r in rows if str(r.get("status") or "").upper() == "SUCCESS" and r.get("state") in wanted]
    unconfirmed = [r for r in rows if r not in confirmed]
    n = len(confirmed)
    verb = "is" if n == 1 else "are"
    if not confirmed:
        head = (f"**None of the {checked} machines is confirmed {word} right now.**" if checked
                else f"**No machine is confirmed {word} right now.**")
    elif checked:
        head = f"**{n} of {checked} machines {verb} {word} right now.**"
    else:
        head = f"**{n} machine{'' if n == 1 else 's'} {verb} {word} right now.**"
    blocks, bullets = [head], []
    if confirmed and mode == "running":
        blocks.append(and_list([label(r) for r in confirmed]) + "." if n <= _NAMED_RUNNING_MAX
                      else "Every machine is listed in the table below.")
    elif confirmed:
        titles = dict(_STOPPED_GROUPS + (("WORKING", "Running"),))
        for state in wanted:                       # in the order the question named them
            title = titles.get(state, state.title())
            group = [r for r in confirmed if r.get("state") == state]
            if not group:
                continue
            if state == "WORKING" and len(group) > _NAMED_RUNNING_MAX:
                # a long list of running machines needs no action: the count, the names are in the table
                bullets.append(f"- {title} ({len(group)}): listed in the table below")
                continue
            if state == "IDLE" and len(group) > _IDLE_BY_REASON_MIN:
                # what a supervisor acts on is why machines stand still: idle machines grouped by downtime reason
                by_reason: Dict[str, List[str]] = {}
                for r in group:
                    by_reason.setdefault(r.get("downtime_name") or "No reason entered", []).append(label(r))
                ranked = sorted(by_reason.items(), key=lambda kv: (-len(kv[1]), kv[0] == "No reason entered", kv[0]))
                bullets.append(f"- {title} ({len(group)}), by reason:\n" + "\n".join(
                    f"  - {reason} ({len(names)}): {', '.join(names)}" for reason, names in ranked))
                continue
            items = []
            for r in group:
                why = None
                if state == "IDLE" and r.get("downtime_name"):
                    why = r["downtime_name"]
                elif state == "ALARM" and r.get("alarm_code") not in (None, "", "-1", "NA"):
                    why = f"alarm {r['alarm_code']}"
                items.append(f"{label(r)} ({why})" if why else label(r))
            bullets.append(f"- {title} ({len(group)}): " + ", ".join(items))
        blocks.append("\n".join(bullets))
    if unconfirmed:
        blocks.append(f"{len(unconfirmed)} more could not be confirmed (no current data): "
                      + and_list([label(r) for r in unconfirmed]) + ".")
    return "\n\n".join(blocks)


def status_answer(rows: Sequence[Dict[str, Any]], name_of: Callable[[str], str]) -> str:
    """Current state from the live provider only. No conclusions beyond the recorded state."""
    blocks = []
    single = len(rows) == 1
    for row in rows:
        name = row.get("machine_name") or name_of(row.get("machine_id"))
        status = str(row.get("status") or "").upper()
        state = row.get("state")
        if status == "SUCCESS" and state:
            since = _duration(row.get("status_duration_seconds"))
            line = (f"**{name} is {_STATE_TEXT.get(state, state.lower())}**"
                    + (f" and has been for {since}" if since else "") + ".")
            facts = []
            if state == "IDLE" and row.get("downtime_name"):
                facts.append(f"the recorded downtime reason is {row['downtime_name']}")
            if state == "ALARM" and row.get("alarm_code") not in (None, "", "-1"):
                facts.append(f"the active alarm code is {row['alarm_code']}")
            if row.get("program"):
                facts.append(f"it is on program {row['program']}")
            if row.get("current_part_count") not in (None, ""):
                facts.append(f"its part counter shows {row['current_part_count']}"
                             + (f" against a FactoryDB target of {row['target_part_count']}"
                                if row.get("target_part_count") not in (None, "") else ""))
            joined = and_list(facts)
            sentence = (joined[0].upper() + joined[1:] + ".") if joined else ""
            age = (f" This was last updated {row['age_seconds']} seconds ago."
                   if row.get("age_seconds") is not None else "")
            if single:
                blocks.append(line + (" " + sentence if sentence else "") + age)
            else:
                blocks.append(f"{name} is {_STATE_TEXT.get(state, state.lower())}"
                              + (f" ({facts[0]})" if facts else "") + ".")
        elif status == "STALE":
            last = row.get("last_recorded_state")
            age, limit = row.get("age_seconds"), row.get("stale_after_seconds")
            interval = row.get("sample_interval_seconds")
            text = (f"**{name}'s current state cannot be confirmed** — its newest record is {age} s old "
                    f"(data older than {limit} s is treated as not current"
                    + (f"; FactoryDB expects a sample every {interval} s" if interval else "") + ").")
            if last:
                text += f" The last recorded state was {_STATE_TEXT.get(last, str(last).lower())}."
            blocks.append(text if single else text.replace("**", ""))
        else:
            msg = row.get("message") or "the status source did not return a current state"
            text = f"**{name}'s current state is unavailable** — {str(msg).rstrip('.')}."
            blocks.append(text if single else text.replace("**", ""))
    if single:
        return blocks[0] if blocks else "No current status was returned."
    return status_overview(rows, name_of)


def status_reason_answer(rows: Sequence[Dict[str, Any]], name_of: Callable[[str], str]) -> str:
    """'Why are they in alarm / offline / idle?': for each machine, what FactoryDB records about its current state -
    the active alarm code, the downtime reason entered for an idle machine, or the lost signal of an offline one.
    No cause is inferred beyond those records."""
    lines = []
    for r in rows:
        name = r.get("machine_name") or name_of(r.get("machine_id"))
        since = _duration(r.get("status_duration_seconds"))
        for_how_long = f" for {since}" if since else ""
        if str(r.get("status") or "").upper() != "SUCCESS" or not r.get("state"):
            lines.append(f"- **{name}**: its current state cannot be confirmed (no current data), so no reason can "
                         "be given.")
        elif r["state"] == "ALARM":
            code = r.get("alarm_code")
            lines.append(f"- **{name}** has been in alarm{for_how_long}"
                         + (f": FactoryDB shows active alarm **{code}**." if code not in (None, "", "-1", "NA")
                            else "; FactoryDB shows no alarm code for it."))
        elif r["state"] == "OFFLINE":
            lines.append(f"- **{name}** has been offline{for_how_long}: FactoryDB is receiving no power or signal from "
                         "the machine, and it records no further cause for offline time.")
        elif r["state"] == "IDLE":
            reason = r.get("downtime_name")
            lines.append(f"- **{name}** has been idle{for_how_long}"
                         + (f": the downtime reason entered is **{reason}**." if reason
                            else "; no downtime reason has been entered."))
        else:
            lines.append(f"- **{name}** is running{for_how_long}.")
    head = "Here is what FactoryDB records for " + ("this machine:" if len(rows) == 1 else f"these {len(rows)} machines:")
    return join(head, "\n".join(lines),
                "Alarm codes and downtime reasons are what FactoryDB recorded; they do not establish a root cause.")


def status_overview(rows: Sequence[Dict[str, Any]], name_of: Callable[[str], str]) -> str:
    """Several machines: counts by state in one sentence, then only the machines that need attention (alarm,
    offline, not confirmed) by name. The per-machine table is shown with the answer."""
    def label(row):
        return row.get("machine_name") or name_of(row.get("machine_id"))

    confirmed = [r for r in rows if str(r.get("status") or "").upper() == "SUCCESS" and r.get("state")]
    counts = {}
    for r in confirmed:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    order = (("WORKING", "running"), ("IDLE", "idle"), ("ALARM", "in alarm"), ("OFFLINE", "offline"))
    parts = [f"{counts[s]} {w}" for s, w in order if counts.get(s)]
    parts += [f"{n} {s.lower()}" for s, n in counts.items() if s not in dict(order)]
    unconfirmed = [r for r in rows if r not in confirmed]
    head = f"**Current status of {len(rows)} machines: {and_list(parts) or 'none confirmed'}.**"
    lines = [head]
    alarm = [r for r in confirmed if r["state"] == "ALARM"]
    if alarm:
        lines.append("In alarm: " + and_list([
            label(r) + (f" (alarm {r['alarm_code']})" if r.get("alarm_code") not in (None, "", "-1", "NA") else "")
            for r in alarm]) + ".")
    offline = [r for r in confirmed if r["state"] == "OFFLINE"]
    if offline:
        lines.append("Offline: " + and_list([label(r) for r in offline]) + ".")
    if unconfirmed:
        lines.append(f"{len(unconfirmed)} could not be confirmed as current: "
                     + and_list([label(r) for r in unconfirmed]) + ".")
    lines.append("The table below lists every machine.")
    return " ".join(lines)


# coverage wording shared by comparisons and rankings
def _span_lines(machines: Dict[str, Dict[str, Any]], ids: Sequence[str], name_of) -> List[str]:
    out = []
    for mid in ids:
        m = (machines or {}).get(mid) or {}
        name = m.get("machine_name") or name_of(mid)
        if m.get("state") == "COVERED":
            gaps = m.get("gap_days_count") or 0
            out.append(f"{name}: records from {str(m.get('first'))[:16]} to {str(m.get('last'))[:16]}"
                       + (f", with {gaps} day(s) without records" if gaps else ""))
        elif m.get("state") == "NO_RECORDS":
            out.append(f"{name}: no records in this period")
    return out


def coverage_explanation(cov: Dict[str, Any], ids: Sequence[str], name_of, machines=None) -> str:
    scenario = (cov or {}).get("scenario")
    if not cov or scenario == "A" and not cov.get("shared_limitation"):
        return ""
    if scenario == "A":
        first = next((m.get("first") for m in (machines or {}).values() if m and m.get("first")), None)
        return ("All compared machines have records for the same part of the period"
                + (f" (from {str(first)[:16]})" if first else "") + ", so the values are comparable.")
    spans = _span_lines(machines or {}, ids, name_of)
    lead = {"B": "The machines cover the same span, but not every machine has records for every day.",
            "C": "The machines have records for different parts of the requested period.",
            "D": "The machines' recorded periods do not overlap, so they cannot be compared like-for-like."
            }.get(scenario, "")
    return lead + ("\n" + "\n".join(f"- {s}" for s in spans[:8]) if spans else "")


# rankings
def ranking_answer(data: Dict[str, Any], query: str, name_of) -> str:
    metric = data.get("metric") or ""
    label = METRIC_LABEL.get(metric, metric)
    order = data.get("order") or "desc"
    word = "highest" if order == "desc" else "lowest"
    if metric == "downtime":
        word = "most" if order == "desc" else "least"
    rows = data.get("ranking") or []
    when = period_text(data.get("start_date"), data.get("end_date"))
    cov = data.get("coverage") or {}
    common = data.get("common_period") or {}
    top = data.get("top")
    rank_requests = data.get("rank_requests") or []
    if rank_requests and top:
        parts = []
        for req in rank_requests:
            if req.get("error"):
                parts.append(req["error"])
                continue
            pos = req["position"]
            ordinal = {1: "", 2: "second-", 3: "third-"}.get(pos, f"{pos}th-")
            w = "highest" if req["order"] == "desc" else "lowest"
            parts.append(f"**{req.get('machine_name') or name_of(req['machine_id'])}** has the {ordinal}{w} "
                         f"{label} ({fmt_value(metric, req.get('value'))})")
        headline = "; ".join(parts) + f" {when}."
    elif top:
        headline = (f"**{top.get('machine_name') or name_of(top['machine_id'])}** has the {word} {label} {when}: "
                    f"**{fmt_value(metric, top.get('value'))}**.")
    elif common.get("comparable") and common.get("top"):
        t = common["top"]
        headline = (f"Over the period that every machine recorded, **{t.get('machine_name')}** has the {word} "
                    f"{label}: **{fmt_value(metric, t.get('value'))}**.")
    elif rows:
        r = rows[0]
        headline = (f"Among the recorded values, **{r.get('machine_name') or name_of(r['machine_id'])}** shows the "
                    f"{word} {label} {when} ({fmt_value(metric, r.get('value'))}), but this is not a definitive "
                    "ranking because the machines' records do not cover the period equally.")
    else:
        headline = f"No machine has a recorded {label} {when}."
    if cov.get("shared_limitation") and top:
        headline += " All ranked machines have records for the same part of the period."
    def named(r):
        return f"{r.get('machine_name') or name_of(r['machine_id'])} ({fmt_value(metric, r.get('value'))})"

    # The ranking is told in sentences; the complete ordered list is in the chart and the Data Table tab.
    table = ""
    if len(rows) > 1:
        if top and not rank_requests:
            table = f"It is followed by {and_list([named(r) for r in rows[1:4]])}"
        elif not top:
            table = f"On the recorded values alone, the order is {and_list([named(r) for r in rows[:4]])}"
        if table:
            table += (f", out of {len(rows)} ranked machines; the full ranking is in the table below."
                      if len(rows) > 4 else ".")
    common_text = ""
    if common.get("available") and common.get("ranking") and not top:
        basis = ("the shifts in which every machine has records"
                 + (f" ({common.get('shift_count')} shifts)" if common.get("shift_count") else "")
                 if common.get("basis") == "shared_shifts" else
                 f"the period every machine recorded, {str(common.get('start'))[:16]} to {str(common.get('end'))[:16]}")
        ordered = common["ranking"]
        common_text = (f"Comparing like for like over {basis}, the order is "
                       f"{and_list([named(r) for r in ordered[:4]])}"
                       + (f", followed by {len(ordered) - 4} more machines." if len(ordered) > 4 else "."))
        if common.get("not_eligible"):
            common_text += (" " + and_list([name_of(m) for m in common["not_eligible"]]) + " could not be included "
                            "because they have days without records inside that period.")
    elif common and not common.get("available") and common.get("reason") and not top:
        common_text = f"A comparable common-period result is not available: {common['reason']}"
    limits = []
    explanation = coverage_explanation(cov, [r["machine_id"] for r in rows], name_of,
                                       {r["machine_id"]: r.get("coverage") for r in rows})
    if data.get("machines_without_history"):
        n = len(data["machines_without_history"])
        limits.append(f"{n} machine{'s have' if n != 1 else ' has'} no records in this period, so "
                      f"{'they are' if n != 1 else 'it is'} not ranked rather than treated as zero.")
    if data.get("excluded_note"):
        limits.append(data["excluded_note"])
    if data.get("metric_note"):
        limits.append(data["metric_note"])
    shown_exp = explanation if not top or cov.get("scenario") != "A" else ""
    lead, _, spans = shown_exp.partition("\n")
    details = ["**Recorded span of each machine**\n" + spans] if spans.strip() else []
    if table and common.get("comparable") and common_text.startswith("Comparing like for like"):
        # the answer gives the like-for-like figures; each machine's total over its own records (which differs, e.g.
        # 14,276 vs 14,273) is supporting detail, not a second set of figures in the answer
        details.insert(0, "**Totals over each machine's own records**\n"
                       + table.replace("On the recorded values alone, the order is ", "", 1))
        table = ""
    return join(headline, lead, table, common_text, limitations_block(limits, details))


# multi-metric comparison
_COMPARE_METRICS = ("production", "oee", "availability", "performance", "quality", "downtime", "rejection",
                    "utilization")


def compare_metrics(query: str) -> List[str]:
    """The metrics a comparison question asks about (the headline metrics when none is named)."""
    q = query or ""
    asked = [m for m in _COMPARE_METRICS if re.search(r"\b" + m + r"\b", q, re.I)
             or (m == "rejection" and re.search(r"\breject\w*|\bscrap", q, re.I))
             or (m == "utilization" and re.search(r"\butili[sz](?:ation|ed)\b", q, re.I))]
    if re.search(r"\bcomponents?\b", q, re.I):
        asked = ["availability", "performance", "quality"]
    return asked or ["production", "oee", "downtime", "rejection"]


_AVERAGE_WORDS = re.compile(r"\b(?:average|avg|mean)\b", re.I)


def comparison_average_text(rows: List[Dict[str, Any]], metrics: List[str], query: str) -> str:
    """"What was the average OEE of NOVA-02, HMC-2 and VC-9?" (review 24 Nov 2026: each machine's OEE was listed
    but the average asked for was not given). The average of several machines is the plain mean of each machine's
    value - FactoryDB's "Average OEE" banner (97.77, 38.46 and 0 -> 45.41). A machine with no recorded value is left
    out and named; a recorded 0 counts."""
    if not _AVERAGE_WORDS.search(query or ""):
        return ""
    out = []
    for metric in metrics:
        have = [r[metric] for r in rows if r.get(metric) is not None]
        if len(have) < 2:
            continue
        mean = round(sum(float(v) for v in have) / len(have), 2)
        missing = len(rows) - len(have)
        text = (f"The average {METRIC_LABEL[metric]} of the {len(have)} machines is **{fmt_value(metric, mean)}** "
                f"(the plain mean of each machine's {METRIC_LABEL[metric]})")
        if missing:
            text += f"; {missing} machine{'s' if missing != 1 else ''} with no recorded value {'are' if missing != 1 else 'is'} left out"
        out.append(text + ".")
    return " ".join(out)


def comparison_answer(rows: List[Dict[str, Any]], raw: Dict[str, Any], query: str, name_of,
                      arguments: Optional[Dict[str, Any]] = None) -> str:
    raw = dict(raw, arguments=arguments or {})
    q = query or ""
    metrics = compare_metrics(q)
    cov = raw.get("coverage") or {}
    comparable = cov.get("scenario") in (None, "A")
    common = raw.get("common_period") or {}
    names = [r.get("machine_name") or name_of(r["machine_id"]) for r in rows]
    def findings_for(source_rows):
        out = []
        for metric in metrics:
            have = [(r.get(metric), r) for r in source_rows if r.get(metric) is not None]
            if len(have) < 2:
                continue
            best = max(have, key=lambda x: x[0]) if metric in _HIGHER_IS_BETTER else min(have, key=lambda x: x[0])
            hi = max(have, key=lambda x: x[0])
            if all(v == have[0][0] for v, _ in have):
                out.append(f"{METRIC_LABEL[metric].capitalize()} is equal ({fmt_value(metric, hi[0])}).")
                continue
            lo = min(have, key=lambda x: x[0])
            low_word, high_word = ("least", "most") if metric == "downtime" else ("lowest", "highest")
            if _wants_low(q):                   # "which machine has the lowest utilization": lead with the low end
                lead, other, word, other_word = lo, hi, low_word, high_word
            else:
                lead, other, word, other_word = hi, lo, high_word, low_word
            # the other end is named with its own superlative, so a rewording cannot call it "next lowest"
            out.append(f"**{lead[1].get('machine_name') or name_of(lead[1]['machine_id'])}** has the {word} "
                       f"{METRIC_LABEL[metric]} ({fmt_value(metric, lead[0])}); the {other_word} is "
                       f"{other[1].get('machine_name') or name_of(other[1]['machine_id'])} "
                       f"({fmt_value(metric, other[0])})")
        return out

    when = period_text((raw.get("arguments") or {}).get("start_date"), (raw.get("arguments") or {}).get("end_date"))
    # Rows over the common reporting period (scenario B/C): production over the shifts every machine recorded,
    # other metrics over the common recorded window. They carry the fair answer; the requested period stays shown.
    common_rows = []
    if common:
        mt = (common.get("metrics") or {}).get("rows") or []
        by_id = {r["machine_id"]: dict(r) for r in mt}
        prod_vals = (common.get("production") or {}).get("values") or {}
        for mid, v in prod_vals.items():
            by_id.setdefault(mid, {"machine_id": mid, "machine_name": name_of(mid)})["production"] = v
        common_rows = list(by_id.values())
    findings = findings_for(rows) if comparable else []
    common_findings = findings_for(common_rows) if (not comparable and len(common_rows) >= 2) else []
    average = comparison_average_text(rows, metrics, q) if comparable else ""
    if comparable and findings:
        headline = " ".join(f + ("" if f.endswith(".") else ".") for f in findings[:3])
        if average:
            headline = average + " " + headline
    elif common_findings:
        mt = common.get("metrics") or {}
        basis = (f"the period every machine recorded ({str(mt.get('start'))[:16]} to {str(mt.get('end'))[:16]})"
                 if mt.get("start") else "the shifts every machine recorded")
        headline = (f"Over {basis}: " + " ".join(f + ("" if f.endswith(".") else ".") for f in common_findings[:3])
                    + f" Over the full requested period {when}, the machines' records cover different spans, so "
                    "the totals below are recorded values, not a like-for-like comparison.")
    elif rows:
        headline = ("Recorded values " + (when + " " if when else "") + "are shown below, but the machines' records "
                    "cover different parts of the period and no common recorded period exists, so they are not a "
                    "like-for-like comparison.")
    else:
        headline = f"Comparison of {', '.join(names)}" + (f" {when}" if when else "") + "."
    def machine_sentence(r, scope):
        phrases = []
        for m in metrics:
            v = r.get(m)
            if v is None:
                phrases.append(f"no recorded {METRIC_LABEL[m]}")
            elif m == "production":
                phrases.append(f"{fmt_value(m, v)}")
            elif m == "downtime":
                phrases.append(f"{fmt_value(m, v)} of downtime")
            elif m == "rejection":
                phrases.append(f"{_fmt_num(v)} rejected parts")
            else:
                phrases.append(f"{METRIC_LABEL[m]} of {fmt_value(m, v)}")
        return f"{r.get('machine_name') or name_of(r['machine_id'])} recorded {and_list(phrases)}{scope}"

    # Values are told in sentences; the side-by-side table is in the Data Table tab.
    table = [" ".join(machine_sentence(r, "") + "." for r in rows)] if len(rows) <= 4 else [
        f"The values of all {len(rows)} machines are in the table below."]
    common_text = ""
    if common:
        parts = []
        prod = common.get("production")
        if prod and "production" in metrics:
            vals = prod.get("values") or {}
            best = max(vals.items(), key=lambda kv: kv[1]) if vals else None
            parts.append(f"Over the {prod.get('shift_count')} shifts in which every machine has records, "
                         + and_list([f"{name_of(mid)} produced {fmt_value('production', v)}" for mid, v in vals.items()])
                         + (f", so {name_of(best[0])} produced the most." if best else "."))
        mt = common.get("metrics")
        if mt and mt.get("rows"):
            sel = [m for m in metrics if m != "production"]
            if sel:
                saved, metrics_backup = metrics, list(metrics)
                metrics[:] = sel
                parts.append(f"Over the period every machine recorded ({str(mt.get('start'))[:16]} to "
                             f"{str(mt.get('end'))[:16]}), " + "; ".join(machine_sentence(r, "") for r in mt["rows"]) + ".")
                metrics[:] = metrics_backup
        if parts:
            common_text = " ".join(parts)
    explanation = coverage_explanation(cov, [r["machine_id"] for r in rows], name_of,
                                       {r["machine_id"]: r.get("coverage") for r in rows})
    if common_findings:
        # The headline already gives the fair result and says the spans differ: keep only the per-machine spans,
        # and the like-for-like block only when it carries more metrics than the headline names.
        spans = _span_lines({r["machine_id"]: r.get("coverage") for r in rows}, [r["machine_id"] for r in rows],
                            name_of)
        explanation = "**Recorded spans:**\n" + "\n".join(f"- {x}" for x in spans[:8]) if spans else ""
        if len(metrics) <= 3:
            common_text = ""
        if len(rows) <= 4:
            table = ["Over the full requested period the totals are " + and_list(
                [machine_sentence(r, "").split(" recorded ", 1)[1] + " for " + (r.get("machine_name") or
                 name_of(r["machine_id"])) for r in rows]) + ", but those cover different recorded spans."]
    limits = []
    for mid, info in (raw.get("missing_metrics") or {}).items():
        shown = [m for m in info.get("metrics", []) if m in metrics]
        if shown:
            limits.append(f"{name_of(mid)} has no recorded {and_list([METRIC_LABEL[m] for m in shown])}, which is "
                          "missing data rather than zero.")
    for mid, reason in (raw.get("excluded_machines") or {}).items():
        limits.append(f"{name_of(mid)} has no data for this period and is not compared.")
    lead, _, spans = (explanation or "").partition("\n")
    if lead.startswith("**Recorded spans:**"):
        lead = ""
    details = ["**Recorded span of each machine**\n" + spans] if spans.strip() else []
    return join(headline, lead, "\n".join(table), common_text, limitations_block(limits, details))


# production (Production-screen)
def _coverage_sentence(cov: Dict[str, Any]) -> Optional[str]:
    if not cov:
        return None
    parts = []
    if cov.get("gap_shifts"):
        total = cov.get("gap_shifts", 0) + cov.get("covered_shifts", 0)
        text = f"{cov['gap_shifts']:,} of {total:,} elapsed shifts have no machine records"
        gap = cov.get("largest_gap") or {}
        if gap.get("shifts", 0) > 1:
            text += (f", including one continuous break from {str(gap['from'])[:16].replace('T', ' ')} to "
                     f"{str(gap['to'])[:16].replace('T', ' ')} ({gap['shifts']:,} shifts)")
        parts.append(text)
    if cov.get("outside_history_shifts"):
        parts.append(f"records start at {str(cov.get('recorded_first_timestamp', ''))[:16].replace('T', ' ')}, "
                     "so the earlier part of the requested period is not covered")
    elif cov.get("recorded_start") and cov.get("effective_start") and cov["effective_start"] > cov.get(
            "requested_start", ""):
        parts.append(f"records start on {cov['recorded_start']}")
    if cov.get("recorded_end") and cov.get("effective_end") and cov["effective_end"] < cov.get("requested_end", "") \
            and not cov.get("future_days_excluded"):
        parts.append(f"records end on {cov['recorded_end']}")
    if not parts:
        return None
    return "; ".join(parts) + " — missing periods are not counted as zero."


def production_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name_of) -> str:
    machines = data.get("machines") or []
    when = period_text(data.get("start_date"), data.get("end_date"))
    excluded = data.get("excluded_machines") or raw.get("excluded_machines") or {}
    limits = []
    raw_complete = str(raw.get("state") or "").upper() == "SUCCESS"

    def is_complete(machine):
        cov = machine.get("coverage") or {}
        return cov.get("state") == "COMPLETE" if cov.get("state") else raw_complete

    if len(machines) == 1 and not excluded:
        m = machines[0]
        cov = m.get("coverage") or {}
        complete = is_complete(m)
        verb = "produced" if complete else "has recorded production of"
        headline = (f"**{m.get('machine_name') or name_of(m['machine_id'])} {verb} {_fmt_num(m.get('total_production'))} "
                    f"parts** {when}.")
        per_shift = [t for t in m.get("shift_totals") or [] if t.get("covered_days")]
        detail = ""
        if len(per_shift) > 1:
            detail = ("By configured shift, that is " + and_list(
                [f"{_fmt_num(t.get('production'))} in shift {t.get('shift')}" for t in per_shift]) + ".")
        quality = ""
        rej = data.get("total_rejection")
        if rej is not None and m.get("total_production"):
            good = max(0, int(m["total_production"]) - int(rej))
            quality = (f"{_fmt_num(rej)} of them were entered as rejected, leaving {_fmt_num(good)} good parts "
                       f"({round(good / int(m['total_production']) * 100, 2):g}% good).")
        if cov.get("in_progress"):
            limits.append("The current shift is still running; its count is up to now.")
        limits.append(_coverage_sentence(cov))
        return join(headline, quality, detail,
                    kept(part_count_note(data.get("start_date"), data.get("end_date"), "shift")),
                    limitations_block(limits))
    rows = [m for m in machines if m.get("total_production") is not None]
    rows.sort(key=lambda m: (-int(m["total_production"]), m.get("machine_name") or ""))
    complete = bool(rows) and all(is_complete(m) for m in rows) and not excluded
    total = data.get("total_production")
    if total is None and rows:
        total = sum(int(m["total_production"]) for m in rows)
    if complete and rows:
        headline = (f"**{_fmt_num(total)} parts were produced** across {len(rows)} machine(s) {when}; "
                    f"**{rows[0].get('machine_name')}** produced the most ({_fmt_num(rows[0]['total_production'])}).")
    elif rows:
        headline = (f"**{_fmt_num(total)} parts are recorded** across {len(rows)} machine(s) {when}. "
                    "Coverage differs between machines, so this recorded total is incomplete.")
    else:
        headline = f"No production could be established {when}."
    # machine values in a sentence; every machine is in the chart and the Data Table tab
    table = []
    if len(rows) > 1:
        shown = [f"{m.get('machine_name')} {_fmt_num(m['total_production'])}" for m in rows[:4]]
        table = ["By machine: " + and_list(shown)
                 + (f", and {len(rows) - 4} more in the table below." if len(rows) > 4 else ".")]
    spans = []
    for m in rows:
        cov = m.get("coverage") or {}
        if not is_complete(m) and cov.get("recorded_start") and cov.get("recorded_end"):
            spans.append(f"{m.get('machine_name')}: recorded history is {cov['recorded_start']} to "
                         f"{cov['recorded_end']}" + (f", {cov['gap_shifts']} shift(s) without records"
                                                     if cov.get("gap_shifts") else ""))
    like_for_like = ""
    if not complete and len(rows) >= 2:
        # Scenario B/C: the same Production-screen results over the shifts every machine recorded (no new query).
        from analytics.coverage import shared_shift_production
        shared = shared_shift_production(rows, [m["machine_id"] for m in rows])
        if shared.get("shift_count"):
            vals = sorted(shared["values"].items(), key=lambda kv: -kv[1])
            by_id = {m["machine_id"]: m.get("machine_name") or name_of(m["machine_id"]) for m in rows}
            like_for_like = (f"Comparing like for like over the {shared['shift_count']} shifts in which every machine "
                             "has records, " + and_list([f"{by_id[mid]} produced {_fmt_num(v)}" for mid, v in vals])
                             + (f", so **{by_id[vals[0][0]]}** produced the most." if vals[0][1] != vals[-1][1]
                                else ", which is equal production."))
    details = []
    if spans:
        limits.append("The machines' records cover different spans, and uncovered time is not counted as zero.")
        details.append("**Recorded span of each machine**\n" + "\n".join(f"- {s}" for s in spans))
    if excluded:
        names = [name_of(mid) for mid in excluded]
        limits.append(and_list(names[:8] + ([f"{len(names) - 8} more"] if len(names) > 8 else []))
                      + f" {'have' if len(names) != 1 else 'has'} no usable production data for this period, "
                      "which is missing data rather than zero.")
    return join(headline, "\n".join(table) if rows else "", like_for_like, limitations_block(limits, details))


# shift-wise
def shift_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name_of,
                 period_note: Optional[str] = None) -> str:
    metric = data.get("metric") or "oee"
    key = data.get("value_key") or metric
    label = METRIC_LABEL.get(metric, metric)
    name = data.get("machine_name") or name_of(data.get("machine_id"))
    when = period_text(data.get("start_date"), data.get("end_date"))
    shifts = [s for s in data.get("shifts") or []]
    valued = [s for s in shifts if s.get(key) is not None]
    better_high = metric in _HIGHER_IS_BETTER
    low = _wants_low(query)
    if metric in ("downtime", "rejection"):
        low = bool(re.search(r"\b(least|lowest|fewest|minimum|best)\b", query or "", re.I))
        want_max = not low
    else:
        want_max = not low
    headline = f"No configured shift of {name} has a recorded {label} {when}."
    used_common = None          # set when the answer is stated over the common complete production days
    if valued:
        target = max(s[key] for s in valued) if want_max else min(s[key] for s in valued)
        winners = [s["shift"] for s in valued if s[key] == target]
        word = ("highest" if want_max else "lowest") if metric not in ("downtime",) else (
            "most" if want_max else "least")
        labels = [f"Shift {w}" if len(str(w)) <= 2 else str(w) for w in winners]
        names = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
        if len(valued) > 1 and len(winners) == len(valued):
            headline = (f"**All configured shifts of {name} have the same {label}** {when}: "
                        f"**{fmt_value(metric, target)}**, so no shift stands out.")
        elif len(winners) > 1 and data.get("comparable"):
            headline = f"**{names} share the {word} {label} on {name}** {when}: **{fmt_value(metric, target)}**."
        elif data.get("comparable"):
            headline = f"**{names} has the {word} {label} on {name}** {when}: **{fmt_value(metric, target)}**."
        else:
            common = data.get("common_days") or {}
            cvals = [s for s in common.get("shifts") or [] if s.get(key) is not None]
            if cvals:
                used_common = common
                # Fair basis: only production days on which every shift completed with records.
                ct = max(s[key] for s in cvals) if want_max else min(s[key] for s in cvals)
                cw = [f"Shift {s['shift']}" if len(str(s["shift"])) <= 2 else str(s["shift"])
                      for s in cvals if s[key] == ct]
                days = common.get("days") or []
                span = days[0] if len(days) == 1 else f"{days[0]} to {days[-1]}"
                if len(cw) == len(cvals) and len(cvals) > 1:
                    headline = (f"**All configured shifts of {name} have the same {label}** over the "
                                f"{common['day_count']} production day(s) on which every shift has records "
                                f"({span}): **{fmt_value(metric, ct)}**.")
                else:
                    verb = "has" if len(cw) == 1 else "share"
                    headline = (f"**{' and '.join(cw)} {verb} the {word} {label} on {name}**: "
                                f"**{fmt_value(metric, ct)}**, over the {common['day_count']} production day(s) on "
                                f"which every shift has records ({span}).")
            else:
                headline = (f"Among the recorded shift occurrences, **{names}** shows the {word} {label} on {name} "
                            f"{when} ({fmt_value(metric, target)}). No production day has records for every "
                            "shift, so this is not a definitive comparison.")
    columns = [(key, label.capitalize())]
    if metric in _SHIFT_OEE_FAMILY:
        columns = [("oee", "OEE"), ("availability", "Availability"), ("performance", "Performance"),
                   ("quality", "Quality"), ("utilization", "Utilization")]
    def all_recorded_table():
        rows = ["| Shift | " + " | ".join(c[1] for c in columns) + " | Recorded occurrences |",
                "|---|" + "---|" * (len(columns) + 1)]
        for s in shifts:
            occ = f"{s.get('covered', 0)}" + (f" ({s['no_data']} without records)" if s.get("no_data") else "") + (
                " · in progress" if s.get("in_progress") else "")
            rows.append(f"| {s.get('shift')} | " + " | ".join(fmt_value(c[0], s.get(c[0])) for c in columns)
                        + f" | {occ} |")
        return rows

    def shift_sentence(rows_):
        """Each shift's value in one sentence (same scope as the headline); for OEE the components follow."""
        parts = [f"shift {s.get('shift')} {fmt_value(metric if metric != 'oee' else 'oee', s.get(key))}"
                 for s in rows_]
        text = f"Across the shifts, {label} was " + and_list(parts) + "."
        if metric in ("oee", "availability", "performance", "quality") and key == "oee":
            comps = []
            for s in rows_:
                if s.get("availability") is not None:
                    comps.append(f"shift {s.get('shift')} at {_fmt_pct(s.get('availability'))} availability, "
                                 f"{_fmt_pct(s.get('performance'))} performance and {_fmt_pct(s.get('quality'))} quality"
                                 + (f" (utilization {_fmt_pct(s['utilization'])})"
                                    if s.get("utilization") is not None else ""))
            if comps:
                text += " Behind that, " + "; ".join(comps) + "."
        return text

    details = []
    if used_common:
        # Same scope as the headline (the days on which every shift has records). All recorded occurrences - a
        # different number of days per shift - are kept in the details.
        table = [shift_sentence(used_common.get("shifts") or [])]
        details.append(f"**All recorded shift occurrences {when}** (each shift over its own recorded days, so these "
                       "are not directly comparable):\n\n" + "\n".join(all_recorded_table()))
    else:
        table = [shift_sentence(shifts)]
        if any(s.get("no_data") or s.get("in_progress") for s in shifts):
            details.append("**Recorded occurrences per shift**\n\n" + "\n".join(all_recorded_table()))
    if re.search(r"\b(reject\w*|scrap)\b", query or "", re.I) and any(s.get("rejected") is not None for s in shifts) \
            and metric != "rejection":
        table.append("Rejections per shift: " + and_list([
            f"shift {s.get('shift')} {_fmt_num(s['rejected'])} of {_fmt_num(s.get('parts'))} parts"
            + (f" ({s['rejection_rate']:g}%)" if s.get("rejection_rate") is not None else "")
            for s in shifts if s.get("rejected") is not None]) + ".")
    if (re.search(r"\b(downtime|down\s*time|stoppages?|lost\s+time)\b", query or "", re.I) and metric != "downtime" and any(s.get("downtime_minutes") is not None for s in shifts)):
        table.append("Downtime per shift (the time behind availability): " + and_list([
            f"shift {s.get('shift')} {fmt_minutes(s['downtime_minutes'])} (availability "
            f"{s.get('availability'):g}%)" if s.get("availability") is not None else
            f"shift {s.get('shift')} {fmt_minutes(s['downtime_minutes'])}"
            for s in shifts if s.get("downtime_minutes") is not None]) + ".")
    avg = data.get("average_over_occurrences") or {}
    if metric in _SHIFT_OEE_FAMILY and avg.get(metric) is not None:
        extra = (f" (Average Utilization {_fmt_pct(avg['utilization'])})"
                 if metric == "oee" and avg.get("utilization") is not None else "")
        table.append(f"Average {label} over all {avg.get('occurrences')} recorded shift occurrences {when} (FactoryDB's "
                     f"'Average {label.upper() if metric == 'oee' else label.capitalize()}'): "
                     f"**{fmt_value(metric, avg[metric])}**{extra}. "
                     "Each shift's value is the plain average of its own occurrences, as FactoryDB's report lists them.")
    pooled_rows = [s for s in shifts if s.get("pooled")]
    if metric in _SHIFT_OEE_FAMILY and pooled_rows:
        details.append("**Pooled per shift** (all occurrences' times and parts combined, then one OEE): " + and_list([
            f"shift {s.get('shift')} OEE {_fmt_pct(s['pooled'].get('oee'))} (availability "
            f"{_fmt_pct(s['pooled'].get('availability'))}, performance {_fmt_pct(s['pooled'].get('performance'))}, "
            f"quality {_fmt_pct(s['pooled'].get('quality'))})" for s in pooled_rows]) + ".")
    limits = ([period_note] if period_note else []) + list(raw.get("warnings") or [])
    if any(s.get("performance_basis_missing") for s in shifts):
        limits.append("Performance is 0% because FactoryDB has no usable standard cycle time for the programs run "
                      "(std cycle time 'NA'); this is a configuration gap, not measured zero performance.")
    method = data.get("method")
    if method:
        details.append(f"_Method: {method}._")
    return join(headline, "\n".join(table), limitations_block(limits, details))


# downtime (single machine)
_DOWNTIME_DETAIL_NOTE = re.compile(r"(direct machinerealtimehistory downtime path|Sentinel reason codes|"
                                   r"Recorded coverage is \d+ s of the|not an enabled downtime setting)", re.I)


def downtime_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name_of) -> str:
    name = data.get("machine_name") or name_of(data.get("machine_id"))
    when = period_text(data.get("start_date"), data.get("end_date"))
    fmt = duration_formatter(query)
    total, period = data.get("total_downtime_minutes"), data.get("period_minutes")
    recorded = data.get("recorded_minutes")
    reasons = sorted([r for r in data.get("downtime_by_reason") or [] if r.get("minutes")],
                     key=lambda r: -r["minutes"])
    if total is None:
        return join(f"Downtime for {name} {when} could not be established (missing data, not zero).",
                    limitations_block(raw.get("warnings") or []))
    # share of the RECORDED time: unrecorded time is neither downtime nor running
    basis = recorded if recorded else period
    share = f" — {100 * total / basis:.1f}% of the recorded time" if basis else ""
    headline = f"**{name} had {fmt(total)} of downtime** {when}{share}."
    if reasons:
        top = reasons[0]
        headline += (f" The largest recorded reason was **{top['reason']}** ({fmt(top['minutes'])}, "
                     f"{100 * top['minutes'] / total:.0f}% of the downtime)." if total else "")
    table = ""
    if reasons and total:
        # shares are of the total downtime; time without a recorded reason code is named, not dropped
        nxt = [f"{r['reason']} ({fmt(r['minutes'])}, {100 * r['minutes'] / total:.0f}%)"
               for r in reasons[1:4]]
        table = ("The next largest reasons were " + and_list(nxt) + "." if nxt else "")
        if len(reasons) > 4:
            rest = sum(r["minutes"] for r in reasons[4:])
            table += (f" The remaining {len(reasons) - 4} reasons add up to {fmt(rest)} "
                      f"({100 * rest / total:.0f}%).")
        unattributed = round(total - sum(r["minutes"] for r in reasons), 2)
        if unattributed > 0.01:
            table += (f" A further {fmt(unattributed)} ({100 * unattributed / total:.0f}%) is not attributed "
                      "to any recorded reason.")
    limits, details = [], []
    if recorded is not None and period and recorded < period:
        # a few unrecorded minutes (23:57:30 of 24:00:00) do not change how the answer reads: Details, not the answer
        (limits if recorded < 0.98 * period else details).append(
            f"Machine records cover {fmt(recorded)} of the {fmt(period)} period; unrecorded time is not counted as "
            "downtime.")
    offline = data.get("offline_minutes")
    if offline:
        limits.append(f"The machine was offline (no power / no signal) for {fmt(offline)}; FactoryDB does not "
                      "count offline time as downtime.")
    running = data.get("running_minutes")
    if running is not None:
        details.append(f"Running time (FactoryDB status 11): {fmt(running)}. Downtime = idle + alarm time "
                       "(status 12 + 13).")
    for w in raw.get("warnings") or []:
        (details if _DOWNTIME_DETAIL_NOTE.search(w) or _TECHNICAL_NOTE.search(w) else limits).append(w)
    details.append("Reasons are the downtime codes recorded in FactoryDB; they do not establish a root cause.")
    return join(headline, table, limitations_block(limits, details))


# ERP: production orders and their tasks (operations)
def erp_tasks_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name_of) -> str:
    """Summary of the returned task rows. Order-level quantities are NOT derived: an order's operations each carry
    their own planned quantity, and FactoryDB defines no rule for combining them (no sum/max is applied)."""
    tasks = data.get("tasks") or []
    q = query or ""
    orders = sorted({t.get("order") for t in tasks if t.get("order")})
    machines = sorted({t.get("machine_name") or name_of(t.get("machine_id")) for t in tasks if t.get("machine_id")})
    status = {}
    for t in tasks:
        key = t.get("status") or f"code {t.get('status_code')}"
        status[key] = status.get(key, 0) + 1
    if not tasks:
        return "No production tasks match this request in FactoryDB."
    scope = f" on {machines[0]}" if len(machines) == 1 else (f" across {len(machines)} machines" if machines else "")
    filters = data.get("filters") or {}
    period = ""
    if filters.get("start_date") and filters.get("end_date"):
        period = (f" on {filters['start_date']}" if filters["start_date"] == filters["end_date"]
                  else f" from {filters['start_date']} to {filters['end_date']}")
    scope += period
    # the asked status ("aborted") names the tasks; a list cut at the row limit is "the latest N", never a total
    from factory_data.orders import STATUS_LABELS
    asked_status = STATUS_LABELS.get(filters.get("status")) if filters.get("status") is not None else None
    what = f"{asked_status.lower()} production task(s)" if asked_status else "production task(s)"
    count = f"The latest {len(tasks)}" if data.get("truncated") else f"{len(tasks)}"
    headline = (f"**{count} {what}{scope}** belong to **{len(orders)} production order(s)**"
                if orders else f"**{count} {what}{scope}** were found")
    order_less = sum(1 for t in tasks if not t.get("order"))
    status_text = ", ".join(f"{n} {s.lower()}" for s, n in sorted(status.items(), key=lambda kv: -kv[1]))
    headline += "." if asked_status else f": {status_text}."
    if re.search(r"\bassigned\b", q, re.I):
        headline += (" Every task listed is assigned to a machine: FactoryDB only lists ERP tasks once they are "
                     "assigned to a machine, and only machines you may see are included.")
    produced = [t for t in tasks if (t.get("produced_quantity") or 0) > 0]
    parts = []
    asks_difference = re.search(r"\b(difference|gap|variance|deviation|remaining|percent\w*)\b|%", q, re.I)
    if re.search(r"\b(highest|most|top|largest|biggest)\b", re.sub(r"\bmost\s+recent\b", "", q, flags=re.I), re.I) and produced and not asks_difference:
        top = sorted(produced, key=lambda t: -(t.get("produced_quantity") or 0))[:5]
        parts.append("The highest recorded outputs are " + and_list([
            f"{_fmt_num(t.get('produced_quantity'))} for order {t.get('order') or 'unknown'} operation "
            f"{t.get('operation_sequence') or '?'} on {t.get('machine_name') or name_of(t.get('machine_id'))}"
            for t in top]) + ". These are per task (operation); FactoryDB has no rule for adding up an order's "
            "operations, so no order total is given.")
    def _label(t):
        return f"order {t.get('order') or 'unknown'} operation {t.get('operation_sequence') or '?'}"

    plan_details = []
    if re.search(r"\b(planned|plan|actual|versus|vs\.?|progress|performance|remaining|percent\w*|below|"
                 r"behind|short\w*)\b|%", q, re.I):
        done = [t for t in tasks if t.get("planned_quantity") and t.get("produced_quantity") is not None]
        met = sum(1 for t in done if t["produced_quantity"] >= t["planned_quantity"])
        if done:
            # one short headline with the figures; the counting rule and the status breakdown go to the details
            planned_sum = sum(t["planned_quantity"] for t in done)
            produced_sum = sum(t["produced_quantity"] for t in done)
            short = [t for t in done if t["produced_quantity"] < t["planned_quantity"]]
            remaining = sum(t["planned_quantity"] - t["produced_quantity"] for t in short)
            where = (machines[0] if len(machines) == 1 else f"{len(machines)} machines" if machines else "All tasks")
            headline = (f"**{where}{period.replace(' from ', ', ').replace(' on ', ', ')}:** {count} task(s); produced "
                        f"**{_fmt_num(produced_sum)}** against **{_fmt_num(planned_sum)}** planned "
                        f"(**{produced_sum / planned_sum * 100:.1f}%**)."
                        + (f" {len(short)} task(s) fell short, by {_fmt_num(remaining)} parts in total." if short
                           else " No task fell short of its planned quantity."))
            plan_details += [
                f"{met} of {len(done)} task(s) with a planned quantity reached or exceeded it.",
                f"Task statuses: {status_text}; {len(orders)} production order(s).",
                "Planned and produced quantities are compared per task (operation); they are not added up per order "
                "because FactoryDB defines no rule for combining an order's operations."]

            def _gap_line(t, remaining_only=False):
                gap = t["produced_quantity"] - t["planned_quantity"]
                return (f"- Order {t.get('order') or 'unknown'}, operation {t.get('operation_sequence') or '?'}: "
                        f"planned {_fmt_num(t['planned_quantity'])}, produced {_fmt_num(t['produced_quantity'])} "
                        f"({'+' if gap > 0 else '−' if gap < 0 else '±'}{_fmt_num(abs(gap))})")
            if re.search(r"\b(biggest|largest|widest|greatest|most)\b.{0,40}\b(difference|gap|variance|deviation)\b",
                         q, re.I):
                top = sorted(done, key=lambda t: -abs(t["planned_quantity"] - t["produced_quantity"]))[:5]
                parts.append(kept("Biggest differences:\n" + "\n".join(_gap_line(t) for t in top)))
            elif re.search(r"\b(remaining|below|behind|short\w*)\b", q, re.I) and short:
                top = sorted(short, key=lambda t: -(t["planned_quantity"] - t["produced_quantity"]))[:5]
                parts.append(kept("Furthest below plan:\n" + "\n".join(_gap_line(t) for t in top)))
    no_output_asked = re.search(r"\b(without|no|zero|missing)\b.{0,40}\b(output|production|produced|completion|"
                                r"completed)\b", q, re.I)
    if re.search(r"\breject", q, re.I):
        rejected = [t for t in tasks if (t.get("task_rejected_quantity") or 0) > 0]
        if rejected:
            total = sum(t["task_rejected_quantity"] for t in rejected)
            by_reason = {}
            for t in rejected:
                reason = str(t.get("rejection_reason") or "").strip() or "no reason recorded"
                by_reason[reason] = by_reason.get(reason, 0) + t["task_rejected_quantity"]
            parts.append(f"{len(rejected)} of these tasks record rejected parts, {_fmt_num(total)} in total; by "
                         "recorded reason: " + and_list([f"{r} ({_fmt_num(n)})" for r, n in sorted(
                             by_reason.items(), key=lambda kv: -kv[1])[:3]]) + ".")
            if no_output_asked:
                absent = [t for t in rejected if t.get("produced_quantity") is None]
                zero = [t for t in rejected if t.get("produced_quantity") == 0]
                parts.append(f"Among the tasks with rejected parts, {len(absent)} have no completion quantity recorded "
                             f"at all and {len(zero)} record a completion quantity of 0."
                             + (" They are " + and_list([_label(t) for t in (absent + zero)[:5]]) + "."
                                if absent or zero else ""))
        else:
            parts.append("None of these tasks records any rejected parts.")
    elif no_output_asked:
        absent = [t for t in tasks if t.get("produced_quantity") is None]
        zero = [t for t in tasks if t.get("produced_quantity") == 0]
        parts.append(f"{len(absent)} task(s) have no output quantity recorded at all and {len(zero)} record an output "
                     "of 0." + (" They are " + and_list([_label(t) for t in (absent + zero)[:5]])
                                + (" and others in the table" if len(absent) + len(zero) > 5 else "") + "."
                                if absent or zero else ""))
    if re.search(r"\bstatus", q, re.I) and re.search(r"\b(latest|recent|timestamps?|updated?|last)\b", q, re.I):
        latest = {}
        for t in tasks:
            key = t.get("status") or f"code {t.get('status_code')}"
            stamp = max((s for s in (t.get("finish"), t.get("start")) if s and not str(s).startswith("0001")),
                        default=None)
            if stamp and stamp > latest.get(key, ""):
                latest[key] = stamp
        if latest:
            parts.append("The most recent recorded timestamp per status is " + and_list([
                f"{s.lower()} at {str(v)[:16].replace('T', ' ')}" for s, v in sorted(latest.items())]) + ".")
    if re.search(r"\b(trace|matching\s+keys?|unmatched|provenance)\b", q, re.I):
        order_rows = sum(1 for t in tasks if t.get("order"))
        parts.append(f"Each task is tied to its ERP order row by the shared key picode and to the machine by its work "
                     f"centre code: {order_rows} of {len(tasks)} task(s) have a matching order row and "
                     f"{len(tasks) - order_rows} do not. The machine's own part counter carries no task key, so a "
                     "task cannot be matched to individual counter readings; the task's recorded output quantity is "
                     "the shop-floor figure FactoryDB holds for it.")
    limits, details = [], list(plan_details)
    if filters.get("start_date") and filters.get("date_basis") in (None, "record_period"):
        details.append("A task is counted in the period of its execution start, else its execution finish, else its "
                       "planned date.")
    if order_less:
        limits.append(f"{order_less} task row(s) have no matching production order record in FactoryDB (the task's "
                      "input reference has no order row), so their order, material and planned quantity are "
                      "unavailable; they are shown as recorded, not invented.")
    if data.get("truncated"):
        limits.append(f"Only the first {len(tasks)} matching task rows are shown; at least "
                      f"{data.get('total_matching_lower_bound', len(tasks))} match.")
    if data.get("chronology_note"):
        limits.append(data["chronology_note"])
    for note in (data.get("aggregation_note"),):
        if note:
            details.append(note)
    zero_done = sum(1 for t in tasks if t.get("status") == "Completed" and t.get("produced_quantity") == 0)
    if zero_done:
        limits.append(f"{zero_done} completed task(s) record a produced quantity of 0 in FactoryDB.")
    details.append("Task rows come from productionoutfile joined to productioninfile on picode. Quantities and status "
                   "are recorded task values; they do not establish stoppage, setup, idle, or equipment-failure "
                   "causes.")
    body = "The full task list with filters is in the table below."
    return join(headline, *parts, body, limitations_block(limits, details))


def plant_alarm_answer(data: Dict[str, Any], query: str, name_of) -> str:
    """Plant-wide alarm history (get_alarm_analytics): totals, the machines with the most alarm records and the most
    frequent alarm codes, from FactoryDB alarm records only."""
    machines = data.get("machines") or []
    when = period_text(data.get("start_date"), data.get("end_date"))
    if not machines:
        return f"No machine has alarm records {when}."
    total = data.get("total_alarm_count") or 0
    head = (f"**{_fmt_num(total)} alarm records** across **{len(machines)} machine(s)** {when}"
            + (f" (of {data['machines_checked']} checked)." if data.get("machines_checked") else "."))
    top = machines[:5]
    lines = ["Machines with the most alarms:"] + [
        f"- {r.get('machine_name') or name_of(r['machine_id'])}: {_fmt_num(r['alarm_count'])}"
        + (f" (most often code {r['top_code']}"
           + (f", {r['top_code_description']}" if r.get("top_code_description") else "") + ")"
           if r.get("top_code") not in (None, "") else "")
        for r in top]
    codes = (data.get("by_code") or [])[:5]
    code_lines = (["Most frequent alarm codes:"] + [
        f"- Code {c['alarm_code']}" + (f" ({c['description']})" if c.get("description") else "")
        + f": {_fmt_num(c['count'])} records on {c['machines']} machine(s)" for c in codes]) if codes else []
    limits, details = [], []
    if data.get("machines_without_alarm_records"):
        n = len(data["machines_without_alarm_records"])
        details.append(f"{n} machine(s) have no alarm records in this period; they are listed apart, not counted as zero.")
    if data.get("machines_not_read"):
        limits.append(f"Alarm history could not be read for {len(data['machines_not_read'])} machine(s).")
    details.append("Alarm counts are FactoryDB alarm records (status-13 records per machine), using FactoryDB's own "
                   "counting rules; alarm codes set to be ignored are not counted.")
    return join(head, kept("\n".join(lines) + ("\n\n" + "\n".join(code_lines) if code_lines else "")),
                "The full list per machine is in the table below.", limitations_block(limits, details))


def _trend_value(v, unit) -> str:
    if v is None:
        return "no records"
    if unit == "%":
        return f"{v:g}%"
    if unit == "minutes":
        return fmt_minutes(v)
    return f"{_fmt_num(v)} {unit}"


def trend_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str) -> str:
    """Verified per-period figures (analytics/trends.py) written as plain sentences for the conversational pass."""
    metric, unit, gran = data.get("metric"), data.get("unit"), data.get("granularity")
    label = {"oee": "OEE", "production": "production", "downtime": "downtime", "rejection": "rejected parts",
             "setup": "setup time"}.get(metric, metric)
    when = period_text(data.get("start_date"), data.get("end_date"))
    parts, details = [], []
    for m in data.get("machines") or []:
        s, name = m["summary"], f"{m.get('machine_name')} ({m.get('machine_id')})"
        if not s.get("recorded_periods"):
            parts.append(f"{name} has no records {when}, so there is no {gran}ly {label} to show.")
            continue
        n_all = len(m["series"])
        lines = [f"{name}, {label} per {gran} {when}: {s['recorded_periods']} of {n_all} {gran}s have records."]
        if s["recorded_periods"] > 1:
            lines.append(f"Highest: {s['highest']['period']} at {_trend_value(s['highest']['value'], unit)}. "
                         f"Lowest: {s['lowest']['period']} at {_trend_value(s['lowest']['value'], unit)}. "
                         f"Median {_trend_value(s['median'], unit)}, average {_trend_value(s['mean'], unit)}.")
            rise, fall = s.get("largest_rise"), s.get("largest_fall")
            if fall and fall["change"] < 0:
                lines.append(f"Largest fall: from {fall['from']} to {fall['to']} "
                             f"({_trend_value(abs(fall['change']), unit)} lower).")
            if rise and rise["change"] > 0:
                lines.append(f"Largest rise: from {rise['from']} to {rise['to']} "
                             f"({_trend_value(rise['change'], unit)} higher).")
            lines.append(f"Overall it went from {_trend_value(s['first']['value'], unit)} ({s['first']['period']}) "
                         f"to {_trend_value(s['last']['value'], unit)} ({s['last']['period']}).")
        else:
            only = s["highest"]
            lines.append(f"Only {only['period']} has records: {_trend_value(only['value'], unit)}.")
        if metric in ("production", "rejection", "downtime", "setup"):
            lines.append(f"Total over the recorded {gran}s: {_trend_value(s['total'], unit)}.")
        if "threshold" in s:
            above = s["periods_above_threshold"]
            lines.append(f"{len(above)} {gran}(s) above {s['threshold']:g}{'%' if unit == '%' else ''}"
                         + (f": {', '.join(above[:12])}." if above else "."))
        missing = s["missing_periods"]
        if missing:
            lines.append(f"No records for {len(missing)} {gran}(s)"
                         + (f": {', '.join(missing[:8])}{' and more' if len(missing) > 8 else ''}." if missing else "."))
        parts.append(" ".join(lines))
        rows = [f"| {p['period']} | {_trend_value(p['value'], unit)} |" for p in m["series"]]
        details.append(f"**{name}**\n\n| {gran.title()} | {label} |\n|---|---|\n" + "\n".join(rows[:120]))
    return join("\n\n".join(parts), limitations_block([data.get("basis") or ""], details))


def plant_downtime_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, start=None, end=None) -> str:
    """Verified plant-wide downtime (analytics_engine.get_downtime_analytics) as plain sentences."""
    when = period_text(start, end)
    fmt = duration_formatter(query)
    rows = [m for m in data.get("machines") or [] if m.get("downtime_minutes") is not None]
    cov = data.get("coverage") or {}
    total = data.get("total_downtime_minutes")
    if total is None or not rows:
        return f"No machine returned downtime records {when}, so plant downtime cannot be established."
    rows.sort(key=lambda m: -m["downtime_minutes"])
    head = (f"Across {len(rows)} machine(s), the plant recorded {fmt(total)} of downtime {when}"
            f" - about {fmt(total / len(rows))} per machine on average.")
    top = and_list([f"{m.get('machine_name')} ({fmt(m['downtime_minutes'])})" for m in rows[:3]])
    low = rows[-1]
    body = f"The most downtime was on {top}; the least on {low.get('machine_name')} ({fmt(low['downtime_minutes'])})."
    limits, details = [], []
    missing = (cov.get("requested") or 0) - (cov.get("succeeded") or 0)
    if missing:
        limits.append(f"{missing} machine(s) returned no downtime values and are not included.")
    if any(m.get("coverage") == "recorded data only" for m in rows):
        limits.append("Some machines have records for only part of the period; unrecorded time is not counted as "
                      "downtime.")
    details.append("| Machine | Downtime | Main reasons |\n|---|---|---|\n" + "\n".join(
        f"| {m.get('machine_name')} | {fmt(m['downtime_minutes'])} | {', '.join((m.get('reasons') or [])[:3])} |"
        for m in rows))
    return join(head, body, limitations_block(limits, details))


def plant_oee_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name_of: Callable[[str], str],
                     requested_metric: Optional[str] = None) -> str:
    """Plant-wide OEE (analytics_engine.get_oee_analytics) as sentences: the asked figure first, then what it is
    made of. The plant figure is FactoryDB's plain mean over the machines, so nothing is recalculated here."""
    q = query or ""
    when = period_text(data.get("start_date"), data.get("end_date"))
    n = data.get("machines_counted")
    across = f" across {n} machine{'' if n == 1 else 's'}" if n else ""
    known = [(k, l, data.get(k)) for k, l in COMPONENTS if data.get(k) is not None]
    asks_component = bool(_COMPONENT_WORDS.search(q)) or (
        sum(bool(re.search(r"\b" + k + r"\b", q, re.I)) for k, _ in COMPONENTS) >= 2)
    if asks_component and known and (_wants_low(q) or _wants_high(q)):
        low = _wants_low(q) or not _wants_high(q)
        target = min(v for _, _, v in known) if low else max(v for _, _, v in known)
        winners = [l for _, l, v in known if v == target]
        word = "lowest" if low else "highest"
        verb = "is" if len(winners) == 1 else "are tied as"
        head = (f"**{' and '.join(winners)} {verb} the {word} plant-wide OEE component{'s' if len(winners) > 1 else ''}**"
                f" {when}, at **{_fmt_pct(target)}**{across}.")
        others = [f"{l.lower()} was {_fmt_pct(v)}" for _, l, v in known if l not in winners]
        body = (f"By comparison, {and_list(others)}, giving a plant OEE of {_fmt_pct(data.get('oee'))}."
                if others else "")
    elif requested_metric in ("availability", "performance", "quality"):
        head = (f"**Plant-wide {requested_metric} {when} was {_fmt_pct(data.get(requested_metric))}**{across}.")
        others = [f"{l.lower()} was {_fmt_pct(v)}" for k, l, v in known if k != requested_metric]
        body = (f"For context, {and_list(others)}, and overall OEE was {_fmt_pct(data.get('oee'))}."
                if others else "")
    else:
        head = f"**Plant-wide OEE {when} was {_fmt_pct(data.get('oee'))}**{across}."
        body = ""
        if len(known) == 3:
            lowest = min(known, key=lambda c: c[2])
            body = (f"That comes from availability of {_fmt_pct(data.get('availability'))}, performance of "
                    f"{_fmt_pct(data.get('performance'))} and quality of {_fmt_pct(data.get('quality'))}, so "
                    f"{lowest[1].lower()} is what holds plant OEE back the most.")
    body = (body + " " if body else "") + ("Each figure is the plain average over the machines, as FactoryDB "
                                           "calculates its plant OEE.")
    limits, details = [], []
    idle = data.get("machines_without_data") or []
    if idle:
        limits.append(f"{len(idle)} machine(s) recorded no activity in this period and count as 0% OEE in the "
                      f"average, as in FactoryDB: {and_list([name_of(m) for m in idle])}.")
    failed = data.get("machines_failed") or []
    if failed:
        limits.append(f"The OEE of {and_list([name_of(m) for m in failed])} could not be read, so the plant figure "
                      "leaves them out.")
    # the two notes above restate these backend warnings in readable form
    limits += [w for w in raw.get("warnings") or []
               if "recorded no activity in this period" not in w and not w.startswith("The OEE of some machines")]
    return join(head, body, limitations_block(limits, details))


def machine_rejection_answer(data: Dict[str, Any], raw: Dict[str, Any], query: str, name: str) -> str:
    """One machine's rejections (analytics_engine.get_machine_rejection) from recorded values only: processed,
    rejected and good parts, the rate where the processed count is complete, and the recorded rejection reasons.
    No target, benchmark or cause is added - FactoryDB records none for rejections."""
    q = query or ""
    when = period_text(data.get("start_date"), data.get("end_date"))
    rejected, processed, rate = data.get("total_rejection"), data.get("total_production"), data.get("rejection_rate")
    if rejected is None:
        return join(f"Rejections for {name} {when} could not be established.",
                    limitations_block(raw.get("warnings") or []))
    asks_rate = bool(re.search(r"\b(rates?|percent(age)?|ratio)\b|%", q, re.I))
    if rate is not None and asks_rate:
        head = (f"**The rejection rate for {name} {when} was {_fmt_pct(rate)}**: {_fmt_num(rejected)} of "
                f"{_fmt_num(processed)} processed parts were rejected.")
    elif rate is not None:
        head = (f"**{name} had {_fmt_num(rejected)} rejected part{'' if rejected == 1 else 's'}** {when}, out of "
                f"{_fmt_num(processed)} processed ({_fmt_pct(rate)} rejection rate).")
    else:
        head = f"**{name} had {_fmt_num(rejected)} rejected part{'' if rejected == 1 else 's'}** {when}."
    body = []
    if data.get("total_good") is not None:
        body.append(f"That leaves {_fmt_num(data['total_good'])} good parts.")
    reasons = sorted([r for r in data.get("by_reason") or [] if (r.get("quantity") or 0) > 0],
                     key=lambda r: -r["quantity"])
    if reasons:
        entries = [f"{r.get('reason')} ({_fmt_num(r['quantity'])})" for r in reasons[:3]]
        body.append(_ranked_sentence("The most rejections were recorded under", entries))
        if len(reasons) > 3:
            rest = sum(r["quantity"] for r in reasons[3:])
            body.append(f"The other {len(reasons) - 3} reasons account for {_fmt_num(rest)}.")
    unmatched = data.get("unmatched_reason_quantity")
    limits = list(raw.get("warnings") or [])
    if unmatched:
        limits.append(f"{_fmt_num(unmatched)} rejected parts have no matching configured rejection reason.")
    if rate is None:
        limits.append("No rejection rate is given because the processed-part count for this period could not be "
                      "verified.")
    note = (kept(part_count_note(data.get("start_date"), data.get("end_date"), "daily"))
            if processed is not None else "")
    return join(head, " ".join(body), note, limitations_block([x for x in limits if x]))


def _ranked_sentence(lead: str, entries: Sequence[str]) -> str:
    """'<lead> A, followed by B and C.' - the first entry is the answer, the rest are context."""
    if not entries:
        return ""
    return f"{lead} {entries[0]}" + (f", followed by {and_list(entries[1:])}" if len(entries) > 1 else "") + "."


def plant_rejection_answer(rows: Sequence[Dict[str, Any]], raw: Dict[str, Any], query: str,
                           name_of: Callable[[str], str], start=None, end=None) -> str:
    """Plant-wide rejections (analytics_engine.get_rejection_analytics) as sentences. A rejection rate is only
    stated where the processed-count denominator is complete; a missing rate is never shown as zero."""
    q = query or ""
    when = period_text(start, end)
    rows = [r for r in rows if r.get("rejection_count") is not None]
    if not rows:
        return f"No rejection entries were recorded {when}."
    name = lambda r: r.get("machine_name") or name_of(r.get("machine_id"))
    total = sum(r["rejection_count"] for r in rows)
    complete = all(r.get("production_count_complete") and r.get("production_count") is not None for r in rows)
    head = (f"**The plant recorded {_fmt_num(total)} rejected part{'' if total == 1 else 's'}** {when} "
            f"across {len(rows)} machine{'' if len(rows) == 1 else 's'}")
    if complete:
        processed = sum(r["production_count"] for r in rows)
        if processed:
            head += f", out of {_fmt_num(processed)} processed parts ({total / processed * 100:.2f}% rejected)"
    head += "."
    by_rate = re.search(r"\b(rates?|percent(age)?|ratio)\b|%", q, re.I)
    rated = [r for r in rows if r.get("rejection_rate") is not None]
    rejecting = [r for r in rows if r["rejection_count"] > 0]
    if by_rate and rated:
        rated.sort(key=lambda r: r["rejection_rate"], reverse=not _wants_low(q))
        word = "lowest" if _wants_low(q) else "highest"
        body = _ranked_sentence(f"The {word} rejection rate was on",
                                [f"{name(r)} ({_fmt_pct(r['rejection_rate'])})" for r in rated[:3]])
    elif rejecting:
        rejecting.sort(key=lambda r: r["rejection_count"], reverse=not _wants_low(q))
        word = "fewest" if _wants_low(q) else "most"
        body = _ranked_sentence(f"The {word} rejections were on", [
            f"{name(r)} ({_fmt_num(r['rejection_count'])}"
            + (f", {_fmt_pct(r['rejection_rate'])} of processed" if r.get("rejection_rate") is not None else "")
            + ")" for r in rejecting[:3]])
        clean = len(rows) - len(rejecting)
        if clean:
            body += f" {clean} machine{'' if clean == 1 else 's'} recorded no rejections."
    else:
        body = "No machine recorded any rejections in this period."
    details = ["| Machine | Rejected | Processed | Rejection rate |\n|---|---|---|---|\n" + "\n".join(
        f"| {name(r)} | {_fmt_num(r['rejection_count'])} | {_fmt_num(r.get('production_count'))} | "
        f"{_fmt_pct(r['rejection_rate']) if r.get('rejection_rate') is not None else 'not available'} |"
        for r in sorted(rows, key=lambda r: -r["rejection_count"]))]
    return join(head, body, limitations_block(list(raw.get("warnings") or []), details))


def _alarm_label(e) -> str:
    desc = e.get("description")
    return f"alarm {e.get('alarm_code')}" + (f" ({desc})" if desc else "")


def alarm_answer(data: Dict[str, Any], query: str, start=None, end=None) -> Optional[str]:
    """Question-specific alarm answers from recorded alarm episodes; None for a plain summary question."""
    q = query or ""
    name = data.get("machine_name") or data.get("machine_id") or "The machine"
    when = period_text(start, end)
    eps = sorted(data.get("episodes") or [], key=lambda e: e.get("start") or "")
    latest = sorted(data.get("latest_episodes") or [], key=lambda e: e.get("start") or "")
    by_code = data.get("by_code") or []
    unit = data.get("counting_unit", "episodes")

    def line(e):
        return (f"{str(e.get('start'))[:16].replace('T', ' ')} - {_alarm_label(e)}, "
                f"{fmt_minutes(round(float(e.get('duration_seconds') or 0) / 60, 1))}")

    m = re.search(r"\b(?:latest|last|most\s+recent|recent)\s+(\w+)?\s*(?:recorded\s+)?alarm", q, re.I)
    if m:
        words = {"one": 1, "three": 3, "five": 5, "ten": 10, "twenty": 20}
        token = (m.group(1) or "").lower()
        n = int(token) if token.isdigit() else words.get(token, 10)
        pool = eps or latest
        if not pool:
            return None
        picked = pool[-n:][::-1]
        note = "" if eps else " (taken from the last week of the period; longer periods are summarised per code)"
        return join(f"The {len(picked)} most recent recorded alarms on {name} {when}{note}, newest first:",
                    "\n".join(f"- {line(e)}" for e in picked))
    if re.search(r"\b(timings?|times|when)\b", q, re.I) and eps:
        shown = eps[:15]
        more = f" The first {len(shown)} of {len(eps)} are listed." if len(eps) > len(shown) else ""
        return join(f"{name} recorded {len(eps)} alarm stop(s) {when}.{more}",
                    "\n".join(f"- {line(e)}" for e in shown))
    if re.search(r"\b(trend|rise|rising|increase|frequency|toward\s+the\s+end|more\s+often)\b", q, re.I) and eps:
        per_day: Dict[str, int] = {}
        for e in eps:
            per_day[str(e.get("start"))[:10]] = per_day.get(str(e.get("start"))[:10], 0) + 1
        days = sorted(per_day)
        if len(days) < 2:
            only = days[0] if days else (start or "")
            return f"All {len(eps)} recorded alarm stop(s) on {name} fall on {only}, so there is no trend to compare."
        half = len(days) // 2
        first, second = days[:half], days[half:]
        a, b = sum(per_day[d] for d in first) / len(first), sum(per_day[d] for d in second) / len(second)
        verdict = "rose" if b > a * 1.1 else ("fell" if b < a * 0.9 else "stayed about the same")
        return join(f"Alarm frequency on {name} {verdict} toward the end of the period: {round(a, 1)} alarm stops per "
                    f"day in the first half ({first[0]} to {first[-1]}) versus {round(b, 1)} per day in the second "
                    f"half ({second[0]} to {second[-1]}).",
                    "Per day: " + ", ".join(f"{d} {per_day[d]}" for d in days) + ".")
    if re.search(r"\bconsecutive\b", q, re.I) and eps:
        dates_by_code: Dict[str, set] = {}
        desc = {}
        for e in eps:
            dates_by_code.setdefault(str(e.get("alarm_code")), set()).add(str(e.get("start"))[:10])
            desc[str(e.get("alarm_code"))] = e.get("description")
        from datetime import date as _d, timedelta as _td
        runs = []
        for code, ds in dates_by_code.items():
            dd = sorted(_d.fromisoformat(x) for x in ds)
            best = cur = 1
            for x, y in zip(dd, dd[1:]):
                cur = cur + 1 if y - x == _td(days=1) else 1
                best = max(best, cur)
            if best >= 2:
                runs.append((best, len(dd), code))
        runs.sort(key=lambda r: (-r[0], -r[1]))
        if not runs:
            return f"No alarm code on {name} recurred on consecutive recorded days {when}."
        top = runs[:8]
        return join(f"{len(runs)} alarm code(s) on {name} recurred on consecutive days {when}. The longest runs:",
                    "\n".join(f"- {_alarm_label({'alarm_code': c, 'description': desc.get(c)})}: {b} days in a row "
                              f"({n} days in total)" for b, n, c in top))
    if re.search(r"\b(longest|cumulative|most\s+time|total\s+duration|duration)\b", q, re.I) and by_code:
        m2 = re.search(r"\b(top|three|five|\d+)\b", q, re.I)
        n = 3 if not m2 else ({"three": 3, "five": 5}.get(m2.group(1).lower()) or
                              (int(m2.group(1)) if m2.group(1).isdigit() else 3))
        top = sorted(by_code, key=lambda c: -float(c.get("duration_seconds") or 0))[:n]
        return join(f"The {len(top)} alarm(s) with the longest cumulative duration on {name} {when}:",
                    "\n".join(f"- {_alarm_label(c)}: {fmt_minutes(round(float(c.get('duration_seconds') or 0) / 60, 1))}"
                              f" across {c.get('count', c.get('episodes'))} {unit}" for c in top))
    return None


def coverage_answer(data: Dict[str, Any], query: str) -> str:
    """Observed history coverage per machine (backend.function_registry.get_data_coverage)."""
    rows = data.get("machines") or []
    have = [r for r in rows if r.get("has_records")]
    none = [r for r in rows if not r.get("has_records")]
    lines = [f"- {r.get('machine_name')} ({r.get('machine_id')}): first record {r['first_record']}, "
             f"last record {r['last_record']}" for r in have[:40]]
    head = (f"{len(have)} of {len(rows)} machine(s) have recorded history." if len(rows) > 1 else
            (f"{have[0].get('machine_name')} ({have[0].get('machine_id')}) has records from {have[0]['first_record']} "
             f"to {have[0]['last_record']}." if have else
             f"{rows[0].get('machine_name')} ({rows[0].get('machine_id')}) has no recorded history."))
    parts = [head]
    if len(rows) > 1:
        parts.append("\n".join(lines))
        if none:
            parts.append("No records: " + ", ".join(f"{r.get('machine_name')} ({r.get('machine_id')})" for r in none) + ".")
    return join(*parts, limitations_block([data.get("basis") or ""]))


_PLANT_WIDE = r"[Pp]lant[\s\-\u2010\u2011]wide"


def family_wording(text: str, family: str) -> str:
    """A plant-style answer computed for one machine family ("OEE of all TC machines") re-labelled for that family:
    "Plant-wide OEE" -> "TC machines' OEE", "the plant recorded" -> "the TC machines recorded". Only the scope words
    change; every figure stays exactly as calculated."""
    group = f"{family} machines"
    rules = (
        (rf"\b[Aa]\s+{_PLANT_WIDE}\b|\b[Aa]\s+plant\b", "a combined"),
        (rf"\bthe\s+{_PLANT_WIDE}\b", f"the {group}'"),
        (rf"\b{_PLANT_WIDE}\b", f"{group}'"),
        (r"\bThe\s+plant\b", f"The {group}"),
        (r"\bthe\s+plant\b", f"the {group}"),
        (r"\b[Pp]lant(?=\s+(?:OEE|figure|downtime|total|average|availability|performance|quality|output|"
         r"production|rejection))", f"{group}'"),
    )
    for pattern, repl in rules:
        text = re.sub(pattern, repl, text)
    return text


_STATE_WORDS = (("WORKING", "running"), ("IDLE", "idle"), ("ALARM", "in alarm"), ("OFFLINE", "offline"),
                ("UNKNOWN", "in an unrecognised state"))


def _hours_minutes(seconds) -> str:
    minutes = int(round((seconds or 0) / 60))
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def _state_split(by_state: Dict[str, int], total: int) -> str:
    parts = [f"{word} {_hours_minutes(by_state[key])} ({by_state[key] / total * 100:.0f}%)"
             for key, word in _STATE_WORDS if by_state.get(key)]
    return and_list(parts)


def status_history_answer(data: Dict[str, Any], query: str, family: Optional[str] = None) -> str:
    """Recorded status over a past period (get_status_history): time in each state, per machine and combined.
    Durations are FactoryDB's recorded status seconds; nothing is estimated."""
    when = period_text(data.get("start_date"), data.get("end_date"))
    machines = data.get("machines") or []
    lines = []
    if len(machines) == 1:
        m = machines[0]
        lines.append(f"**{m['machine_name']} {when}: {_state_split(m['seconds_by_state'], m['total_seconds'])}.**")
        lines.append(f"That covers {_hours_minutes(m['total_seconds'])} of recorded status.")
    else:
        group = f"the {len(machines)} {family} machines" if family else f"the {len(machines)} machines"
        total = data.get("total_seconds") or sum(m["total_seconds"] for m in machines)
        lines.append(f"**Combined status of {group} {when}: {_state_split(data.get('totals') or {}, total)}.**")

        def share(m, key):
            return (m["seconds_by_state"].get(key, 0) / m["total_seconds"]) if m["total_seconds"] else 0
        notes = []
        for key, word in (("WORKING", "running"), ("IDLE", "idle"), ("ALARM", "in alarm"), ("OFFLINE", "offline")):
            ranked = [m for m in machines if m["seconds_by_state"].get(key)]
            if not ranked:
                continue
            best = max(ranked, key=lambda m: share(m, key))
            notes.append(f"{word} the most: {best['machine_name']} ({share(best, key) * 100:.0f}% of its time)")
        if notes:
            text = "; ".join(notes)
            lines.append(text[:1].upper() + text[1:] + ".")
        lines.append("The table below lists every machine.")
    if data.get("machines_without_records"):
        n = len(data["machines_without_records"])
        lines.append(f"{n} machine{'' if n == 1 else 's'} recorded no status {when}, so "
                     f"{'it is' if n == 1 else 'they are'} not included.")
    return "\n\n".join(lines)
