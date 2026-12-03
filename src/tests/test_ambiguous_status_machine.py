"""An ambiguous machine name for current status ("Status of TC?") asks which machine, and the typed answer is used;
it never widens to every machine (an empty machine means the whole plant for status)."""
import os
from unittest.mock import patch

import pytest

from llm import assistant
from llm.machine_resolver import MachineResolver

_NAMES = ["HMC -2", "TC-28", "TC-31", "TC-24", "VC-9"]


@pytest.fixture
def resolver():
    r = MachineResolver()
    machines = [{"machine_id": f"_D{i:02d}", "machine_name": n} for i, n in enumerate(_NAMES, 1)]
    with patch("llm.machine_resolver.get_all_machines", return_value=machines):
        r.refresh(force=True)
    return r


def _spy():
    calls = []

    def run(fn, args, *a, **k):
        calls.append((fn, dict(args)))
        return {"reply": "(ran)", "function_name": fn, "arguments": args}
    return calls, run


def _status_selection(raw):
    return {"intent": "manufacturing", "function": "get_current_machine_status",
            "arguments": {"machine_id": raw, "machine_ids": None, "states": None}}


def test_ambiguous_status_asks_and_never_runs_the_plant(resolver, monkeypatch):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    calls, run = _spy()
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch.object(assistant, "_execute_and_respond", run), \
            patch.object(assistant, "select_function", return_value=_status_selection("TC")):
        r = assistant.process_query("Status of TC?")
    assert calls == []
    assert "There are 3 machines whose names start with **TC**" in r["reply"]
    assert r["missing_machine_params"] == ["machine_id"] and r["needs_machine"] is True
    assert r["pending_state"]["awaiting_machine"] is True


@pytest.mark.parametrize("answer", ["TC-28", "tc28"])
def test_the_typed_answer_runs_status_for_that_machine(resolver, monkeypatch, answer):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    calls, run = _spy()
    pending = {"function": "get_current_machine_status", "awaiting_machine": True,
               "arguments": {"machine_id": None, "machine_ids": None, "states": None}}
    # every machine lookup (resolver and name mentions) reads this test's machine list, not the global one
    with patch.object(assistant, "get_resolver", return_value=resolver), \
            patch("llm.function_selector.get_resolver", return_value=resolver), \
            patch.object(assistant, "_execute_and_respond", run):
        assistant.process_query(answer, pending_state=pending)
    assert calls and calls[0][0] == "get_current_machine_status"
    assert calls[0][1]["machine_id"] == "_D02"


def test_ambiguous_machine_is_always_asked_for():
    assert assistant._ambiguous_machine_missing("get_current_machine_status", {"machine_id": None}) == ["machine_id"]
    assert assistant._ambiguous_machine_missing("calculate_oee", {"machine_id": None}) == ["machine_id"]


def test_a_new_topic_still_replaces_the_waiting_question():
    pending = {"function": "get_current_machine_status", "awaiting_machine": True, "arguments": {}}
    assert assistant._looks_like_fresh_request("TC-28", pending) is False
    assert assistant._looks_like_fresh_request("OEE of VC-9 yesterday", pending) is True
