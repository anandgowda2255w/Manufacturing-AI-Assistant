"""Backend results turned into the compact text the response model reads: field selection, units, machine
names, numbers that must stay grounded, and the deterministic answers used when no model wording is needed."""
from __future__ import annotations

import re
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

# Prompt compaction - turns an (already row-capped) backend result into
# short "Label: value" plain text instead of a raw Python/JSON dump. This
# is what actually gets embedded in the prompt: no repeated field-name
# quoting, no braces/brackets, no duplicate display-name fields, and long
# nested lists (alerts, downtime reasons, daily breakdowns) collapse to a
# handful of "label (value)" pairs instead of full record dumps. Same
# numbers, far fewer tokens - directly cuts prompt size and inference time.

_PERCENT_KEY_HINTS = ("rate", "oee", "availability", "performance", "quality", "percent", "utilization")
_PROMPT_SKIP_KEYS = {
    "status", "message",
    "machine_display_name",
}

# Machine-ID fields that get folded into a single "Machine: Name (ID)"
# line for the prompt, resolved through the existing machine resolver -
# never hardcoded. compare_machine_analytics' per-machine records (and
# every other function's) all key on "machine_id" - a comparison's
# result is a LIST of such records, one per compared machine, not two
# differently-named fields - so a single mapping covers every function.
_MACHINE_ID_FIELD_LABELS = {
    "machine_id": "Machine",
}


def _resolve_machine_display(machine_id):
    """
    Resolve a raw machine ID to the standard "<Machine Name> (<ID>)" display
    form via the existing machine resolver's get_display_name() - the same
    resolver already used elsewhere (dashboard buttons, reports) to render
    machine references, so the chat/LLM surface and the dashboard surface
    now share one formatting rule instead of two. get_display_name()
    already falls back to the raw ID itself when the ID can't be resolved
    to any known machine, which is the one case a bare ID is acceptable.
    """
    if not machine_id:
        return machine_id
    try:
        return _core().get_resolver().get_display_name(str(machine_id))
    except Exception:
        return str(machine_id)


def _machine_field_line(key, value):
    """Return a formatted 'Machine: Name (ID)' style line for a machine-ID field, or None if key isn't one."""
    label = _MACHINE_ID_FIELD_LABELS.get(key)
    if not label:
        return None
    return f"{label}: {_resolve_machine_display(value)}"


def _humanize_key(key):
    return key.replace("_", " ").strip().title()


def _duration_unit(key):
    """Unit of a duration field from its backend name (``*_seconds``/``*_minutes``/``*_hours``), else None."""
    k = str(key or "").lower()
    for unit in ("seconds", "minutes", "hours"):
        if k.endswith(unit) or f"_{unit}_" in k or k.endswith(unit[:-1]):
            return unit
    return None


def _duration_text(value, unit):
    """Exact value with its unit plus the other units, so the model never converts durations itself."""
    seconds = float(value) * {"seconds": 1, "minutes": 60, "hours": 3600}[unit]
    return (f"{value} {unit} (= {seconds / 3600:,.2f} hours = {seconds / 60:,.2f} minutes"
            f" = {seconds:,.0f} seconds)")


def _compact_scalar(key, value):
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)) and any(h in key.lower() for h in _PERCENT_KEY_HINTS):
        return f"{value}%"
    unit = _duration_unit(key) if isinstance(value, (int, float)) else None
    if unit:
        return _duration_text(value, unit)
    return str(value)


_REPLY_NUMBER_RE = re.compile(r"(?<![\w.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\w])")


def _source_numbers(obj, out=None, key=""):
    """Every number in the backend data plus its unit conversions (durations) and percent forms."""
    out = set() if out is None else out
    if isinstance(obj, bool) or obj is None:
        return out
    if isinstance(obj, (int, float)):
        v = float(obj)
        out.update({v, v * 100, v / 100})
        unit = _duration_unit(key)
        if unit:
            s = v * {"seconds": 1, "minutes": 60, "hours": 3600}[unit]
            out.update({s, s / 60, s / 3600, s / 86400})
        return out
    if isinstance(obj, str):
        for token in _REPLY_NUMBER_RE.findall(obj):
            out.add(float(token.replace(",", "")))
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            _source_numbers(v, out, str(k))
        return out
    if isinstance(obj, (list, tuple)):
        for v in obj:
            _source_numbers(v, out, key)
    return out


def _ungrounded_reply_numbers(reply, data, *context):
    """Numbers in an LLM reply that no backend value (at the reply's precision) supports.

    The backend is the source of truth: a figure the model derived itself (e.g. a wrong minutes->hours
    conversion) is not shown. Dates, machine names and numbers in the question/arguments are context.
    """
    text = str(reply or "")
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?\b", " ", text)
    context_numbers = set()
    for c in context:
        _source_numbers(c, context_numbers)
    sources = _source_numbers(data) | context_numbers
    bad = []
    for token in _REPLY_NUMBER_RE.findall(text):
        value = float(token.replace(",", ""))
        if value <= 3 or (value.is_integer() and 1900 <= value <= 2100):
            continue                                   # small counts in prose / calendar years
        decimals = len(token.split(".")[1]) if "." in token else 0
        tolerance = 0.5 * 10 ** -decimals + 1e-9
        if not any(abs(value - s) <= tolerance or (s and abs(value - s) / abs(s) <= 0.005) for s in sources):
            bad.append(token)
    return bad


def _investigation_answer(data, raw_data):
    """Deterministic rendering of investigate_machine_performance (values are backend values only)."""
    machine = _resolve_machine_display(data.get("machine_id")) if data.get("machine_id") else "Machine"
    lines = [f"Performance investigation — {machine}",
             f"Period: {data.get('start_date')} to {data.get('end_date')}", "", "Recorded evidence:"]
    lines += [f"- {f}" for f in data.get("findings") or []] or ["- No section returned recorded values."]
    if data.get("possible_factors"):
        lines += ["", "What these records can indicate (not a confirmed cause):"]
        lines += [f"- {f}" for f in data["possible_factors"]]
    none_recorded = set(data.get("none_recorded") or [])
    if none_recorded:
        labels = {"alarms": "alarm records", "rejection": "rejection entries"}
        lines += ["", "None recorded in this period: " + ", ".join(labels.get(k, k) for k in sorted(none_recorded)) + "."]
    missing = {k: v for k, v in (data.get("sections") or {}).items()
               if v.get("state") != "SUCCESS" and k not in none_recorded}
    if missing:
        lines += ["", "Not available for this period:"]
        lines += [f"- {k.replace('_', ' ')}: {v.get('message') or v.get('state')}" for k, v in missing.items()]
    lines += ["", data.get("evidence_note") or ""]
    return "\n".join(line for line in lines if line is not None).strip()


_COMPARE_COLUMNS = (("production", "Production", "units"), ("oee", "OEE", "%"), ("availability", "Availability", "%"),
                    ("performance", "Performance", "%"), ("quality", "Quality", "%"),
                    ("downtime", "Downtime", "min"), ("rejection", "Rejected qty", "units"))


def _comparison_answer(rows, arguments, raw_data, user_query=""):
    """Deterministic machine comparison: every machine, every metric, missing values named (never zero).

    The LLM narrative read None as "no downtime" and invented rankings across unrelated metrics (2026-11-05 bank
    run). This lists the backend values and states, per metric, which machine is highest/lowest among those that
    have a value."""
    asked = [c for c in _COMPARE_COLUMNS if re.search(r"\b" + c[0] + r"\b", user_query or "", re.I)]
    if re.search(r"\b(components?)\b", user_query or "", re.I):
        asked = [c for c in _COMPARE_COLUMNS if c[0] in ("availability", "performance", "quality", "oee")]
    columns = asked or list(_COMPARE_COLUMNS)
    start, end = arguments.get("start_date"), arguments.get("end_date")
    lines = [f"Machine comparison ({start} to {end})" if start and end else "Machine comparison"]

    def fmt(key, unit, value):
        if value is None:
            return "unavailable"
        if unit == "%":
            return f"{value:.2f}%"
        if unit == "min":
            return f"{value:,.2f} min ({value / 60:,.2f} h)"
        return f"{value:,.0f} {unit}" if float(value).is_integer() else f"{value:,.2f} {unit}"

    for row in rows:
        label = _resolve_machine_display(row["machine_id"])
        parts = [f"{title} {fmt(key, unit, row.get(key))}" for key, title, unit in columns]
        note = " (values over recorded data only)" if row.get("partial_coverage") else ""
        lines.append(f"- {label}{note}: " + "; ".join(parts))
    for key, title, unit in columns:
        have = [(r[key], r["machine_id"]) for r in rows if r.get(key) is not None]
        if len(have) >= 2:
            hi, lo = max(have), min(have)
            if hi[0] != lo[0]:
                lines.append(f"{title}: highest {_resolve_machine_display(hi[1])} ({fmt(key, unit, hi[0])}), "
                             f"lowest {_resolve_machine_display(lo[1])} ({fmt(key, unit, lo[0])}).")
    missing = (raw_data or {}).get("missing_metrics") or {}
    for mid, info in missing.items():
        shown = [m for m in info.get("metrics", []) if any(m == c[0] for c in columns)]
        if shown:
            lines.append(f"Unavailable for {_resolve_machine_display(mid)}: {', '.join(shown)} — {info.get('reason')} "
                         "(not counted as zero).")
    for mid, reason in ((raw_data or {}).get("excluded_machines") or {}).items():
        lines.append(f"Not compared: {_resolve_machine_display(mid)} — {reason}.")
    if any(r.get("partial_coverage") for r in rows):
        lines.append("Machines marked 'values over recorded data only' have gaps in the period; gaps are not zero, "
                     "so totals for machines with different coverage are not directly comparable.")
    lines.append("Higher downtime or rejected quantity is worse; higher production, OEE and its components are better.")
    return "\n".join(lines)


def _downtime_answer(data, raw_data):
    """Deterministic downtime reply: recorded values only, durations pre-converted, no causes inferred."""
    def h(minutes):
        return "unavailable" if minutes is None else f"{minutes / 60:,.2f} h ({minutes:,.2f} min)"

    def share(minutes):
        period = data.get("period_minutes")
        return f" = {100 * minutes / period:.1f}% of the period" if period and minutes is not None else ""

    machine = _resolve_machine_display(data["machine_id"]) if data.get("machine_id") else "Machine"
    total = data.get("total_downtime_minutes")
    lines = [f"Downtime — {machine}", f"Period: {data.get('start_date')} to {data.get('end_date')}",
             f"Total downtime (idle + alarm, FactoryDB status 12 + 13): {h(total)}{share(total)}."]
    reasons = [r for r in data.get("downtime_by_reason") or [] if r.get("minutes")]
    if reasons:
        lines.append("By reason:")
        lines += [f"- {r['reason']}: {h(r['minutes'])}" for r in reasons[:8]]
    running, offline = data.get("running_minutes"), data.get("offline_minutes")
    if running is not None:
        lines.append(f"Running (status 11): {h(running)}{share(running)}.")
    if offline:
        lines.append(f"Offline (status B, no power / no signal): {h(offline)}{share(offline)}. Offline time is not "
                     "downtime in FactoryDB's calculation"
                     + (" — zero downtime here does NOT mean the machine was running." if not total else "."))
    recorded, period = data.get("recorded_minutes"), data.get("period_minutes")
    if recorded is not None and period and recorded > period:
        lines.append(f"Recorded time {h(recorded)} exceeds the {h(period)} period. Recorded samples x the configured sample frequency exceed the period length: samples arrived more often than configured. FactoryDB time values (samples x frequency) are therefore overstated for this period.")
    if recorded is not None and period and recorded < period:
        lines.append(f"Recorded samples cover {h(recorded)} of the {h(period)} period; unrecorded time is not "
                     "counted as downtime.")
    for warning in (raw_data.get("warnings") or [])[:2]:
        if "midnight" not in warning and "materialized views were unavailable" not in warning:
            lines.append(f"Note: {warning}")
    lines.append("These are recorded values; the data does not identify why the downtime occurred beyond the "
                 "reason codes entered.")
    return "\n".join(lines)


_SENTENCE_LABEL_FIXES = {"oee": "OEE", "id": "ID", "kpi": "KPI", "erp": "ERP"}


def _sentence_label(key):
    """'average_oee_pct' -> 'average OEE': a field name written for use inside a sentence."""
    words = [w for w in str(key or "").lower().split("_") if w and w not in ("pct", "percent")]
    return " ".join(_SENTENCE_LABEL_FIXES.get(w, w) for w in words) or str(key)


def _value_phrases(mapping, limit=None):
    """['availability was 73.01%', ...] for every number in a dict (booleans and nested values skipped)."""
    out = []
    for k, v in mapping.items():
        if not isinstance(v, (int, float)) or isinstance(v, bool) or k in _PROMPT_SKIP_KEYS or f"{k}_pct" in mapping:
            continue
        unit = _duration_unit(k)
        if unit:
            # 'actual setup seconds' 3600 -> 'actual setup was 1.00 hours (3600 seconds)'
            label = " ".join(w for w in _sentence_label(k).split() if w.rstrip("s") != unit.rstrip("s"))
            hours = float(v) * {"seconds": 1, "minutes": 60, "hours": 3600}[unit] / 3600
            out.append(f"{label or 'duration'} was {hours:,.2f} hours ({v} {unit})")
        else:
            out.append(f"{_sentence_label(k)} was {_compact_scalar(k, v)}")
    return out[:limit] if limit else out


def _deterministic_data_answer(function_name, arguments, raw_data):
    """Plain statement of the backend result in sentences (used when the model's wording cannot be trusted)."""
    from llm import answer_builder as ab
    data = raw_data.get("data") if isinstance(raw_data, dict) else None
    machine = None
    if isinstance(data, dict) and data.get("machine_id"):
        machine = _resolve_machine_display(data["machine_id"])
    start, end = arguments.get("start_date"), arguments.get("end_date")
    title = _sentence_label(str(function_name or "result").replace("get_", "").replace("calculate_", ""))
    title = title[:1].upper() + title[1:]
    subject = title + (f" for {machine}" if machine else "") + (f" {ab.period_text(start, end)}" if start or end else "")
    sentences, notes = [], []
    if isinstance(data, dict):
        top = {k: v for k, v in data.items() if k not in ("machine_id", "machine_name")}
        phrases = _value_phrases(top)
        sentences.append(f"{subject}: {ab.and_list(phrases)}." if phrases else f"{subject}.")
        for key, value in data.items():
            if key in _PROMPT_SKIP_KEYS or not (isinstance(value, list) and value and isinstance(value[0], dict)):
                continue
            entries = []
            for item in value[:10]:
                label = next((str(item[k]) for k in ("reason", "name", "alarm_code", "shift", "date",
                                                     "machine_name", "machine_id") if item.get(k)), None)
                nums = _value_phrases(item, 3)
                if label and nums:
                    entries.append(f"{label} ({', '.join(nums)})")
            if entries:
                more = f", plus {len(value) - 10} more in the data table" if len(value) > 10 else ""
                sentences.append(f"By {_sentence_label(key)}: {ab.and_list(entries)}{more}.")
        # Fleet results ({"machines": {id: {status, data, reason_code}}}): every established value per machine, and
        # why the others were not established - never shown as zero.
        plant = data.get("plant")
        if isinstance(plant, dict):
            nums = _value_phrases(plant, 3)
            if nums:
                sentences.append("Across the machines with values, " + ab.and_list(nums)
                                 + ("." if plant.get("complete") else ", although not every machine has a value."))
        machines = data.get("machines")
        if isinstance(machines, dict):
            have, missing = [], []
            for mid, entry in sorted(machines.items()):
                if not isinstance(entry, dict):
                    continue
                label = _resolve_machine_display(mid)
                inner = entry.get("data") if isinstance(entry.get("data"), dict) else {}
                nums = _value_phrases(inner, 4)
                status = str(entry.get("status") or "").upper()
                if status in ("SUCCESS", "PARTIAL") and nums:
                    have.append(f"{label} ({', '.join(nums)}"
                                + ("; recorded data only" if status == "PARTIAL" else "") + ")")
                else:
                    missing.append(f"{label} ({entry.get('message') or entry.get('reason_code') or status or 'unavailable'})")
            if have:
                sentences.append("Per machine: " + ab.and_list(have) + ".")
            if missing:
                sentences.append("No value could be established for " + ab.and_list(missing)
                                 + "; these are not counted as zero.")
    elif isinstance(data, list):
        # Per-machine rows (e.g. plant rejection analytics): every established value; None stays "unavailable".
        entries = []
        for row in data[:40]:
            if not isinstance(row, dict):
                continue
            label = _resolve_machine_display(row["machine_id"]) if row.get("machine_id") else "one row"
            parts = _value_phrases({k: v for k, v in row.items() if k != "machine_id"}, 4)
            parts += [f"{_sentence_label(k)} unavailable" for k, v in row.items()
                      if v is None and not k.endswith(("_status", "_complete"))][:max(0, 4 - len(parts))]
            if parts:
                entries.append(f"{label} ({', '.join(parts)})")
        if entries:
            more = f", plus {len(data) - 40} more in the data table" if len(data) > 40 else ""
            sentences.append(f"{subject}: {ab.and_list(entries)}{more}.")
        else:
            sentences.append(f"{subject}.")
    else:
        sentences.append(f"{subject}.")
    if str((raw_data or {}).get("state") or "").upper() == "PARTIAL":
        notes.append("Coverage is partial; missing periods are not counted as zero.")
    notes += list(((raw_data or {}).get("warnings") or [])[:3])
    return ab.join(" ".join(sentences), ab.limitations_block(notes))


def _compact_list_field(value):
    """Collapse a list (of small dicts or plain values) into a short comma-separated summary, max 3 items."""
    if not value:
        return None
    label_keys = ("reason", "alert_type", "machine_name", "machine_id", "name", "date")
    value_keys = ("minutes", "count", "severity", "value", "downtime_minutes", "rejection_count")
    items = []
    for item in value[:3]:
        if isinstance(item, dict):
            if item.get("machine_id"):
                # prefer the resolved "Name (ID)" form over a bare name or
                # bare ID whenever a machine ID is present on the item.
                label = _resolve_machine_display(item["machine_id"])
            else:
                label = next((item[k] for k in label_keys if item.get(k) not in (None, "")), None)
            val = next((item[k] for k in value_keys if item.get(k) not in (None, "")), None)
            if label is not None and val is not None:
                items.append(f"{label} ({val})")
            elif label is not None:
                items.append(str(label))
            else:
                scalars = [f"{k}={v}" for k, v in item.items() if isinstance(v, (str, int, float, bool))]
                items.append(", ".join(scalars[:2]) if scalars else "...")
        else:
            items.append(str(item))
    return ", ".join(items)


def _compact_record_lines(record):
    """Turn one flat analytics record into short 'Label: value' lines, skipping noisy/duplicate fields."""
    lines = []
    has_machine_id = bool(record.get("machine_id"))
    for key, value in record.items():
        if key in _PROMPT_SKIP_KEYS or value in (None, ""):
            continue
        machine_line = _machine_field_line(key, value)
        if machine_line is not None:
            lines.append(machine_line)
            continue
        if key == "machine_name" and has_machine_id:
            # already folded into the "Machine: Name (ID)" line above -
            # showing it again separately would just duplicate the name.
            continue
        if isinstance(value, dict):
            continue  # avoid deep nesting in the prompt
        if isinstance(value, list):
            summary = _compact_list_field(value)
            if summary:
                lines.append(f"{_humanize_key(key)}: {summary}")
            continue
        lines.append(f"{_humanize_key(key)}: {_compact_scalar(key, value)}")
    return lines


def _compact_data_for_prompt(data):
    """
    Convert the row-capped backend result into the short plain-text block
    that actually goes into the LLM prompt (see module-level docstring
    above for why). Handles the two shapes every backend function
    returns: a list of per-machine records, or a single dict that may
    itself contain a nested sub-table.
    """
    if isinstance(data, list):
        blocks = [
            "\n".join(_compact_record_lines(r)) if isinstance(r, dict) else str(r)
            for r in data
        ]
        return "\n\n".join(b for b in blocks if b)

    if isinstance(data, dict):
        top_lines, sub_blocks = [], []
        has_machine_id = bool(data.get("machine_id"))
        for key, value in data.items():
            if key in _PROMPT_SKIP_KEYS or value in (None, ""):
                continue
            machine_line = _machine_field_line(key, value)
            if machine_line is not None:
                top_lines.append(machine_line)
                continue
            if key == "machine_name" and has_machine_id:
                continue
            if isinstance(value, list) and value and isinstance(value[0], dict):
                sub = "\n\n".join(
                    "\n".join(_compact_record_lines(r)) for r in value if isinstance(r, dict)
                )
                sub_blocks.append(f"{_humanize_key(key)}:\n{sub}")
                continue
            if isinstance(value, list):
                summary = _compact_list_field(value)
                if summary:
                    top_lines.append(f"{_humanize_key(key)}: {summary}")
                continue
            if isinstance(value, dict):
                continue
            top_lines.append(f"{_humanize_key(key)}: {_compact_scalar(key, value)}")

        parts = (["\n".join(top_lines)] if top_lines else []) + sub_blocks
        return "\n\n".join(p for p in parts if p)

    return str(data)
