"""Reuse of recent answers for repeated questions (23 Nov 2026).

The slow part of an answer is the backend (FactoryDB reads: 1 s to several minutes); the same question is often asked
twice (re-asked, re-worded, a second tab). Two levels, both checked in llm/assistant.py::_execute_and_respond AFTER
routing, date resolution, validation and machine authorization, immediately before the backend call:

* A - same meaning: same user, same function, same resolved arguments (machines, dates, metric, states, ...).
      The backend RESULT is reused; the answer is still written for the new wording.
* B - same text: level A plus the same question text (case, spaces and punctuation ignored). The whole RESPONSE
      (answer, chart data, recommendations) is reused.

How long an entry is reused (product decision 2026-11-23):
* period ending before today ........ 20 min
* period including today ............ 2 min
* no period (production orders) ..... 30 s
* partial result (views/data missing) 2 min  (missing daily views may be created meanwhile)

Never reused: the current machine status (always read live: a status is a fact about this moment, decided
1 Dec 2026), errors, "no data", clarifications, anything without an authenticated user (internal callers and
tests always run the backend), and anything for another user - the key starts with the user ID, and authorization
runs before the lookup, so a removed permission applies to the very next question.
Kept in this process's memory only (max 500 entries, oldest dropped first); nothing is written to any database.
Switched off with MFGAI_ANSWER_REUSE=0.
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import date, datetime
from typing import Any, Optional, Tuple

PAST_TTL = 20 * 60
TODAY_TTL = 2 * 60
LIVE_TTL = 30
PARTIAL_TTL = 2 * 60
MAX_ENTRIES = 500

_lock = threading.Lock()
_results: "OrderedDict[tuple, tuple]" = OrderedDict()      # key -> (stored_at, expires_at, result)
_responses: "OrderedDict[tuple, tuple]" = OrderedDict()    # key + text -> (stored_at, expires_at, response)


def enabled(user_id) -> bool:
    return bool(user_id) and os.environ.get("MFGAI_ANSWER_REUSE", "1").strip().lower() not in ("0", "false", "no", "off")


# answers about this moment: read from FactoryDB every time, never from this cache
NEVER_REUSED = frozenset({"get_current_machine_status"})


def meaning_key(user_id, function_name: str, arguments: dict) -> Optional[tuple]:
    """(user, function, resolved arguments) - None when the arguments cannot be written down exactly, or when the
    function's answer is never reused (NEVER_REUSED)."""
    if function_name in NEVER_REUSED:
        return None
    try:
        args = json.dumps(arguments or {}, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return None
    return (str(user_id), function_name, args)


def normalized_text(question: str) -> str:
    text = re.sub(r"[^\w\s-]", " ", str(question or "").casefold())
    return re.sub(r"\s+", " ", text).strip()


def _as_date(value) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def is_partial(result: dict) -> bool:
    return str((result or {}).get("state") or "").upper() == "PARTIAL"


def reusable_result(result: Any) -> bool:
    """Success results and partial results (which still carry verified values); never errors or no-data."""
    if not isinstance(result, dict):
        return False
    if str(result.get("state") or "").upper() == "NO_DATA" or result.get("status") == "no_data":
        return False
    return result.get("status") != "error" or is_partial(result)


def ttl_seconds(arguments: dict, result: dict, today) -> int:
    today = _as_date(today) if today is not None else None
    if is_partial(result):
        return PARTIAL_TTL
    args = arguments or {}
    end = _as_date(args.get("end_date") or args.get("date"))
    if end is None:
        return LIVE_TTL
    if today is None or end >= today:
        return TODAY_TTL
    return PAST_TTL


def _get(store: OrderedDict, key) -> Optional[tuple]:
    now = time.time()
    with _lock:
        hit = store.get(key)
        if hit is None:
            return None
        if now > hit[1]:
            del store[key]
            return None
        store.move_to_end(key)
        return hit


def _put(store: OrderedDict, key, value, ttl: int) -> None:
    try:
        value = copy.deepcopy(value)
    except Exception:
        return                                         # cannot be copied safely: not kept
    now = time.time()
    with _lock:
        store[key] = (now, now + ttl, value)
        store.move_to_end(key)
        while len(store) > MAX_ENTRIES:
            store.popitem(last=False)


def get_result(key) -> Optional[Tuple[float, dict]]:
    """(calculated_at, a copy of the backend result) or None."""
    hit = _get(_results, key) if key else None
    return (hit[0], copy.deepcopy(hit[2])) if hit else None


def put_result(key, result: dict, ttl: int) -> None:
    if key and reusable_result(result):
        _put(_results, key, result, ttl)


def get_response(key, question: str) -> Optional[Tuple[float, dict]]:
    hit = _get(_responses, key + (normalized_text(question),)) if key else None
    return (hit[0], copy.deepcopy(hit[2])) if hit else None


def put_response(key, question: str, response: dict, calculated_at: float, ttl: int) -> None:
    """Kept with the time its backend result was calculated (a level-A reuse keeps the original time)."""
    if not key or not isinstance(response, dict) or response.get("pending_state") or response.get("needs_params"):
        return
    if response.get("error") and not is_partial(response.get("raw_data") or {}):
        return
    remaining = int(calculated_at + ttl - time.time())
    if remaining <= 0:
        return
    full_key = key + (normalized_text(question),)
    try:
        value = copy.deepcopy(response)
    except Exception:
        return
    with _lock:
        _responses[full_key] = (calculated_at, calculated_at + ttl, value)
        _responses.move_to_end(full_key)
        while len(_responses) > MAX_ENTRIES:
            _responses.popitem(last=False)


def calculated_note(calculated_at: float) -> str:
    return f"_Calculated at {datetime.fromtimestamp(calculated_at):%H:%M}._"


def with_calculated_note(response: dict, calculated_at: float) -> dict:
    """The response with one short line under the answer saying when its numbers were calculated."""
    if not isinstance(response, dict):
        return response
    from llm.answer_builder import DETAILS
    note = calculated_note(calculated_at)
    out = dict(response)
    for field in ("reply", "summary"):
        text = out.get(field)
        if isinstance(text, str) and text and note not in text:
            if DETAILS in text:
                # under the main answer, not inside the collapsed "Details and data coverage" section
                main, details = text.split(DETAILS, 1)
                out[field] = f"{main.rstrip()}\n\n{note}\n\n{DETAILS}{details}"
            else:
                out[field] = f"{text}\n\n{note}"
    out["calculated_at"] = datetime.fromtimestamp(calculated_at).isoformat(timespec="seconds")
    return out


def describe(calculated_at: float) -> str:
    """For the [TIMING] log: 'reused (calculated 10:12, 3 min ago)'."""
    minutes = int((time.time() - calculated_at) // 60)
    ago = "just now" if minutes < 1 else f"{minutes} min ago"
    return f"reused (calculated {datetime.fromtimestamp(calculated_at):%H:%M}, {ago})"


def clear() -> None:
    with _lock:
        _results.clear()
        _responses.clear()
