"""Answer reuse (llm/answer_reuse.py, wired into llm/assistant.py::_execute_and_respond; 23 Nov 2026).

Same meaning (same user + function + resolved arguments) reuses the backend result; same text also reuses the whole
answer; both carry "Calculated at HH:MM". Errors, other users and unauthenticated callers never reuse."""
import pytest

import llm.assistant as a
from llm import answer_reuse

TODAY = "2026-11-23"
DB = {"min_date": "2023-01-12", "max_date": TODAY, "reference_date": TODAY}
PAST = {"machine_id": "_M01", "start_date": "2026-11-22", "end_date": "2026-11-22"}


@pytest.fixture
def pipeline(monkeypatch):
    """_execute_and_respond with a counting backend and a counting answer writer (no database, no LLM)."""
    answer_reuse.clear()
    monkeypatch.delenv("COSMOS_ANSWER_REUSE", raising=False)
    calls = {"backend": 0, "wording": 0, "result": {"status": "success", "data": {"oee": 61.2}}}

    def backend(function_name, args, user_id=None):
        calls["backend"] += 1
        return dict(calls["result"])

    def wording(function_name, arguments, result, user_query="", on_token=None):
        calls["wording"] += 1
        return f"OEE was {result['data']['oee']}% ({user_query})", []

    monkeypatch.setattr(a, "execute_tool", backend)
    monkeypatch.setattr(a, "generate_response", wording)
    monkeypatch.setattr(a, "_enrich_with_display_names", lambda r: r)
    monkeypatch.setattr(a, "_audit_chatbot", lambda *x, **k: None)
    monkeypatch.setattr(a, "_apply_ranking_authorization_scope", lambda f, args, u: args)
    monkeypatch.setattr(a, "ALL_DECLARED_PARAMS", {"calculate_oee": ["machine_id", "start_date", "end_date"],
                                                   "get_current_machine_status": ["machine_ids"]})

    def ask(question, args=PAST, user="u1", function="calculate_oee", on_token=None):
        return a._execute_and_respond(function, dict(args), question, on_token, db_range=DB, pre_validated=True,
                                      user_id=user)
    yield ask, calls
    answer_reuse.clear()


def test_same_text_reuses_the_whole_answer_with_the_calculated_line(pipeline):
    ask, calls = pipeline
    first = ask("What is the OEE of HMC-2 yesterday?")
    tokens = []
    second = ask("what is the oee of hmc-2   yesterday", on_token=tokens.append)
    assert calls["backend"] == 1 and calls["wording"] == 1
    assert "Calculated at" not in first["reply"]
    assert second["reply"].startswith(first["reply"]) and "_Calculated at " in second["reply"]
    assert tokens == [second["reply"]]                       # the chat still receives the text
    assert second["calculated_at"]


def test_same_meaning_reuses_the_result_but_words_the_new_question(pipeline):
    ask, calls = pipeline
    ask("What is the OEE of HMC-2 yesterday?")
    second = ask("HMC-2 OEE for 22 Nov please")
    assert calls["backend"] == 1 and calls["wording"] == 2
    assert "22 Nov please" in second["reply"] and "_Calculated at " in second["reply"]


def test_other_arguments_users_or_no_user_run_the_backend(pipeline):
    ask, calls = pipeline
    ask("q")
    ask("q", args={**PAST, "machine_id": "_M02"})            # another machine
    ask("q", user="u2")                                      # another user
    ask("q", user=None)                                      # internal caller / no signed-in user
    ask("q", user=None)
    assert calls["backend"] == 5


def test_errors_and_no_data_are_never_reused(pipeline):
    ask, calls = pipeline
    calls["result"] = {"status": "error", "message": "DigiFAC unavailable"}
    ask("q"); ask("q")
    calls["result"] = {"status": "no_data", "message": "nothing recorded"}
    ask("q"); ask("q")
    assert calls["backend"] == 4


def test_switch_off(pipeline, monkeypatch):
    ask, calls = pipeline
    monkeypatch.setenv("COSMOS_ANSWER_REUSE", "0")
    ask("q"); ask("q")
    assert calls["backend"] == 2


@pytest.mark.parametrize("args,result,seconds", [
    ({"start_date": "2026-11-01", "end_date": "2026-11-22"}, {"status": "success"}, answer_reuse.PAST_TTL),
    ({"start_date": "2026-11-01", "end_date": TODAY}, {"status": "success"}, answer_reuse.TODAY_TTL),
    ({"machine_ids": ["_M01"]}, {"status": "success"}, answer_reuse.LIVE_TTL),
    ({"start_date": "2026-11-01", "end_date": "2026-11-22"}, {"status": "error", "state": "PARTIAL"},
     answer_reuse.PARTIAL_TTL),
])
def test_how_long_each_kind_of_answer_is_kept(args, result, seconds):
    assert answer_reuse.ttl_seconds(args, result, TODAY) == seconds


def test_entries_expire(pipeline, monkeypatch):
    ask, calls = pipeline
    clock = [1_000_000.0]
    monkeypatch.setattr(answer_reuse.time, "time", lambda: clock[0])
    monkeypatch.setattr(a.time, "time", lambda: clock[0])
    ask("orders", args={"machine_id": "_M01"})               # no period: kept LIVE_TTL
    clock[0] += answer_reuse.LIVE_TTL - 1
    ask("orders", args={"machine_id": "_M01"})
    assert calls["backend"] == 1
    clock[0] += 2                                            # 30 s after it was calculated: read again
    ask("orders", args={"machine_id": "_M01"})
    assert calls["backend"] == 2


def test_current_status_is_never_reused(pipeline):
    """A machine status is a fact about this moment: every question reads it live (decided 1 Dec 2026)."""
    ask, calls = pipeline
    for _ in range(3):
        reply = ask("current status of all machines", args={"machine_ids": ["_M01"]},
                    function="get_current_machine_status")["reply"]
        assert "Calculated at" not in reply
    assert calls["backend"] == 3


def test_partial_results_are_reused_briefly(pipeline):
    ask, calls = pipeline
    calls["result"] = {"status": "error", "state": "PARTIAL", "message": "views missing for 2 days",
                       "data": {"oee": 55.0}}
    ask("q"); second = ask("q")
    assert calls["backend"] == 1 and "_Calculated at " in second["reply"]


def test_the_calculated_line_sits_under_the_main_answer_not_in_the_details():
    from llm.answer_builder import DETAILS, split_details
    response = {"reply": f"OEE was 46.4%.\n\n{DETAILS}\nCoverage: 1 day.", "summary": "OEE was 46.4%."}
    out = answer_reuse.with_calculated_note(response, 1_700_000_000.0)
    main, details = split_details(out["reply"])
    assert "_Calculated at " in main and "Calculated" not in details and details == "Coverage: 1 day."
    assert out["summary"].endswith("._")


def test_a_reused_answer_is_a_copy(pipeline):
    ask, calls = pipeline
    first = ask("q")
    first["raw_data"]["data"]["oee"] = -1                    # the caller changes what it got back
    assert ask("q")["raw_data"]["data"]["oee"] == 61.2
