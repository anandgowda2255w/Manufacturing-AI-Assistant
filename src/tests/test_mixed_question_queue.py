"""Mixed questions whose parts each miss something (review 20 Nov 2026: "What is the operator wise oee for yesterday
and partwise oee for 18-11-2026" asked for the machine twice but ran only the first part). Every waiting part is
asked on its own, one after the other, and a choice made for one part is never applied to another."""
from unittest.mock import patch

from llm import assistant
from llm.question_choices import continue_queued_parts

Q1 = "operator wise oee for yesterday"
Q2 = "partwise oee for 18-11-2026"
Q3 = "downtime for 17-11-2026"


def _waiting(question):
    return {"reply": "Which machine would you like to analyze?", "needs_params": True, "needs_machine": True,
            "pending_state": {"function": "get_operator_wise_oee" if "operator" in question else
                              "get_part_wise_oee" if "partwise" in question else "get_machine_downtime",
                              "arguments": {}}, "arguments": {}}


def _answered(fn, machine="M02"):
    return {"reply": f"{fn} answer", "function_name": fn, "arguments": {"machine_id": machine},
            "raw_data": {"status": "success", "data": {"x": 1}}, "recommendations": [], "pending_state": None}


class _Part:
    def __init__(self, question, capability="oee"):
        self._q, self.capability = question, capability

    def question(self, _name):
        return self._q


def test_every_waiting_part_is_queued_not_dropped():
    with patch.object(assistant, "process_query", side_effect=lambda q, **kw: _waiting(q)):
        r = assistant._answer_mixed([_Part(Q1), _Part(Q2), _Part(Q3, "downtime")])
    pending = r["pending_state"]
    assert pending["user_query"] == Q1 and pending["function"] == "get_operator_wise_oee"
    assert [{k: p[k] for k in ("question", "label")} for p in pending["queued_parts"]] == [
        {"question": Q2, "label": "OEE"}, {"question": Q3, "label": "Downtime"}]
    assert "Ask this part on its own" not in r["reply"]
    assert f'"{Q2}" is asked next' in r["reply"] and f'"{Q3}" is asked next' in r["reply"]


def test_after_the_first_part_runs_the_next_part_gets_its_own_picker():
    pending = {"function": "get_operator_wise_oee", "arguments": {"machine_id": "M02"}, "user_query": Q1,
               "queued_parts": [{"question": Q2, "label": "OEE"}, {"question": Q3, "label": "Downtime"}]}
    asked = []

    def fake(q, **kw):
        asked.append(q)
        return _waiting(q)
    with patch.object(assistant, "process_query", side_effect=fake):
        r = continue_queued_parts(_answered("get_operator_wise_oee"), pending, user_id="u1")
    # the next part is asked as a question of its own - the machine picked for part 1 is NOT passed on
    assert asked == [Q2]
    assert r["function_name"] == "get_operator_wise_oee" and r["reply"] == "get_operator_wise_oee answer"
    (nxt,) = r["follow_on"]
    assert nxt["pending_state"]["function"] == "get_part_wise_oee"
    assert "machine_id" not in nxt["pending_state"]["arguments"]
    assert nxt["pending_state"]["user_query"] == Q2
    assert nxt["pending_state"]["queued_parts"] == [{"question": Q3, "label": "Downtime"}]
    assert nxt["reply"].startswith(f'**OEE** ("{Q2}")') and "Which machine" in nxt["reply"]


def test_the_last_queued_part_has_no_queue_left():
    pending = {"function": "get_operator_wise_oee", "queued_parts": [{"question": Q2, "label": "OEE"}]}
    with patch.object(assistant, "process_query", side_effect=lambda q, **kw: _waiting(q)):
        r = continue_queued_parts(_answered("get_operator_wise_oee"), pending, user_id="u1")
    assert "queued_parts" not in r["follow_on"][0]["pending_state"]


def test_a_queued_part_that_needs_nothing_more_is_answered_and_the_next_one_asked():
    pending = {"function": "get_operator_wise_oee",
               "queued_parts": [{"question": Q2, "label": "OEE"}, {"question": Q3, "label": "Downtime"}]}

    def fake(q, **kw):
        return _answered("get_part_wise_oee") if q == Q2 else _waiting(q)
    with patch.object(assistant, "process_query", side_effect=fake):
        r = continue_queued_parts(_answered("get_operator_wise_oee"), pending, user_id="u1")
    answered, waiting = r["follow_on"]
    assert answered["function_name"] == "get_part_wise_oee" and not answered.get("pending_state")
    assert waiting["pending_state"]["function"] == "get_machine_downtime"


def test_a_part_still_waiting_on_its_own_input_keeps_the_queue():
    # e.g. the machine was picked but the period is still missing: the same part asks again, the queue waits
    pending = {"function": "get_operator_wise_oee", "queued_parts": [{"question": Q2, "label": "OEE"}]}
    still = {"reply": "Which period?", "pending_state": {"function": "get_operator_wise_oee", "arguments": {}}}
    with patch.object(assistant, "process_query", side_effect=AssertionError("must not ask the next part yet")):
        r = continue_queued_parts(still, pending, user_id="u1")
    assert r["pending_state"]["queued_parts"] == [{"question": Q2, "label": "OEE"}] and "follow_on" not in r


def test_no_queue_leaves_the_result_unchanged():
    result = _answered("calculate_oee")
    assert continue_queued_parts(result, {"function": "calculate_oee"}, user_id="u1") is result
    assert continue_queued_parts(result, None, user_id="u1") is result


def test_run_analysis_entry_point_asks_the_next_part():
    pending = {"function": "get_operator_wise_oee", "queued_parts": [{"question": Q2, "label": "OEE"}]}
    with patch.object(assistant, "_execute_and_respond", return_value=_answered("get_operator_wise_oee")), \
            patch.object(assistant, "process_query", side_effect=lambda q, **kw: _waiting(q)):
        r = assistant.execute_and_respond_for_user("get_operator_wise_oee", {"machine_id": "M02"}, "u1",
                                                   user_query=Q1, pending_state=pending)
    assert r["follow_on"][0]["pending_state"]["function"] == "get_part_wise_oee"


def test_typed_answer_continues_the_queue_but_an_unrelated_question_does_not():
    pending = {"function": "get_operator_wise_oee", "queued_parts": [{"question": Q2, "label": "OEE"}]}
    with patch.object(assistant, "_process_query_for_user", return_value=_answered("get_operator_wise_oee")), \
            patch.object(assistant, "process_query", side_effect=lambda q, **kw: _waiting(q)):
        r = assistant.process_query_for_user("STAR-02", "u1", pending_state=pending)
    assert r["follow_on"][0]["pending_state"]["function"] == "get_part_wise_oee"
    with patch.object(assistant, "_process_query_for_user", return_value=_answered("calculate_oee")), \
            patch.object(assistant, "process_query", side_effect=AssertionError("unrelated: no queued part")):
        r = assistant.process_query_for_user("OEE of HMC-2 today", "u1", pending_state=pending)
    assert "follow_on" not in r


def test_app_shows_the_next_parts_picker_after_run_analysis(monkeypatch):
    """Screen flow: Run Analysis answers part 1, then part 2 appears with its own (empty) machine picker."""
    from tests.test_input_lock import _sign_in
    seen = {}

    def fake_execute(function_name, arguments, user_id, user_query="", on_token=None, pending_state=None):
        seen["pending_state"] = pending_state
        nxt = dict(_waiting(Q2), reply=f'**OEE** ("{Q2}")\n\nWhich machine would you like to analyze?',
                   pending_state={"function": "get_part_wise_oee", "arguments": {}, "user_query": Q2})
        return {"reply": "Operator-wise OEE answer", "function_name": function_name, "arguments": arguments,
                "follow_on": [nxt]}

    at = _sign_in(monkeypatch)
    monkeypatch.setattr(assistant, "execute_and_respond_for_user", fake_execute)
    picker = {"function": "get_operator_wise_oee", "user_query": Q1,
              "arguments": {"machine_id": "_DIGIFAC00001D01M13", "start_date": "2026-11-19", "end_date": "2026-11-19"},
              "queued_parts": [{"question": Q2, "label": "OEE"}]}
    at.session_state["pending_state"] = picker
    at.run()
    next(b for b in at.button if b.label == "Run Analysis").click().run()
    assert not at.exception, list(at.exception)
    assert seen["pending_state"]["queued_parts"] == [{"question": Q2, "label": "OEE"}]
    contents = [m["content"] for m in at.session_state["messages"]]
    assert contents[-2] == "Operator-wise OEE answer" and contents[-1].startswith(f'**OEE** ("{Q2}")')
    # the second part waits with its own picker - nothing from part 1 (machine, period) carried over
    assert at.session_state["pending_state"] == {"function": "get_part_wise_oee", "arguments": {}, "user_query": Q2}
