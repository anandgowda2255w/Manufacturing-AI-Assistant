"""Questions answered with a choice or in parts: the shift-comparison measure buttons, mixed questions with their
own machine and period per part, and the English-only reply."""
from __future__ import annotations

import logging
import re
from backend.manufacturing_source import ManufacturingSourceUnavailable
from llm.pipeline_log import _pipeline_set
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

# "Compare shift A and shift B for HMC-2 yesterday": two named shifts compared, no measure named
_SHIFT_PAIR = re.compile(r"\bshifts?\s+([A-Za-z0-9]{1,2})\b[\s,]*(?:and|vs\.?|versus|with|or|&)\s+(?:shift\s+)?"
                         r"([A-Za-z0-9]{1,2})\b", re.I)
_SHIFT_COMPARE_WORDS = re.compile(r"\b(compare|comparison|vs\.?|versus|between|difference|better|worse)\b", re.I)
SHIFT_MEASURE_OPTIONS = (("OEE", "oee"), ("Production", "production"), ("Downtime", "downtime"),
                         ("Rejections", "rejection"))


def _shift_measure_choice(user_query, user_id=None):
    """A shift comparison that names no measure asks which one, offered as buttons (OEE, production, downtime,
    rejections), keeping the machine, shifts and period; the chosen measure then runs the shift analysis."""
    q = user_query or ""
    pair = _SHIFT_PAIR.search(q)
    if not pair or not _SHIFT_COMPARE_WORDS.search(q):
        return None
    from llm.conversation_context import _families
    if _families(q):
        return None                                   # a measure is named: the normal flow answers it
    try:
        mentions = _core().extract_machine_mentions(q, allow_fallback_span=False)
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        mentions = []
    if len(mentions) != 1:
        return None
    if user_id is not None and not _core()._is_authorized(user_id, mentions[0]):
        return None                                   # the normal flow reports the denial
    db_range = dict(_core().get_db_date_range())
    db_range["reference_date"] = _core()._application_reference_date()
    arguments = _core()._resolve_dates_from_query(q, {"machine_id": mentions[0]}, db_range)
    first, second = pair.group(1).upper(), pair.group(2).upper()
    when = ""
    if arguments.get("start_date"):
        from llm.date_resolver import _display_date
        start, end = arguments["start_date"], arguments.get("end_date") or arguments["start_date"]
        when = f" on {_display_date(start)}" if start == end else f" from {_display_date(start)} to {_display_date(end)}"
    labels = ", ".join(label for label, _ in SHIFT_MEASURE_OPTIONS[:-1]) + f" or {SHIFT_MEASURE_OPTIONS[-1][0]}"
    reply = (f"Compare shifts {first} and {second} of {_core()._machine_name_only(mentions[0])}{when} by which measure: "
             f"{labels}?")
    _core()._log_function_selection("get_shift_analytics", arguments, reason="Shift comparison without a measure - asking.")
    return {
        "intent": "manufacturing", "reply": reply, "needs_params": True, "needs_machine": False,
        "needs_dates": False, "missing_machine_params": [],
        "pending_state": {"function": "get_shift_analytics", "arguments": arguments, "user_query": q,
                          "choose": {"param": "metric", "options": [list(o) for o in SHIFT_MEASURE_OPTIONS]}},
        "arguments": arguments, "recommendations": [], "follow_ups": [], "error": False,
    }


def _chosen_option(pending_state, user_query):
    """The option value a typed reply names ("OEE", "production"), or None."""
    choose = (pending_state or {}).get("choose") or {}
    text = (user_query or "").strip().casefold()
    for label, value in choose.get("options") or []:
        if text in (str(label).casefold(), str(value).casefold()) or re.search(
                rf"\b{re.escape(str(label).casefold())}\b", text):
            return value
    return None


def _run_chosen_option(pending_state, value, on_token=None, user_id=None):
    """Run the waiting request with the chosen value (or ask for what is still missing)."""
    param = pending_state["choose"]["param"]
    function_name = pending_state["function"]
    arguments = dict(pending_state.get("arguments") or {}, **{param: value})
    label = next((lbl for lbl, val in pending_state["choose"]["options"] if val == value), value)
    question = f"{pending_state.get('user_query') or ''} ({label})".strip()
    missing_dates = _core().get_missing_date_params(function_name, arguments)
    if missing_dates:
        response = _core()._needs_params_response(function_name, arguments, [], missing_dates)
        response["pending_state"]["user_query"] = question
        return response
    return _core()._execute_and_respond(function_name, arguments, question, on_token, user_id=user_id)


def _mixed_plan(user_query, force=False):
    """The parts of a question that asks for several analyses, or the same analysis for different machines or
    periods (llm/mixed_questions.py), or None. ``force``: split even a shared-scope list of measures."""
    from llm import mixed_questions
    from llm.function_selector import _has_plant_scope
    if len(mixed_questions.split_parts(user_query)) < 2 or mixed_questions.states_only(user_query):
        return None                      # one part (or none): nothing to plan, and no data source is touched
    try:
        db_range = dict(_core().get_db_date_range())
        db_range["reference_date"] = _core()._application_reference_date()
        resolver = _core().get_resolver()
        return mixed_questions.plan(
            user_query,
            mentions=lambda text: _core().extract_machine_mentions(text, allow_fallback_span=False),
            dates=lambda text: _core()._resolve_dates_from_query(text, {}, db_range),
            family_of=lambda text: (resolver.family_in_text(text) or (None,))[0],
            plant_scope=_has_plant_scope, force=force)
    except ManufacturingSourceUnavailable:
        raise
    except Exception:
        logging.getLogger(__name__).exception("mixed question planning failed")
        return None


_CAPABILITY_LABEL = {"status": "Machine status", "alarm": "Alarms", "oee": "OEE", "downtime": "Downtime",
                     "production": "Production", "rejection": "Rejections", "setup": "Setup time",
                     "partwise": "Part-wise OEE", "operatorwise": "Operator-wise OEE",
                     "workorder": "Work order production", "orderprogress": "Production order progress",
                     "statushistory": "Status history", "coverage": "Data coverage"}


_LABEL_KIND = ((re.compile(r"\btrends?\b|\bover\s+time\b", re.I), " trend"),
               (re.compile(r"\bshift[\s-]*wise\b|\b(?:by|per|each)\s+shifts?\b", re.I), " by shift"),
               (re.compile(r"\b(?:top|bottom|highest|lowest|best|worst|rank\w*|most|least)\b", re.I), " ranking"),
               (re.compile(r"\bwhy\b|\breasons?\s+for\b|\binvestigat\w*\b", re.I), ": why"))


def _part_label(part):
    base = _CAPABILITY_LABEL.get(part.capability or "") or " and ".join(
        _CAPABILITY_LABEL.get(c, c.title()) for c in (part.capability or "Analysis").split("+"))
    kind = next((suffix for rx, suffix in _LABEL_KIND if rx.search(getattr(part, "text", "") or "")), "")
    return base + kind


def _answer_mixed(parts, user_id=None, chat_history=None):
    """Each part answered by the normal pipeline as a question of its own, combined into one reply with a heading
    per part (and a table/export section per part that returned data).

    Parts still missing something (a machine, a period) are asked one at a time: the first keeps its picker now,
    the others wait in ``pending_state["queued_parts"]`` and each gets its own picker once the one before it has
    run (continue_queued_parts). Every part sees the conversation so far, so "among them" and "the same date" in
    a part mean what they mean in the whole question."""
    from llm.mixed_questions import MAX_PARTS, TooManyParts
    from llm.pipeline_log import run_all
    if isinstance(parts, TooManyParts):
        return _core()._plain_reply(
            f"That question asks for {parts.count} different things. I answer up to {MAX_PARTS} at once - please "
            f"split it into two questions so that no part is left out.")
    responses, waiting, queued = [], None, []
    asked = [(part.question(_core()._machine_name_only), _part_label(part)) for part in parts]

    from llm.pipeline_log import progress

    def ask(question, label):
        _pipeline_set(context_note=f"mixed question part: {question!r}")
        with progress.part(label):
            response = _core().process_query(question, chat_history=chat_history, user_id=user_id)
        if not response.get("pending_state"):
            progress.part_ready(label, question, response)      # shown at once, before the slower parts finish
        return response
    progress.say(f"Answering {len(asked)} parts…")
    # the parts are independent: they run at the same time, the wait is about the slowest part (llm/pipeline_log.py: run_all)
    answers = run_all([lambda q=question, lb=label: ask(q, lb) for question, label in asked])
    for (question, label), response in zip(asked, answers):
        if response.get("pending_state"):
            if waiting is None:
                # the first part still missing something (a period, a machine) keeps its own picker; the other
                # parts are answered now and this one runs as soon as the user picks
                waiting = dict(response, pending_state=dict(response["pending_state"], user_query=question))
                response = dict(response, pending_state=None,
                                reply="Not answered yet: " + (response.get("reply") or "choose below."))
            else:
                # asked separately, with its own picker, after the part above
                # its first run is kept, so it is not routed a second time when its turn comes
                queued.append({"question": question, "label": label, "stored": _storable(response)})
                response = dict(response, pending_state=None,
                                reply=f"Not answered yet: \"{question}\" is asked next, after the part above.")
        responses.append((label, response))
    if waiting is not None and queued:
        waiting["pending_state"]["queued_parts"] = queued
    combined = _core()._combined_measure_response(responses, {})
    combined["arguments"]["parts"] = [p.question(_core()._machine_name_only) for p in parts]     # display only
    if waiting is not None:
        # answers so far plus the picker for the waiting part (the app shows both)
        combined.update(needs_params=True, needs_machine=waiting.get("needs_machine", False),
                        needs_dates=waiting.get("needs_dates", False),
                        missing_machine_params=waiting.get("missing_machine_params") or [],
                        pending_state=waiting["pending_state"], error=False)
    return combined


def continue_queued_parts(result, pending_state, user_id=None):
    """After a waiting part of a mixed question has run, the next queued part is asked (or answered, when it needs
    nothing more) as a question of its own. Its response is returned in ``result["follow_on"]``; the last one
    carries the picker and the rest of the queue. A result still waiting on its own part keeps the queue.

    A queued part was already routed when the question was first asked: that selection is reused, not routed again
    (each routing is a large model call). A part that was missing only its period takes the period just chosen for
    the part before it, so the same period is never asked twice."""
    queued = list((pending_state or {}).get("queued_parts") or [])
    if not queued or not isinstance(result, dict):
        return result
    if result.get("pending_state"):
        # the same part still needs something (e.g. a period after the machine): the queue waits with it
        return dict(result, pending_state=dict(result["pending_state"], queued_parts=queued))
    period = {k: v for k, v in (result.get("arguments") or {}).items() if k in ("start_date", "end_date") and v}
    follow_on = []
    while queued:
        part = queued.pop(0)
        question, label = part["question"], part.get("label") or "Next part"
        _pipeline_set(context_note=f"mixed question queued part: {question!r}")
        response = _rerun_stored_part(part, period, user_id) or _core().process_query(question, user_id=user_id)
        reply = f"**{label}** (\"{question}\")\n\n{response.get('reply') or ''}"
        if response.get("pending_state"):
            pending = dict(response["pending_state"], user_query=question)
            if queued:
                pending["queued_parts"] = queued
            follow_on.append(dict(response, pending_state=pending, reply=reply))
            break
        follow_on.append(dict(response, reply=reply))
    return dict(result, follow_on=follow_on)


_PICKER_KINDS = ("choose", "selection_required", "multi_machine_choice", "awaiting_machine")


def _storable(response):
    """What a queued part's first run left: its selection and picker, nothing else (kept in the session)."""
    pending = response.get("pending_state") or {}
    if not pending.get("function"):
        return None
    return {k: response.get(k) for k in ("reply", "needs_params", "needs_machine", "needs_dates",
                                         "missing_machine_params", "pending_state", "arguments", "intent")}


def _rerun_stored_part(part, period, user_id):
    """The queued part's response from its stored first run, or None to ask it as a new question.

    Missing only its period, with a period just chosen: run with that period. Still missing it otherwise: the
    same picker again. Any other picker (a machine, a measure): None, the usual flow."""
    stored = part.get("stored") or {}
    pending = stored.get("pending_state") or {}
    if not pending.get("function") or any(pending.get(k) for k in _PICKER_KINDS) or stored.get("needs_machine")             or not stored.get("needs_dates"):
        return None
    if len(period) == 2:
        arguments = dict(pending.get("arguments") or {}, **period)
        return _core()._execute_and_respond(pending["function"], arguments, part["question"], None, user_id=user_id)
    return dict(stored, pending_state=dict(pending))


MULTI_ANALYTICS_REPLY = ("I can answer several analyses in one question - name each one, with its machine and "
                         "period if they differ. For example: \"OEE of HMC-2 yesterday, downtime of VC-9 last week "
                         "and current status of TC-28\".")

ENGLISH_ONLY_REPLY = ("I currently only understand English queries. Please ask your question in English - for "
                      "example, \"What was the OEE of HMC-2 yesterday?\"")


def _is_non_english(text):
    """True when the question is not written in English: mainly a non-Latin script (Japanese, Hindi, Kannada, ...;
    machine names, numbers and dates are Latin/ASCII), or another Latin-script language (German, French, Spanish,
    Italian, Portuguese, Dutch) recognised by its common words."""
    import unicodedata
    letters = [ch for ch in str(text or "") if ch.isalpha()]
    if not letters:
        return False
    other = sum(1 for ch in letters if not unicodedata.name(ch, "").startswith("LATIN"))
    if other / len(letters) >= 0.3:
        return True
    return _is_other_latin_language(text)


# Common words of other Latin-script languages that are not English words ("die", "was", "per", "con" are left out
# because English uses them too), and English words of the same kind. A question with at least two of the first and
# fewer of the second is written in another language.
_OTHER_LANGUAGE_WORDS = frozenset("""
der das und ist nicht wie wieviel viele von für mit ich auf wurde wurden gestern heute maschine maschinen welche
welcher zeige zeig bitte eine einer einen den dem des im vom zum gib wie hoch letzte letzten woche monat stillstand
le la les est des une pour avec que quel quelle quels hier aujourd combien montre montrez semaine dernier dernière du
au aux arrêt production? el los las qué cuál cuáles cuánto cuántas para ayer hoy máquina máquinas del por una muestra
semana pasada última producción tiempo parada il gli della delle che quale ieri oggi macchina macchine mostra
settimana scorsa fermo os da do qual ontem hoje mostre semana passada het een van en gisteren vandaag welke toon
vorige week machines? stilstand
""".replace("?", "").split())
_ENGLISH_WORDS = frozenset("""
the of what is was were for and how which show me give tell yesterday today last this week month year machine
machines did does do why when where who were are please list compare between from to on in at by with all plant
""".split())


def _is_other_latin_language(text):
    words = re.findall(r"[^\W\d_]+", str(text or "").lower())
    foreign = sum(1 for w in words if w in _OTHER_LANGUAGE_WORDS)
    english = sum(1 for w in words if w in _ENGLISH_WORDS)
    accented = bool(re.search(r"[äöüßéèêàâçñõãíóúùì]", str(text or "").lower()))
    return foreign + (1 if accented else 0) >= 2 and foreign > english
