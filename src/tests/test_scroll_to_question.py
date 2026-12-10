"""A new question is scrolled to the top of the screen once (dashboard/presentation.scroll_to_new_question): typed,
follow-up button or picker answer alike; redraws (charts, buttons, the streaming answer) never scroll again."""
import streamlit as st

from dashboard import presentation as p


class _State(dict):
    __getattr__ = dict.get

    def __setattr__(self, key, value):
        self[key] = value


def _run(monkeypatch, messages, state):
    sent = []
    monkeypatch.setattr(st, "session_state", state)
    monkeypatch.setattr(st, "container", lambda **k: __import__("contextlib").nullcontext())
    monkeypatch.setattr(st, "iframe", lambda html, height=None: sent.append((html, height)))
    return p.scroll_to_new_question(messages), sent


def test_scrolls_once_per_new_question(monkeypatch):
    state = _State()
    msgs = [{"role": "user", "content": "OEE of HMC-2 yesterday"}]
    scrolled, sent = _run(monkeypatch, msgs, state)
    assert scrolled and len(sent) == 1 and sent[0][1] == 1 and "box.scrollTo(" in sent[0][0]
    assert "answered = false" in sent[0][0]
    assert _run(monkeypatch, msgs, state) == (False, [])                     # a redraw while answering: none
    msgs.append({"role": "assistant", "content": "46.4%"})                 # the answer is complete: align once more
    scrolled, sent = _run(monkeypatch, msgs, state)
    assert scrolled and "answered = true" in sent[0][0]
    assert _run(monkeypatch, msgs, state) == (False, [])                     # later redraws: none
    msgs.append({"role": "user", "content": "what about VTL-4"})            # the next question scrolls again
    assert _run(monkeypatch, msgs, state)[0]


def test_the_same_text_asked_again_is_a_new_question(monkeypatch):
    state = _State()
    msgs = [{"role": "user", "content": "status"}]
    _run(monkeypatch, msgs, state)
    msgs += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "status"}]
    assert _run(monkeypatch, msgs, state)[0]


def test_no_question_no_scroll(monkeypatch):
    assert _run(monkeypatch, [], _State()) == (False, [])
    assert _run(monkeypatch, [{"role": "assistant", "content": "hi"}], _State()) == (False, [])


def test_the_script_targets_the_question_marker_and_respects_reduced_motion():
    js = p._SCROLL_TO_QUESTION_JS
    assert ".cos-user-marker" in js and "prefers-reduced-motion" in js
    assert "__cosQuestionScroll" in js            # no second alignment after the reader scrolled up


def test_only_the_chat_area_scrolls_so_the_sidebar_stays_on_screen():
    """24 Nov 2026: scrollIntoView also scrolled the page sideways and pushed the sidebar off the left edge."""
    js = p._SCROLL_TO_QUESTION_JS
    assert "scrollIntoView" not in js
    assert "box.scrollTo(" in js and "scrollLeft = 0" in js
