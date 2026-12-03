"""Small, escaped presentation components. No data access or business logic."""
import re
import threading
import time
from html import escape

import streamlit as st

from branding import product_name


# One product name everywhere the user sees it (page title, login, sidebar, start screen, reports); configured
# in branding.py (setting COSMOS_PRODUCT_NAME).
APP_NAME = product_name()

# Neutral mark (a small chip outline) in place of a lettered logo tile.
_MARK_SVG = ('<svg viewBox="0 0 24 24" width="{s}" height="{s}" fill="none" stroke="currentColor" stroke-width="1.6" '
             'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="6" width="12" height="12" '
             'rx="2.5"/><path d="M9.5 9.5h5v5h-5z"/><path d="M9 2.5v3M15 2.5v3M9 18.5v3M15 18.5v3M2.5 9h3M2.5 15h3'
             'M18.5 9h3M18.5 15h3"/></svg>')


# Scrolls the newest question (its .cos-user-marker, drawn by dashboard/app.py) to the top of the screen, so its answer
# is read from the start as it appears below. Runs in a zero-height component frame (same origin as the app). Retries
# briefly while the page is still being drawn; "reduce motion" jumps instead of gliding (as styles.py does).
_SCROLL_TO_QUESTION_JS = """<script>
(function () {
  var win = window.parent, doc = win.document, answered = __ANSWERED__, tries = 0;
  var box = doc.querySelector('[data-testid="stAppScrollToBottomContainer"]');
  // Only the chat area scrolls. Scrolling the message into view also scrolled the page and every box around the chat area, sideways
  // too, which pushed the sidebar off the left edge after the first question (24 Nov 2026). Any such shift left by
  // an earlier version is undone here as well.
  function unshift() {
    var el = box ? box.parentElement : null;
    for (; el; el = el.parentElement) {
      if (el.scrollLeft) { el.scrollLeft = 0; }
      if (el.scrollTop) { el.scrollTop = 0; }
    }
    if (box && box.scrollLeft) { box.scrollLeft = 0; }
    var page = doc.scrollingElement || doc.documentElement;
    if (page.scrollLeft || page.scrollTop) { page.scrollLeft = 0; page.scrollTop = 0; }
  }
  function align(msg, smooth) {
    if (!box) { return; }
    var gap = parseFloat(win.getComputedStyle(msg).scrollMarginTop) || 0;
    var top = box.scrollTop + msg.getBoundingClientRect().top - box.getBoundingClientRect().top - gap;
    box.scrollTo({top: Math.max(0, top), behavior: smooth ? 'smooth' : 'auto'});
    unshift();
  }
  unshift();
  function go() {
    var markers = doc.querySelectorAll('.cos-user-marker');
    var last = markers[markers.length - 1];
    if (!last) { if (tries++ < 20) { setTimeout(go, 50); } return; }
    // when the answer is complete, align again only if the reader has not scrolled up since the question was shown
    if (answered && box && win.__cosQuestionScroll !== undefined && box.scrollTop < win.__cosQuestionScroll - 8) {
      return;
    }
    var msg = last.closest('[data-testid="stChatMessage"]') || last;
    var reduce = win.matchMedia && win.matchMedia('(prefers-reduced-motion: reduce)').matches;
    align(msg, !(reduce || answered));
    setTimeout(function () { if (box) { win.__cosQuestionScroll = box.scrollTop; } }, reduce || answered ? 0 : 700);
    if (!answered || !box || !win.ResizeObserver) { return; }
    // The chat area sticks to its bottom while content grows (the chart drawing in after the answer): keep the
    // question aligned while the page grows, for 3 s at most, and stop as soon as the reader scrolls or types.
    var stop = false, content = box.firstElementChild || box;
    function quit() { stop = true; }
    ['wheel', 'touchstart', 'keydown', 'mousedown'].forEach(function (e) { doc.addEventListener(e, quit, {once: true}); });
    var watcher = new win.ResizeObserver(function () {
      if (!stop) { align(msg, false); win.__cosQuestionScroll = box.scrollTop; }
    });
    watcher.observe(content);
    setTimeout(function () { stop = true; watcher.disconnect(); }, 3000);
  }
  setTimeout(go, answered ? 150 : 30);
})();
</script>"""


def latest_question_key(messages):
    """(position, text, answered) of the newest question, or None. `answered`: its answer is already in the
    conversation - the page then aligns once more, because the streamed answer area kept the view at its bottom."""
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "user":
            return idx, messages[idx].get("content", ""), idx < len(messages) - 1
    return None


def scroll_to_new_question(messages):
    """A new question (typed, a follow-up button or a picker answer) is brought to the top of the screen when it is
    asked, and once more when its answer is complete (unless the reader scrolled up meanwhile), so the answer is read
    from its start. Other redraws (charts, buttons, the answer streaming in) never scroll."""
    key = latest_question_key(messages)
    if key is None or st.session_state.get("scrolled_to_question") == key:
        return False
    st.session_state.scrolled_to_question = key
    # st.iframe replaces st.components.v1.html (deprecated); its height must be at least 1 px - the keyed container
    # is 0 x 0 and hidden (styles.py), so the frame takes no space
    with st.container(key="cos_scroll_to_question"):
        st.iframe(_SCROLL_TO_QUESTION_JS.replace("__ANSWERED__", "true" if key[2] else "false"), height=1)
    return True


def page_heading(eyebrow, title, description):
    st.markdown(f'<div class="page-heading"><div class="eyebrow">{escape(eyebrow)}</div>'
                f'<h1>{escape(title)}</h1><p>{escape(description)}</p></div>', unsafe_allow_html=True)


def brand():
    st.markdown(f'<div class="brand"><span class="brand-mark">{_MARK_SVG.format(s=20)}</span>'
                f'<div>{escape(APP_NAME)}</div></div>', unsafe_allow_html=True)


def sign_in_cover_markup():
    """Full-screen "Signing you in…" panel (one element: it replaces the sign-in screen as a whole, so no part of the
    old form can show inside it) laid over the first page after sign-in while that page is drawn."""
    return (f'<div class="sign-in-cover" role="status"><div class="sign-in-cover-body">'
            f'<div class="brand"><span class="brand-mark">{_MARK_SVG.format(s=20)}</span>'
            f'<div>{escape(APP_NAME)}</div></div>'
            f'<div class="page-heading"><div class="eyebrow">YOUR OPERATIONS. CONNECTED.</div>'
            f'<h1>Signing you in…</h1><p>Loading your manufacturing workspace.</p></div></div></div>')


def welcome():
    st.markdown(f'''<div class="welcome">
        <div class="orbit-mark" aria-hidden="true">{_MARK_SVG.format(s=30)}</div>
        <div class="eyebrow">{escape(APP_NAME.upper())}</div>
        <h1>Manufacturing intelligence,<br><span class="welcome-accent">reimagined.</span></h1>
        <p>Ask questions, investigate production performance, and uncover insights<br class="desktop-break">
        from your manufacturing operations.</p>
        </div>''', unsafe_allow_html=True)


def processing_markup(text: str = "Working on it…"):
    """The live status line: what the assistant is doing right now (llm.pipeline_log.progress)."""
    return f'<div class="processing" role="status"><span></span> {escape(text)}</div>'

# -- the answer as it happens ------------------------------------------------------------------------------------
# The answer as it happens: a live status line, each part of a mixed question as soon as it is ready, and the
# answer text typed out - but only when typing costs no real time.
#
# Rules (20 Nov 2026 review: "show it the moment it is ready, never dim, type only when it is free"):
# - the status line follows the pipeline (llm.pipeline_log.progress): "Understanding your question…", "Getting OEE for HMC-2…";
# - a finished part of a mixed question is shown at once, before the slower parts finish;
# - text from the AI arrives as fast as the AI writes it (on_token);
# - an answer that is ready all at once is typed out in about TYPE_BUDGET seconds at most; a long one
# (> INSTANT_CHARS) appears at once - a ready answer is never held back.
# The final message (with tables, charts and exports) replaces this area on the rerun that follows.
TYPE_BUDGET = 0.8          # seconds: the longest a ready answer is ever "typed"
TYPE_STEPS = 24            # screen updates while typing
INSTANT_CHARS = 1500       # longer answers are shown at once
_WORDS = re.compile(r"\S+\s*")


def type_out(placeholder, text: str, budget: float = TYPE_BUDGET, sleep=time.sleep) -> None:
    """Show ``text`` in ``placeholder`` word by word within ``budget`` seconds (at once when it is long)."""
    text = text or ""
    words = _WORDS.findall(text)
    if len(text) > INSTANT_CHARS or len(words) < 4 or budget <= 0:
        placeholder.markdown(text)
        return
    steps = min(TYPE_STEPS, len(words))
    per_step = budget / steps
    for i in range(1, steps + 1):
        placeholder.markdown("".join(words[: round(len(words) * i / steps)]))
        if i < steps:
            sleep(per_step)


def _main_text(reply: str) -> str:
    from llm.answer_builder import split_details
    return split_details(reply or "")[0]


class LiveAnswer:
    """Drives one request's status line and answer area (both st.empty placeholders)."""

    def __init__(self, status, answer, markup):
        self.status, self.answer, self._markup = status, answer, markup
        self._lock = threading.Lock()
        self._parts = []                 # (label, text) shown so far
        self._streamed = ""              # AI text shown so far

    # llm.pipeline_log.progress events (also from worker threads: see streamlit_thread_hook)
    def on_event(self, event: dict) -> None:
        with self._lock:
            if event.get("kind") == "stage":
                self.status.markdown(self._markup(event.get("text") or "Working on it…"), unsafe_allow_html=True)
            elif event.get("kind") == "part":
                text = _main_text((event.get("response") or {}).get("reply"))
                if text:
                    self._parts.append((event.get("label") or "", text))
                    self.answer.markdown("\n\n".join(f"**{label}**\n\n{body}" if label else body
                                                     for label, body in self._parts))

    # the AI's text as it arrives (cumulative)
    def on_token(self, text: str) -> None:
        with self._lock:
            if self._parts:
                return                       # a mixed answer shows its parts; the final message follows
            jump = len(text or "") - len(self._streamed)
            if not self._streamed and jump > 20:
                type_out(self.answer, _main_text(text))      # arrived in one piece (e.g. Groq): type it, capped
            else:
                self.answer.markdown(_main_text(text))
            self._streamed = text or ""

    def finish(self, reply: str) -> None:
        """The answer is ready: type it out unless it was already shown (streamed or part by part)."""
        with self._lock:
            self.status.empty()
            if self._parts or (self._streamed and _main_text(self._streamed) == _main_text(reply)):
                return
            type_out(self.answer, _main_text(reply))


def streamlit_thread_hook():
    """llm.pipeline_log.run_all thread hook: worker threads of a parallel question get this page's Streamlit context, so the
    parts can update the status line and answer area themselves."""
    try:
        from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
        ctx = get_script_run_ctx()
    except Exception:
        ctx = None

    def wrap(task):
        if ctx is None:
            return task

        def run():
            add_script_run_ctx(threading.current_thread(), ctx)
            return task()
        return run
    return wrap
