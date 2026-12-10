"""Several measures in one question ("production and downtime of HMC-2"), per machine or per shift: planning,
running each measure and combining the answers."""
from __future__ import annotations

import re
from backend.manufacturing_source import ManufacturingSourceUnavailable
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

# SEVERAL MEASURES IN ONE QUESTION
# "Production and downtime of HMC-2 last week": each measure runs its own existing function for the same scope and
# period (each with its usual validation and authorization), and the answers are combined into one reply
# (function_name "multi_analytics_call", raw_data {"calls": [...]}, which the dashboard and reports already render).
# While the period or machine is still missing, the pending request is the first measure's function with the others
# carried in arguments["_also_functions"]; _execute_and_respond runs the whole list once they are supplied.
_MEASURE_SCOPE_KEYS = ("machine_id", "machine_ids", "start_date", "end_date")
_REJECTION_RATE_WORDING = re.compile(
    r"\b(?:rejection|reject|scrap)\s+(?:rate|ratio|percentage|%)|\b(?:rate|percentage|share)\s+of\s+(?:rejections?|"
    r"rejected|scrap)|\b(?:rejection|reject|scrap)\s*%", re.I)


def _plant_when_every_machine(selection, user_id):
    """A per-machine shift-wise follow-up that covers every machine the user may see (a ranking "among" all of them)
    is the plant-wide shift breakdown - one plant calculation instead of one per machine."""
    args = (selection or {}).get("arguments") or {}
    if (selection or {}).get("function") != "get_shift_analytics" or not args.get("_also_functions") or not user_id:
        return selection
    machines = {args.get("machine_id")} | {(e.get("arguments") or {}).get("machine_id")
                                            for e in args["_also_functions"] if isinstance(e, dict)}
    try:
        from backend.authorization import get_authorized_machine_ids
        allowed = set(get_authorized_machine_ids(user_id) or [])
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        return selection
    if not allowed or not allowed <= machines:
        return selection
    plant = {k: v for k, v in args.items() if k in ("start_date", "end_date", "metric")}
    return dict(selection, arguments={**plant, "scope": "plant"})


def _measure_list_plan(user_query):
    """[(measure, function)] when the question lists several measures for one machine or the plant; for a shift-wise
    question with several measures and/or machines, {"kind": "shift", ...} (see _answer_shift_plan); else None."""
    from llm import multi_measure
    from llm.function_selector import _has_plant_scope
    shift = multi_measure.shift_measures(user_query)
    named = multi_measure.measures_named(user_query)
    measures = shift or multi_measure.measures_in(user_query) or named
    if not measures:
        return None
    try:
        ids = _core().extract_machine_mentions(user_query, allow_fallback_span=False)
    except Exception:
        return None
    if shift:
        plant = not ids and _has_plant_scope(user_query)
        if (len(shift) < 2 and len(ids) < 2) or not (ids or plant):
            return None                     # one measure for one machine / the plant: the usual shift-wise path
        return {"kind": "shift", "measures": shift, "machines": ids, "plant": plant}
    if len(ids) > 1:
        # several named machines ("OEE and downtime of HMC-2 and VTL-4"): side by side (see _answer_machines_plan)
        return {"kind": "machines", "measures": named, "machines": ids} if named else None
    if not multi_measure.measures_in(user_query):
        return None                         # one measure for one machine / the plant: the usual path
    plant = not ids and _has_plant_scope(user_query)
    plan = [(m, multi_measure.function_for(m, plant)) for m in measures]
    return None if any(f is None for _, f in plan) else plan


def _measure_arguments(function_name, base):
    from llm import multi_measure
    declared = _core().ALL_DECLARED_PARAMS.get(function_name, [])
    args = {k: base[k] for k in _MEASURE_SCOPE_KEYS if base.get(k) is not None and k in declared}
    args.update(multi_measure.EXTRA_ARGUMENTS.get(function_name, {}))
    return args


def _with_measure_list(response, function_name, also, names=None):
    """A response still waiting for a period or machine keeps the other measures of the question."""
    pending = response.get("pending_state")
    if not (isinstance(pending, dict) and pending.get("function") == function_name and also):
        return None
    args = dict(pending.get("arguments") or {}, _also_functions=list(also))
    out = dict(response, pending_state=dict(pending, arguments=args), arguments=args)
    if names:
        out["reply"] = f"I'll show {names} together. " + (response.get("reply") or "")
    return out


def _answer_measure_list(plan, user_query, chat_history, date_shortcut, db_range, user_id):
    from llm import multi_measure
    from llm.answer_builder import and_list
    (first_measure, first_function), rest = plan[0], plan[1:]
    _core()._log_function_selection(first_function, reason=f"Several measures in one question: {[m for m, _ in plan]}")
    first_arguments = dict(multi_measure.EXTRA_ARGUMENTS.get(first_function, {}))
    ids = _core().extract_machine_mentions(user_query, allow_fallback_span=False)
    if ids and "machine_id" in _core().ALL_DECLARED_PARAMS.get(first_function, []):
        first_arguments["machine_id"] = ids[0]
    first = _core()._handle_fresh_query(
        multi_measure.narrowed_query(user_query, first_measure), chat_history, date_shortcut, db_range,
        user_id=user_id, selection_override={"intent": "manufacturing", "function": first_function,
                                             "arguments": first_arguments})
    names = [multi_measure.label(m) for m, _ in plan]
    waiting = _with_measure_list(first, first_function, [f for _, f in rest],
                                 and_list([n if n.isupper() else n.lower() for n in names]))
    if waiting:
        return waiting
    base = first.get("arguments") or {}
    if not (base.get("start_date") and base.get("end_date")):
        return first                        # not answerable (unknown or unauthorized machine, invalid period...)
    from llm.pipeline_log import run_all
    from llm.pipeline_log import progress
    progress.part_ready(multi_measure.label(first_measure), user_query, first)

    def run_measure(m, f):
        with progress.part(multi_measure.label(m)):
            r = _core()._execute_and_respond(f, _measure_arguments(f, base), multi_measure.narrowed_query(user_query, m),
                                             None, db_range=None, pre_validated=False, user_id=user_id)
        progress.part_ready(multi_measure.label(m), user_query, r)      # shown at once (live answer area)
        return r
    # the other measures run at the same time (llm/pipeline_log.py: run_all): the wait is about the slowest one, not the sum
    others = run_all([lambda m=measure, f=function_name: run_measure(m, f) for measure, function_name in rest])
    responses = [(first_measure, first)] + [(m, r) for (m, _), r in zip(rest, others)]
    return _combined_measure_response(responses, base)


MAX_SHIFT_SECTIONS = 8          # machine x measure breakdowns in one shift-wise answer


def _answer_shift_plan(plan, user_query, chat_history, date_shortcut, db_range, user_id):
    """Shift-wise answer for several measures and/or machines ("downtime and OEE of HMC-2 and VTL-4 yesterday
    shiftwise"): one shift breakdown per machine and measure (get_shift_analytics), combined into one answer. A
    measure FactoryDB does not calculate per shift (alarms, setup time) is shown for the asked period instead, with a
    note saying so. The whole set waits once for a missing period, then runs together (_execute_measure_list)."""
    from analytics.shift_analytics import SUPPORTED_METRICS
    from llm import multi_measure
    from llm.answer_builder import and_list
    scopes = [{"scope": "plant"}] if plan["plant"] else [{"machine_id": m} for m in plan["machines"]]
    entries, skipped = [], []
    for measure in plan["measures"]:
        if measure in SUPPORTED_METRICS:
            entries += [{"function": "get_shift_analytics", "arguments": {**scope, "metric": measure}} for scope in scopes]
            continue
        function_name = multi_measure.function_for(measure, plan["plant"])
        if not function_name:
            skipped.append(measure)
            continue
        extra = dict(multi_measure.EXTRA_ARGUMENTS.get(function_name, {}))
        entries += [{"function": function_name, "not_per_shift": measure,
                     "arguments": {**{k: v for k, v in scope.items() if k != "scope"}, **extra}} for scope in scopes]
    if not entries:
        return _core()._plain_reply(_not_per_shift_sentence(skipped))
    if len(entries) > MAX_SHIFT_SECTIONS:
        return _core()._plain_reply(f"That is {len(entries)} shift breakdowns ({len(plan['measures'])} measures × "
                            f"{len(scopes)} machines). Ask for up to {MAX_SHIFT_SECTIONS} at a time - for example "
                            "fewer machines or fewer measures.")
    first, rest = entries[0], entries[1:]
    arguments = dict(first["arguments"])
    if first.get("not_per_shift"):
        arguments["_not_per_shift"] = first["not_per_shift"]
    if rest:
        arguments["_also_functions"] = rest
    _core()._log_function_selection(first["function"], reason=f"Shift-wise: {plan['measures']} for "
                                                       f"{'the plant' if plan['plant'] else plan['machines']}")
    response = _core()._handle_fresh_query(user_query, chat_history, date_shortcut, db_range, user_id=user_id,
                                   selection_override={"intent": "manufacturing", "function": first["function"],
                                                       "arguments": arguments})
    if response.get("pending_state"):
        what = and_list([multi_measure.label(m).lower() if not multi_measure.label(m).isupper()
                         else multi_measure.label(m) for m in plan["measures"]])
        who = "the plant" if plan["plant"] else and_list([_core()._machine_name_only(m) for m in plan["machines"]])
        response = dict(response, reply=f"I'll show {what} by shift for {who}. " + (response.get("reply") or ""))
    elif skipped:
        response = dict(response, reply=(response.get("reply") or "") + "\n\n" + _not_per_shift_sentence(skipped))
    return response


def _answer_machines_plan(plan, user_query, chat_history, date_shortcut, db_range, user_id):
    """Several named machines ("OEE and downtime of HMC-2 and VTL-4 last week", "OEE of HMC-2 and VTL-4"): the
    measures the machine comparison shows are answered side by side in one comparison; downtime reasons, alarms
    and setup time - which a comparison cannot show - get one section per machine. Everything waits once for a
    missing period, then runs together (_execute_measure_list)."""
    from llm import multi_measure
    from llm.answer_builder import _COMPARE_METRICS, and_list
    reasons = bool(re.search(r"\breasons?\b|\bcauses?\b|\bwhy\b", user_query or "", re.I))
    compared = [m for m in plan["measures"] if m in _COMPARE_METRICS and not (m == "downtime" and reasons)]
    entries, skipped = [], []
    if compared:
        entries.append({"function": "compare_machine_analytics", "label": "comparison",
                        "arguments": {"machine_ids": list(plan["machines"])}})
    for measure in plan["measures"]:
        if measure in compared:
            continue
        function_name = multi_measure.function_for(measure, False)
        if not function_name:
            skipped.append(measure)
            continue
        extra = dict(multi_measure.EXTRA_ARGUMENTS.get(function_name, {}))
        entries += [{"function": function_name, "arguments": {"machine_id": m, **extra}} for m in plan["machines"]]
    if not entries:
        return None
    if len(entries) > MAX_SHIFT_SECTIONS:
        return _core()._plain_reply(f"That is {len(entries)} separate results. Ask for up to {MAX_SHIFT_SECTIONS} at a time - "
                            "for example fewer machines or fewer measures.")
    first, rest = entries[0], entries[1:]
    arguments = dict(first["arguments"])
    if first.get("label") and rest:
        arguments["_label"] = first["label"]
    if rest:
        arguments["_also_functions"] = rest
    _core()._log_function_selection(first["function"], reason=f"Several machines: {plan['measures']} for {plan['machines']}")
    response = _core()._handle_fresh_query(user_query, chat_history, date_shortcut, db_range, user_id=user_id,
                                   selection_override={"intent": "manufacturing", "function": first["function"],
                                                       "arguments": arguments})
    if response.get("pending_state") and rest:
        what = and_list([multi_measure.label(m).lower() if not multi_measure.label(m).isupper()
                         else multi_measure.label(m) for m in plan["measures"]])
        who = and_list([_core()._machine_name_only(m) for m in plan["machines"]])
        response = dict(response, reply=f"I'll show {what} for {who}. " + (response.get("reply") or ""))
    return response


def _not_per_shift_sentence(measures):
    from llm import multi_measure
    from llm.answer_builder import and_list
    names = and_list([multi_measure.label(m) for m in measures])
    return f"{names} {'is' if len(measures) == 1 else 'are'} not available per shift or plant-wide."


def _not_per_shift_note(measure, arguments):
    """The line that opens the answer for a measure asked shift-wise that FactoryDB only has for a whole period."""
    from llm import multi_measure
    from llm.answer_builder import period_text
    when = period_text(arguments.get("start_date"), arguments.get("end_date")) or "for the asked period"
    return (f"{multi_measure.label(measure)} cannot be shown shift-wise, so this is the total for the whole "
            f"period ({when.replace('on ', '', 1) if when.startswith('on ') else when}).")


def _execute_measure_list(function_name, arguments, user_query, db_range, pre_validated, user_id):
    """Run a pending several-measure request once its period / machine has been supplied."""
    from llm import multi_measure
    # an entry is a function name, or {"function", "arguments"} when the measures share one function and differ by
    # an argument (shift-wise production and downtime: get_shift_analytics with metric=production / downtime)
    also = [a for a in arguments.get("_also_functions") or []
            if (a.get("function") if isinstance(a, dict) else a) in _core().REQUIRED_PARAMS]
    base = {k: v for k, v in arguments.items() if k not in ("_also_functions", "_not_per_shift", "_label")}
    first_note = arguments.get("_not_per_shift")
    measure = (arguments.get("_label") or multi_measure.measure_of(function_name) or base.get("metric")
               or function_name)
    first = _core()._execute_and_respond(function_name, base, multi_measure.narrowed_query(user_query, measure), None,
                                 db_range=db_range, pre_validated=pre_validated, user_id=user_id)
    if first_note:
        first = _with_note(first, _not_per_shift_note(first_note, first.get("arguments") or base))
    waiting = _with_measure_list(first, function_name, also)
    if waiting or not also:
        return waiting or first
    from llm.pipeline_log import run_all

    def run(entry):
        other = entry.get("function") if isinstance(entry, dict) else entry
        extra = dict(entry.get("arguments") or {}) if isinstance(entry, dict) else {}
        other_measure = ((entry.get("label") if isinstance(entry, dict) else None) or multi_measure.measure_of(other)
                         or extra.get("metric") or other)
        other_args = {**_measure_arguments(other, base), **extra}
        response = _core()._execute_and_respond(other, other_args, multi_measure.narrowed_query(user_query, other_measure),
                                        None, db_range=db_range, pre_validated=False, user_id=user_id)
        if isinstance(entry, dict) and entry.get("not_per_shift"):
            response = _with_note(response, _not_per_shift_note(entry["not_per_shift"], other_args))
        progress.part_ready(multi_measure.label(other_measure), user_query, response)
        return other_measure, response
    from llm.pipeline_log import progress
    progress.part_ready(multi_measure.label(measure), user_query, first)
    # the other measures / machines run at the same time (llm/pipeline_log.py: run_all)
    responses = [(measure, first)] + run_all([lambda e=entry: run(e) for entry in also])
    return _combined_measure_response(responses, base)


def _with_note(response, note):
    """The response with ``note`` as its first line (kept above the answer, not in the details section)."""
    if not isinstance(response, dict) or response.get("pending_state"):
        return response
    reply = response.get("reply") or ""
    return dict(response, reply=f"{note}\n\n{reply}" if reply else note,
                summary=f"{note}\n\n{response.get('summary') or reply}")


def _drop_equal_count_notes(responses):
    """When the OEE part count and the production count (same machine, same dates) are equal, the note explaining
    why they can differ is left out of both answers."""
    import re
    from llm.answer_builder import KEEP, part_count_note
    by_fn = {r.get("function_name"): r for _, r in responses if isinstance(r, dict)}
    oee, prod = by_fn.get("calculate_oee"), by_fn.get("get_machine_production_summary")
    if not (oee and prod):
        return responses
    od = (oee.get("raw_data") or {}).get("data") or {}
    pd = (prod.get("raw_data") or {}).get("data") or {}
    a, b = od.get("production_count"), pd.get("total_production")
    same_scope = (od.get("start_date") == pd.get("start_date") and od.get("end_date") == pd.get("end_date")
                  and (not od.get("machine_id") or not pd.get("machine_id") or od["machine_id"] == pd["machine_id"]))
    try:
        equal = a is not None and b is not None and float(a) == float(b)
    except (TypeError, ValueError):
        equal = False
    if not (same_scope and equal):
        return responses
    notes = [part_count_note(od.get("start_date"), od.get("end_date"), kind) for kind in ("daily", "shift")]

    def strip(text):
        if not text:
            return text
        for note in notes:
            text = text.replace(KEEP + note, "").replace(note, "")
        return re.sub(r"\n{3,}", "\n\n", text).strip()

    return [(m, dict(r, reply=strip(r.get("reply")), summary=strip(r.get("summary")))
             if r in (oee, prod) else r) for m, r in responses]


def _combined_measure_response(responses, base):
    """One reply for several measures: each measure's own answer under its name, details kept in the details
    section, and every result with data available to the per-measure tables and exports."""
    from llm import multi_measure
    from llm.answer_builder import DETAILS, split_details
    responses = _drop_equal_count_notes(responses)
    mains, details, calls, recommendations = [], [], [], []
    # the same measure for several machines (shift-wise after a ranking): each part is headed with its machine
    machines = [(r.get("arguments") or {}).get("machine_id") for _, r in responses]
    # parts for different single machines are headed with their machine (a comparison part has none of its own)
    per_machine = len({m for m in machines if m}) > 1
    for measure, response in responses:
        name = multi_measure.label(measure)
        if per_machine and (response.get("arguments") or {}).get("machine_id"):
            name += f" — {_core()._machine_name_only((response.get('arguments') or {})['machine_id'])}"
        main, detail = split_details(response.get("reply") or "")
        mains.append(f"**{name}**\n\n{main.strip()}")
        if detail:
            details.append(f"**{name}**\n\n{detail.strip()}")
        raw = response.get("raw_data")
        if response.get("function_name") and isinstance(raw, dict) and raw.get("data"):
            calls.append({"function": response["function_name"], "arguments": response.get("arguments") or {},
                          "result": raw})
        recommendations += [r for r in response.get("recommendations") or [] if r not in recommendations]
    reply = "\n\n".join(mains)
    if details:
        reply += "\n\n" + DETAILS + "\n\n" + "\n\n".join(details)
    arguments = {k: base[k] for k in _MEASURE_SCOPE_KEYS if base.get(k) is not None}
    arguments["measures"] = [multi_measure.label(m) for m, _ in responses]     # display only (sidebar label)
    if per_machine:
        arguments["machine_names"] = list(dict.fromkeys(_core()._machine_name_only(m) for m in machines if m))   # display only
    return {
        "intent": "manufacturing",
        "reply": reply,
        "needs_params": False,
        "needs_machine": False,
        "needs_dates": False,
        "missing_machine_params": [],
        "pending_state": None,
        "function_name": "multi_analytics_call" if calls else None,
        "raw_data": {"calls": calls} if calls else None,
        "summary": reply,
        "recommendations": recommendations,
        "follow_ups": [],
        "arguments": arguments,
        "error": not calls,
    }
