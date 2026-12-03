"""Mixed questions: each part keeps its own capability, machine and period; a part that names no machine or period
takes it from the other parts; current status never borrows a period; a plain list of measures for one shared
scope is left to the existing measure list."""
import re
from unittest.mock import patch

import pytest

from llm import assistant, mixed_questions as mq

_MACHINES = {"hmc-2": "_DIGIFAC00001D01M13", "hmc2": "_DIGIFAC00001D01M13", "tc-28": "_DIGIFAC00001D01M16", "vc19": "_DIGIFAC00001D01M18", "vc-19": "_DIGIFAC00001D01M18"}
_DATES = {"on 2026-05-12": ("2026-05-12", "2026-05-12"), "yesterday": ("2026-05-16", "2026-05-16"),
          "last week": ("2026-05-04", "2026-05-10")}


def _mentions(text):
    return [mid for key, mid in _MACHINES.items() if re.search(rf"\b{re.escape(key)}\b", text, re.I)][:1] or []


def _dates(text):
    for key, (s, e) in _DATES.items():
        if key in text.lower():
            return {"start_date": s, "end_date": e}
    return {}


def _plan(q):
    return mq.plan(q, mentions=_mentions, dates=_dates, family_of=lambda t: None, plant_scope=lambda t: False)


@pytest.mark.parametrize("question,parts", [
    ("OEE of HMC-2 on 2026-05-12 and current status of TC-28?",
     ["OEE of HMC-2 on 2026-05-12", "current status of TC-28"]),
    ("hmc-2 oee and downtime of vc19 of yesterday", ["hmc-2 oee", "downtime of vc19 of yesterday"]),
    ("OEE of HMC-2 last week, alarms of TC-28 yesterday", ["OEE of HMC-2 last week", "alarms of TC-28 yesterday"]),
    ("status of HMC-2 and TC-28 last week", ["status of HMC-2 and TC-28 last week"]),
    ("OEE of HMC-2 between 2026-05-01 and 2026-05-05", ["OEE of HMC-2 between 2026-05-01 and 2026-05-05"]),
])
def test_questions_split_into_parts_that_each_name_an_analysis(question, parts):
    assert mq.split_parts(question) == parts


def test_each_part_keeps_its_own_machine_and_period():
    p = _plan("OEE of HMC-2 on 2026-05-12 and current status of TC-28?")
    assert [(x.capability, x.machines, x.start) for x in p] == [("oee", ["_DIGIFAC00001D01M13"], "2026-05-12"),
                                                                 ("status", ["_DIGIFAC00001D01M16"], None)]


def test_a_period_written_once_applies_to_the_parts_without_one():
    p = _plan("hmc-2 oee and downtime of vc19 of yesterday")
    assert p[0].start == "2026-05-16" and p[0].borrowed == ["period"]
    assert p[0].question(lambda m: m) == "hmc-2 oee on 2026-05-16"


def test_current_status_never_borrows_a_period():
    p = _plan("OEE of HMC-2 yesterday and status of TC-28")
    assert p[1].capability == "status" and p[1].start is None


def test_a_part_without_a_machine_borrows_the_nearest_one():
    p = _plan("OEE of HMC-2 yesterday and downtime last week")
    assert p[1].machines == ["_DIGIFAC00001D01M13"] and "machine" in p[1].borrowed


@pytest.mark.parametrize("question", ["production and downtime of HMC-2 last week",
                                      "OEE of HMC-2 yesterday", "compare HMC-2 and TC-28 yesterday"])
def test_one_shared_scope_or_one_part_is_not_mixed(question):
    assert _plan(question) is None


def test_up_to_six_parts_are_split_and_more_are_reported():
    q = " and ".join(f"OEE of HMC-2 {d}" for d in ("yesterday", "last week", "on 2026-05-12", "today", "in May"))
    assert len(_plan(q)) == 3          # this fake knows no period for "today" / "in May": they repeat a part, merged
    q7 = " and ".join(f"{m} of HMC-2 yesterday" for m in ("OEE", "downtime", "production", "rejections",
                                                           "setup time", "alarm history", "status history"))
    assert isinstance(_plan(q7), mq.TooManyParts)


def test_parts_are_answered_separately_and_combined(monkeypatch):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    asked = []

    def fake(question, **kw):
        asked.append(question)
        fn = "calculate_oee" if "OEE" in question else "get_current_machine_status"
        return {"reply": f"answer to {question}", "function_name": fn, "arguments": {"machine_id": "_DIGIFAC00001D01M13"},
                "raw_data": {"status": "success", "data": {"x": 1}}, "recommendations": []}
    parts = _plan("OEE of HMC-2 on 2026-05-12 and current status of TC-28?")
    with patch.object(assistant, "process_query", side_effect=fake), \
            patch.object(assistant, "_machine_name_only", side_effect=lambda m: m):
        r = assistant._answer_mixed(parts)
    assert sorted(asked) == ["OEE of HMC-2 on 2026-05-12", "current status of TC-28"]      # parts run in parallel
    assert r["function_name"] == "multi_analytics_call" and len(r["raw_data"]["calls"]) == 2
    assert "**OEE" in r["reply"] and "**Machine status" in r["reply"]


def test_a_part_that_needs_more_is_reported_and_the_rest_answered(monkeypatch):
    def fake(question, **kw):
        if "status" in question:
            return {"reply": "Which machine?", "pending_state": {"function": "x"}, "arguments": {}}
        return {"reply": "OEE answer", "function_name": "calculate_oee", "arguments": {"machine_id": "_DIGIFAC00001D01M13"},
                "raw_data": {"status": "success", "data": {"x": 1}}, "recommendations": []}
    parts = _plan("OEE of HMC-2 on 2026-05-12 and current status of TC-28?")
    with patch.object(assistant, "process_query", side_effect=fake), \
            patch.object(assistant, "_machine_name_only", side_effect=lambda m: m):
        r = assistant._answer_mixed(parts)
    # the waiting part keeps its own picker; the answered part is shown now
    assert r["needs_params"] is True and r["error"] is False and "OEE answer" in r["reply"]
    assert r["pending_state"] == {"function": "x", "user_query": "current status of TC-28"}
    assert "Not answered yet: Which machine?" in r["reply"]
    assert len(r["raw_data"]["calls"]) == 1


def test_only_the_first_waiting_part_gets_the_picker_now_and_the_next_is_queued(monkeypatch):
    def fake(question, **kw):
        return {"reply": "Which reporting period?", "pending_state": {"function": question[:3]}, "arguments": {},
                "needs_dates": True}
    parts = _plan("OEE of HMC-2 on 2026-05-12 and current status of TC-28?")
    parts[0].start = parts[0].end = None
    with patch.object(assistant, "process_query", side_effect=fake),             patch.object(assistant, "_machine_name_only", side_effect=lambda m: m):
        r = assistant._answer_mixed(parts)
    assert r["pending_state"]["function"] == "OEE" and r["needs_dates"] is True and r["error"] is False
    assert '"current status of TC-28" is asked next' in r["reply"]
    assert [{k: p[k] for k in ("question", "label")} for p in r["pending_state"]["queued_parts"]] == [
        {"question": "current status of TC-28", "label": "Machine status"}]
