"""Review 20 Nov 2026: no dimmed screen while the assistant works - a live status line, each part shown when it is
ready, the answer typed out only when that costs no real time, a long or ready answer shown at once."""
import threading
from unittest.mock import patch

from dashboard import presentation as live_answer
from dashboard.presentation import LiveAnswer, type_out
from dashboard.presentation import processing_markup
from dashboard.styles import load_css
from llm import pipeline_log as parallel
from llm.pipeline_log import progress


class Box:
    """Stand-in for an st.empty() placeholder: keeps everything shown in it."""

    def __init__(self):
        self.shown, self.cleared = [], 0

    def markdown(self, text, unsafe_allow_html=False):
        self.shown.append(text)

    def empty(self):
        self.cleared += 1


# --- no dimming ----------------------------------------------------------------------------------------------
def test_the_page_never_dims_while_the_app_works():
    css = load_css()
    assert '[data-stale="true"]' in css and "opacity:1 !important" in css


# --- live status line ---------------------------------------------------------------------------------------
def test_pipeline_stages_reach_the_status_line_and_nothing_happens_without_a_listener():
    from llm.pipeline_log import _stage
    seen = []
    with _stage("Router"):                                  # no listener: nothing is sent anywhere
        pass
    with progress.listen(seen.append):
        with _stage("Query Classification"):
            pass
        with _stage("Early Authorization"):                 # too short to show
            pass
        with progress.part("OEE"):
            with _stage("Answer wording"):
                pass
    assert [e["text"] for e in seen] == ["Understanding your question…", "OEE: writing the answer…"]


def test_a_failing_listener_never_breaks_a_request():
    def broken(event):
        raise RuntimeError("ui gone")
    with progress.listen(broken):
        progress.say("Answering 2 parts…")                # no exception


def test_the_status_line_names_the_analysis_machine_and_period():
    from llm import assistant
    seen = []
    with progress.listen(seen.append), patch.object(assistant, "_machine_name_only", side_effect=lambda m: "HMC-2"):
        assistant._say_fetching("calculate_oee", {"machine_id": "M1", "start_date": "2026-11-19",
                                                  "end_date": "2026-11-19"})
    assert seen[-1]["text"].startswith("Getting OEE") and "HMC-2" in seen[-1]["text"] and "19" in seen[-1]["text"]


def test_parallel_parts_carry_the_listener_and_the_page_context_into_their_threads():
    seen, wrapped = [], []

    def hook():
        def wrap(task):
            wrapped.append(1)
            return task
        return wrap
    parallel.add_thread_hook(hook)
    try:
        with progress.listen(seen.append):
            parallel.run_all([lambda: progress.say("a"), lambda: progress.say("b")])
    finally:
        parallel._thread_hooks.remove(hook)
    assert sorted(e["text"] for e in seen) == ["a", "b"] and len(wrapped) == 2


# --- parts shown when ready --------------------------------------------------------------------------------
def test_each_part_is_shown_as_soon_as_it_is_ready_and_the_final_answer_is_not_typed_again():
    status, answer = Box(), Box()
    live = LiveAnswer(status, answer, processing_markup)
    live.on_event({"kind": "stage", "text": "Answering 2 parts…"})
    live.on_event({"kind": "part", "label": "OEE", "response": {"reply": "OEE was 42%."}})
    live.on_event({"kind": "part", "label": "Downtime", "response": {"reply": "Downtime was 3 h.<!--details-->x"}})
    assert "Answering 2 parts" in status.shown[0]
    assert answer.shown[-1] == "**OEE**\n\nOEE was 42%.\n\n**Downtime**\n\nDowntime was 3 h."
    n = len(answer.shown)
    live.finish("**OEE**\n\nOEE was 42%.\n\n**Downtime**\n\nDowntime was 3 h.")
    assert len(answer.shown) == n and status.cleared == 1


def test_the_mixed_question_reports_each_part_when_it_finishes():
    from llm import assistant
    from llm.question_choices import _answer_mixed

    class P:
        def __init__(self, q, cap):
            self.text, self.capability = q, cap

        def question(self, _):
            return self.text
    seen = []
    answers = {"oee of HMC-2": {"reply": "OEE answer", "function_name": "calculate_oee", "arguments": {},
                                "raw_data": {"data": {"x": 1}}},
               "downtime of HMC-2": {"reply": "Downtime answer", "function_name": "get_machine_downtime",
                                     "arguments": {}, "raw_data": {"data": {"x": 1}}}}
    with progress.listen(seen.append), patch.object(assistant, "process_query", side_effect=lambda q, **k: answers[q]), \
            patch.object(assistant, "_machine_name_only", side_effect=lambda m: m):
        _answer_mixed([P("oee of HMC-2", "oee"), P("downtime of HMC-2", "downtime")])
    parts = sorted((e["label"], e["response"]["reply"]) for e in seen if e["kind"] == "part")
    assert parts == [("Downtime", "Downtime answer"), ("OEE", "OEE answer")]


# --- typing: only when it costs no real time ----------------------------------------------------------------
def test_a_short_ready_answer_is_typed_within_the_budget():
    box, slept = Box(), []
    text = "Hello! How can I help with your machines today? Ask about OEE, downtime or production."
    type_out(box, text, sleep=slept.append)
    assert box.shown[-1] == text and len(box.shown) > 5 and sum(slept) <= live_answer.TYPE_BUDGET + 1e-9


def test_a_long_answer_appears_at_once():
    box, slept = Box(), []
    text = "word " * 400
    type_out(box, text, sleep=slept.append)
    assert box.shown == [text] and slept == []


def test_ai_text_that_streams_is_shown_as_it_arrives_and_not_typed_again():
    status, answer = Box(), Box()
    live = LiveAnswer(status, answer, processing_markup)
    for partial in ("Hel", "Hello", "Hello there"):
        live.on_token(partial)
    assert answer.shown == ["Hel", "Hello", "Hello there"]
    live.finish("Hello there")
    assert answer.shown[-1] == "Hello there" and len(answer.shown) == 3


def test_ai_text_that_arrives_in_one_piece_is_typed_with_the_cap():
    status, answer = Box(), Box()
    live = LiveAnswer(status, answer, processing_markup)
    text = "Hello! I can help with OEE, downtime, production, rejections, setup time and alarms for your machines."
    with patch.object(live_answer.time, "sleep"):
        live.on_token(text)
    assert answer.shown[-1] == text and len(answer.shown) > 1


def test_status_updates_from_several_threads_never_interleave_badly():
    status, answer = Box(), Box()
    live = LiveAnswer(status, answer, processing_markup)
    threads = [threading.Thread(target=live.on_event,
                                args=({"kind": "part", "label": f"P{i}", "response": {"reply": f"r{i}"}},))
               for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(f"**P{i}**" in answer.shown[-1] for i in range(8))
