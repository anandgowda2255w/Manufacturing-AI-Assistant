"""Follow-ups that refer back to several machines, and questions split into parts (review of 1 Dec 2026).

Conversation: status of all machines -> OEE of CY-52 -> downtime of NOVA-02 "for the same date" -> "among them which
machines had highest oee and lowest downtime". "Them" is CY-52 and NOVA-02, not all 37 machines; "lowest downtime" is
ascending; both parts keep the conversation's machines; a period chosen for one part is not asked again; cancelling
removes only what was waiting."""
import llm.assistant as assistant
import llm.question_choices as question_choices
from dashboard.chat_context import drop_waiting_prompts
from llm.claim_guard import unsupported_claims
from llm.conversation_context import contextual_scope, ranking_followup, referenced_machines
from llm.function_selector import ranking_order_from_words
from llm.mixed_questions import plan

CY52, NOVA02 = "_FACTORY00001D01M41", "_FACTORY00001D01M02"
FLEET = [f"_FACTORY00001D01M{i:02d}" for i in range(1, 38)]


def _answer(function_name, **arguments):
    return {"role": "assistant", "content": "...", "result": {"function_name": function_name, "arguments": arguments}}


def _history():
    return [
        {"role": "user", "content": "current status of all machines"},
        _answer("get_current_machine_status", machine_ids=FLEET, all_authorized_machines=True),
        {"role": "user", "content": "what is the oee of cy-52 from yesterday to today"},
        _answer("calculate_oee", machine_id=CY52, start_date="2026-11-30", end_date="2026-12-01"),
        {"role": "user", "content": "what is the downtime of nova-02 for the same date"},
        _answer("get_machine_downtime", machine_id=NOVA02, start_date="2026-11-30", end_date="2026-12-01"),
    ]


def _ranking(**arguments):
    return {"intent": "manufacturing", "function": "rank_machines_by_metric",
            "arguments": dict({"metric": "oee", "order": "desc", "machine_ids": None}, **arguments)}


# ---- which machines "them" means ----

def test_them_means_every_machine_discussed_one_at_a_time_since_the_last_set():
    assert referenced_machines(_history()) == [CY52, NOVA02]


def test_a_singular_reference_means_only_the_last_machine():
    assert referenced_machines(_history(), plural=False) == [NOVA02]


def test_a_previous_set_of_machines_is_used_as_it_is():
    history = _history() + [_answer("compare_machine_analytics", machine_ids=["M1", "M2", "M3"])]
    assert referenced_machines(history) == ["M1", "M2", "M3"]


def test_among_them_ranks_the_two_machines_for_the_same_period():
    out = contextual_scope(_ranking(), "among them which machines had highest oee", _history(), False, False)
    assert out["arguments"]["machine_ids"] == [CY52, NOVA02]
    assert (out["arguments"]["start_date"], out["arguments"]["end_date"]) == ("2026-11-30", "2026-12-01")


def test_among_them_after_only_one_machine_asks_which_machines():
    history = _history()[:4]           # status of the plant, then CY-52 only
    out = contextual_scope(_ranking(), "among them which had the highest oee", history, False, False)
    assert out["deterministic"] == "which_machines"
    reply = assistant._deterministic_selection_reply(out)
    assert "Which machines do you mean?" in reply["reply"]


def test_which_one_is_highest_ranks_the_machines_discussed():
    out = ranking_followup("which one is the highest?", _history(), False)
    assert out["arguments"]["machine_ids"] == [CY52, NOVA02] and out["arguments"]["order"] == "desc"


# ---- ranking direction ----

def test_lowest_and_highest_decide_the_order_not_the_router():
    assert ranking_order_from_words("among them which machines had lowest downtime") == "asc"
    assert ranking_order_from_words("which machine had the least rejections") == "asc"
    assert ranking_order_from_words("which machines had highest oee") == "desc"
    assert ranking_order_from_words("highest and lowest oee") is None        # two directions: left to the router
    assert ranking_order_from_words("which machine is best") is None          # best downtime is the lowest


# ---- the split question ----

def test_the_second_part_keeps_the_shared_lead_in():
    parts = plan("among them which machines had highest oee and lowest downtime.", mentions=lambda t: [],
                 dates=lambda t: {}, family_of=lambda t: None, plant_scope=lambda t: False)
    assert [p.question(str) for p in parts] == ["among them which machines had highest oee",
                                                "among them which machines had lowest downtime"]


def test_every_part_sees_the_conversation(monkeypatch):
    seen = []

    def fake_process_query(question, chat_history=None, user_id=None, **_):
        seen.append(chat_history)
        return {"reply": "ok", "function_name": "rank_machines_by_metric", "arguments": {}, "raw_data": {}}
    monkeypatch.setattr(assistant, "process_query", fake_process_query)
    parts = plan("among them which machines had highest oee and lowest downtime", mentions=lambda t: [],
                 dates=lambda t: {}, family_of=lambda t: None, plant_scope=lambda t: False)
    question_choices._answer_mixed(parts, user_id="u1", chat_history=_history())
    assert seen == [_history(), _history()]


# ---- queued parts: routed once, the chosen period reused ----

_STORED = {"reply": "Which reporting period should I use? Choose one below.", "needs_params": True,
           "needs_dates": True, "needs_machine": False,
           "pending_state": {"function": "rank_machines_by_metric",
                             "arguments": {"metric": "downtime", "order": "asc", "machine_ids": [CY52, NOVA02]}}}


def test_a_queued_part_missing_only_its_period_runs_with_the_period_just_chosen(monkeypatch):
    calls = []
    monkeypatch.setattr(assistant, "_execute_and_respond",
                        lambda f, a, q, t, user_id=None: calls.append((f, a)) or {"reply": "ranked", "function_name": f})
    monkeypatch.setattr(assistant, "process_query", lambda *a, **k: (_ for _ in ()).throw(AssertionError("routed")))
    result = {"function_name": "rank_machines_by_metric", "reply": "OEE ranked",
              "arguments": {"start_date": "2026-11-30", "end_date": "2026-11-30"}}
    pending = {"queued_parts": [{"question": "among them which machines had lowest downtime",
                                 "label": "Downtime ranking", "stored": _STORED}]}
    out = question_choices.continue_queued_parts(result, pending, user_id="u1")
    assert calls == [("rank_machines_by_metric", {"metric": "downtime", "order": "asc", "machine_ids": [CY52, NOVA02],
                                                  "start_date": "2026-11-30", "end_date": "2026-11-30"})]
    assert out["follow_on"][0]["reply"].endswith("ranked")


def test_a_queued_part_without_a_chosen_period_shows_its_stored_picker_without_routing(monkeypatch):
    monkeypatch.setattr(assistant, "process_query", lambda *a, **k: (_ for _ in ()).throw(AssertionError("routed")))
    result = {"function_name": "get_current_machine_status", "reply": "status", "arguments": {}}
    pending = {"queued_parts": [{"question": "q2", "label": "Downtime ranking", "stored": _STORED}]}
    out = question_choices.continue_queued_parts(result, pending, user_id="u1")
    assert out["follow_on"][0]["pending_state"]["function"] == "rank_machines_by_metric"


# ---- cancelling ----

def test_cancel_removes_a_fully_waiting_reply_and_keeps_the_question():
    messages = [{"role": "user", "content": "among them ..."},
                {"role": "assistant", "is_clarification": True,
                 "content": "**OEE ranking**\n\nNot answered yet: Which reporting period should I use?\n\n"
                            "**Downtime ranking**\n\nNot answered yet: \"lowest downtime\" is asked next."}]
    drop_waiting_prompts(messages)
    assert messages == [{"role": "user", "content": "among them ..."}]


def test_cancel_keeps_answered_parts_and_cuts_only_the_waiting_ones():
    messages = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "**OEE ranking**\n\nVC-9 has the highest OEE.\n\n"
                                                 "**Downtime ranking**\n\nNot answered yet: asked next."},
                {"role": "user", "content": "Yesterday", "answers_clarification": True},
                {"role": "assistant", "is_clarification": True, "content": "Which reporting period should I use?"}]
    drop_waiting_prompts(messages)
    assert messages[-1]["content"] == "**OEE ranking**\n\nVC-9 has the highest OEE."
    assert len(messages) == 2


# ---- recommendations ----

def test_maintenance_advice_is_an_unsupported_claim():
    rec = "Focus maintenance and process optimization on VC-9 to sustain its leading OEE performance."
    assert "maintenance" in unsupported_claims(rec, "VC-9 has the highest OEE on 2026-11-30: 47.28%.")
    assert unsupported_claims("Planned maintenance took 2 h.", "Downtime reason: Planned maintenance") == []


# ---- "among them which has ..." after two one-machine answers (console log, 1 Dec 2026 09:15) ----

def _two_oee_answers():
    return [_answer("calculate_oee", machine_id=CY52, start_date="2026-11-30", end_date="2026-11-30"),
            _answer("calculate_oee", machine_id=NOVA02, start_date="2026-11-30", end_date="2026-11-30")]


def test_among_them_which_has_the_highest_is_a_ranking_not_the_last_machines_value():
    from llm.conversation_context import pronoun_followup
    for question, metric, order in (("among them which has the highest downtime", "downtime", "desc"),
                                    ("among them which has highest oee for same time", "oee", "desc"),
                                    ("which of these had the least rejections", "rejection", "asc"),
                                    ("which one is the highest?", "oee", "desc")):
        assert pronoun_followup(question, _two_oee_answers(), []) is None, question
        out = ranking_followup(question, _two_oee_answers(), False)
        assert out["arguments"]["machine_ids"] == [CY52, NOVA02], question
        assert (out["arguments"]["metric"], out["arguments"]["order"]) == (metric, order), question
        assert out["arguments"]["start_date"] == "2026-11-30"


def test_singular_follow_ups_still_mean_the_last_machine():
    from llm.conversation_context import pronoun_followup
    assert pronoun_followup("show its downtime", _two_oee_answers(), [])["arguments"]["machine_id"] == NOVA02
    assert pronoun_followup("which component is lowest?", _two_oee_answers(), [])["function"] == "calculate_oee"
