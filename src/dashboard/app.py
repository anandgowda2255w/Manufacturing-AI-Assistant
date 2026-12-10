import os
import sys
import time
import threading
import streamlit as st

sys.path.append(
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..")
    )
)

from dashboard.styles import load_css
from dashboard.presentation import APP_NAME, welcome, page_heading, processing_markup, sign_in_cover_markup
from dashboard.auth_ui import (
    SIGN_IN_COVER_FLAG,
    remember_session,
    require_login,
    render_logout_button,
)
from dashboard.build_info import build_label
from dashboard.data_source import SIMULATED_NOTICE, is_simulated


@st.cache_resource(show_spinner=False)
def _ollama_state():
    return {"value": None, "checked_at": 0.0, "checking": False, "lock": threading.Lock()}


def check_ollama_status():
    """Sidebar status only, never waited for: probing localhost:11434 takes ~2 s when Ollama is not running (Groq
    deployments) and froze the page after sign-in and once a minute. The probe runs in a background thread at most
    once a minute; the page shows the last known answer (None = not checked yet)."""
    state = _ollama_state()
    with state["lock"]:
        due = time.time() - state["checked_at"] > 60 and not state["checking"]
        if due:
            state["checking"] = True
    if due:
        def probe():
            try:
                value = _check_ollama_status()
            except Exception:
                value = False
            with state["lock"]:
                state.update(value=value, checked_at=time.time(), checking=False)
        threading.Thread(target=probe, name="mfgai-ollama-probe", daemon=True).start()
    return state["value"]

st.set_page_config(
    page_title=APP_NAME,
    page_icon=":material/blur_on:",
    layout="wide",
    initial_sidebar_state="auto",
)



def _preload_heavy_modules():
    """Load the analysis, chart and report libraries (plotly, reportlab, pandas, the LLM pipeline: ~4 s on a fresh
    server) in the background while the sign-in page is shown, so the first page after sign-in does not wait."""
    from importlib import import_module
    for name in ("dashboard.ui", "llm.ambiguity", "llm.assistant", "analytics.analytics_engine"):
        try:
            import_module(name)
        except Exception:
            pass                         # the normal import below reports any real problem


if "dashboard.ui" not in sys.modules and not any(t.name == "mfgai-preload" for t in threading.enumerate()):
    threading.Thread(target=_preload_heavy_modules, name="mfgai-preload", daemon=True).start()

st.markdown(load_css(), unsafe_allow_html=True)

# Authentication gate. Production/default mode requires FactoryDB credentials.
# The explicitly configured development mode bypasses password entry only and
# resolves an existing FactoryDB identity; backend machine authorization remains active.
CURRENT_USER = require_login()

# First page after sign-in: a full-screen "Signing you in…" cover is drawn before anything else and removed when
# the page is complete (the finally at the end of this file), so the banner, sidebar and chat appear together
# instead of one after another. Nothing waits for it: the page is built underneath at the usual speed.
_SIGN_IN_COVER = None
if st.session_state.pop(SIGN_IN_COVER_FLAG, False):
    _SIGN_IN_COVER = st.empty()
    _SIGN_IN_COVER.markdown(sign_in_cover_markup(), unsafe_allow_html=True)

# signed in: the heavy modules (already loading in the background since the sign-in page) are needed now
from dashboard.ui import (
    render_sidebar,
    render_param_collector,
    render_analysis_result,
    render_analysis_type_selector,
    render_nav,
    render_machine_status_page,
    render_admin_console,
    update_session,
    choice_summary,
    period_label as _period_label,
)
from backend.authorization import get_authorized_machines
from llm.ambiguity import process_query_for_user
from llm.assistant import execute_and_respond_for_user, _looks_like_fresh_request
from llm.answer_builder import split_details
from llm.date_resolver import requests_custom_range, resolve_dates
from llm.llm_handler import check_ollama_status as _check_ollama_status
from analytics.analytics_engine import get_db_date_range, get_all_machines
from backend.manufacturing_source import ManufacturingSourceUnavailable
from dashboard.chat_context import drop_waiting_prompts, result_context_for_response
from dashboard.presentation import LiveAnswer, streamlit_thread_hook, scroll_to_new_question
from llm.pipeline_log import add_thread_hook, progress
add_thread_hook(streamlit_thread_hook)
if is_simulated():
    # fixed on every screen (chat, Machine Status, Admin Console) while the simulator feeds the database
    st.markdown(f'<div class="data-source-banner" role="status">{SIMULATED_NOTICE}</div>', unsafe_allow_html=True)
if CURRENT_USER.get("_development_auth"):
    st.warning(
        "⚠️ LOCAL DEVELOPMENT MODE: password login is bypassed. "
        "The configured existing account's role and machine permissions still apply. "
        "Do not use this mode in production."
    )

DEFAULT_STATE = {
    "messages": [],
    "pending_state": None,
    "recent_analyses": [],
    "session_machine": None,
    "session_date_range": None,
    "session_last_analysis": None,
    "param_start_date": None,
    "param_end_date": None,
    "show_custom_dates": False,
    "is_processing": False,
    "stop_requested": False,
    "pending_run": None,
    "queued_query": None,
    "active_view": "chat",
}

for key, value in DEFAULT_STATE.items():
    if key not in st.session_state:
        st.session_state[key] = value

# HERO / WELCOME SECTION

def _start_processing():
    """Enter processing state: lock UI, show stop button."""
    st.session_state.is_processing = True
    st.session_state.stop_requested = False


def _end_processing():
    """Leave processing state: unlock UI, hide stop button."""
    st.session_state.is_processing = False
    st.session_state.stop_requested = False


PICKER_OPEN_PLACEHOLDER = "Choose an option above or press Cancel to ask something else."


def _picker_open() -> bool:
    """A refine panel with its own buttons and Cancel is on screen (handle_pending_state modes 0-2)."""
    pending = st.session_state.get("pending_state") or {}
    return bool(pending.get("choose") or pending.get("selection_required") or pending.get("function"))


def _queue_submitted_question(input_key):
    """chat_input on_submit callback: store the question and lock the UI before the page is drawn."""
    question = st.session_state.get(input_key)
    if not question or st.session_state.is_processing or _picker_open():
        return                                        # busy, or a picker is open (the input is drawn locked)
    st.session_state.messages.append({
        "role": "user",
        "content": question,
        "answers_clarification": st.session_state.pending_state is not None,
    })
    st.session_state.queued_query = question
    _start_processing()


def _cancel_running_request():
    """Stop the running analysis and clear what it was waiting on (Cancel Request)."""
    _request_stop()
    _end_processing()
    st.session_state.pending_state     = None
    st.session_state.pending_run       = None
    st.session_state.show_custom_dates = False
    st.session_state.param_start_date  = None
    st.session_state.param_end_date    = None
    _append_cancellation_message()
    st.rerun()


def _running_status(key):
    """The live status line of a run started from the refine panel, its Cancel button, and the answer area below."""
    status = st.empty()
    status.markdown(processing_markup(), unsafe_allow_html=True)
    if st.button("⏹ Cancel Request", type="secondary", key=key):
        _cancel_running_request()
    return LiveAnswer(status, st.empty(), processing_markup)


def _request_stop():
    """Called when the user clicks Stop."""
    st.session_state.stop_requested = True


def _start_pending_run(pending_run, label=None):
    """Start a run chosen in a refine panel: echo the choice in the chat and lock the UI. The panel itself is not
    drawn again while the run is busy (handle_pending_state); before 24 Nov 2026 it stayed on screen, greyed out,
    with the answer streaming in below it, so it looked as if the picker had come back and the click not taken."""
    st.session_state.messages.append({
        "role": "user",
        "content": choice_summary(pending_run.get("arguments"), label),
        "answers_clarification": True,          # removed with the picker prompt once the answer is in
    })
    st.session_state.pending_run = pending_run
    _start_processing()


def _prune_resolved_clarifications():
    """
    Drop temporary clarification prompts from the visible chat history
    once the flow they belong to has been resolved (the backend executed
    successfully). Walks backward from the end of the message list,
    removing any trailing assistant messages flagged "is_clarification"
    and any trailing user messages flagged "answers_clarification",
    stopping at the first message that is a genuine, standalone query.

    This is purely a chat-history/rendering cleanup - it never touches
    backend state, pending_state handling, or any analytics logic. After
    this runs, the visible history for a completed flow shows only the
    user's original query immediately followed by the final AI response.
    """
    messages = st.session_state.messages
    while messages:
        last = messages[-1]
        if last["role"] == "assistant" and last.get("is_clarification"):
            messages.pop()
            continue
        if last["role"] == "user" and last.get("answers_clarification"):
            messages.pop()
            continue
        break


def handle_user_input(user_input, machines, db_range):
    """
    Process the user message and update session state.

    All output renders exclusively from the message history loop below -
    nothing gets rendered inline here.

    Called on the rerun after submission (see main): processing has already been started there, so the page
    was drawn with the input disabled before this slow call begins.
    """
    with st.chat_message("assistant", avatar=":material/blur_on:"):
        status_col, stop_col = st.columns([5, 1])
        with status_col:
            status = st.empty()
            status.markdown(processing_markup(), unsafe_allow_html=True)
        with stop_col:
            stop_placeholder = st.empty()
            stop_placeholder.button(
                "⏹ Stop",
                key="stop_btn_input",
                on_click=_request_stop,
                type="secondary",
            )

        answer_area = st.empty()
        live = LiveAnswer(status, answer_area, processing_markup)
        start = time.time()

        def _on_token(partial_text):
            # the AI's text as it arrives, in the answer area under the status line; the final message (tables,
            # charts, exports) replaces it on the rerun below
            live.on_token(partial_text)

        try:
            # bail out here if stop was clicked before the slow LLM call even started
            if st.session_state.stop_requested:
                status.empty()
                stop_placeholder.empty()
                _end_processing()
                return

            with progress.listen(live.on_event):
                response = process_query_for_user(
                    user_query=user_input,
                    user_id=CURRENT_USER["user_id"],
                    chat_history=st.session_state.messages[:-1],
                    pending_state=st.session_state.pending_state,
                    on_token=_on_token,
                )
            elapsed = time.time() - start
            stop_placeholder.empty()
            if not st.session_state.stop_requested:
                live.finish(response.get("reply", ""))        # typed out only when that costs no real time
            status.empty()

            # discard the result if stop was clicked while the LLM was running
            if st.session_state.stop_requested:
                _end_processing()
                return

            pending = response.get("pending_state")

            # Streamlit date controls outlive individual chat messages. When
            # the current message is a fresh request, gives a date answer, or
            # asks for a custom range, clear those widget values so they
            # cannot override this request's resolved arguments.
            if (pending is None or
                    (not (st.session_state.pending_state or {}).get("multi_machine_choice") and
                     _looks_like_fresh_request(user_input, st.session_state.pending_state)) or
                    requests_custom_range(user_input) or
                    resolve_dates(user_input, db_range["min_date"], db_range["max_date"])):
                st.session_state.param_start_date = None
                st.session_state.param_end_date = None
                st.session_state.show_custom_dates = False
                st.session_state.pending_run = None

            # clear pending state on errors so the param collector doesn't reopen
            if response.get("error"):
                st.session_state.pending_state = None
                st.session_state.messages.append({
                    "role": "assistant",
                    "content": response.get("reply", ""),
                    "result": result_context_for_response(response),
                    "elapsed": elapsed,
                })
                _append_follow_on(response)
                _end_processing()
                st.rerun()
                return

            st.session_state.pending_state = pending

            # conversational / gibberish / incomplete queries just get a plain text reply
            if not response.get("needs_params") and not response.get("function_name"):
                st.session_state.messages.append({
                    "role": "assistant",
                    "content": response.get("reply", ""),
                    "result": None,
                    "elapsed": elapsed,
                })
                _append_follow_on(response)
                _end_processing()
                st.rerun()
                return

            if response.get("needs_params"):
                # a mixed question can be partly answered while one part waits for its period: the answers so far
                # are shown with their tables, and the picker below them completes the waiting part
                partly_answered = bool(response.get("function_name") and response.get("raw_data"))
                if partly_answered:
                    update_session(response)
                st.session_state.messages.append({
                    "role": "assistant",
                    "content": response.get("reply", ""),
                    "result": response if partly_answered else None,
                    "elapsed": elapsed,
                    "is_clarification": not partly_answered,
                })
                _end_processing()
                st.rerun()
                return

            _prune_resolved_clarifications()
            update_session(response)
            st.session_state.messages.append({
                "role": "assistant",
                "content": response.get("reply", ""),
                "result": response if response.get("function_name") else None,
                "elapsed": elapsed,
            })
            _append_follow_on(response)
            _end_processing()
            st.rerun()

        except Exception as e:
            status.empty()
            stop_placeholder.empty()
            _end_processing()
            st.error(f"Unexpected error: {e}")


def _append_follow_on(response):
    """The next part of a mixed question (llm.question_choices.continue_queued_parts), shown after the part that
    just ran: answered parts with their results, and the last one with its own picker (its pending_state)."""
    follow_on = (response or {}).get("follow_on") or []
    for nxt in follow_on:
        clarification = bool(nxt.get("pending_state")) and not nxt.get("raw_data")
        if nxt.get("function_name") and nxt.get("raw_data"):
            update_session(nxt)
        st.session_state.messages.append({
            "role": "assistant",
            "content": nxt.get("reply", ""),
            "result": None if clarification else (nxt if nxt.get("function_name") else None),
            "elapsed": 0,
            "is_clarification": clarification,
        })
    if follow_on:
        st.session_state.pending_state = follow_on[-1].get("pending_state")


def _append_cancellation_message():
    """
    Appends the standard cancellation confirmation to chat history. Called
    by every "Cancel" path (scope selector, param collector) so cancelling
    always gives the user visible confirmation instead of the UI just
    silently resetting - and so the next message is treated as a
    completely new request, not a continuation of the cancelled one.

    What was only waiting for the cancelled choice is removed first: the picker prompt itself and, in a partly
    answered multi-part question, its "Not answered yet" lines. Completed answers stay.
    """
    drop_waiting_prompts(st.session_state.messages)
    st.session_state.messages.append({
        "role": "assistant",
        "content": (
            "\u2705 Analysis cancelled successfully.\n\n"
            "You can select another analysis or enter a new query."
        ),
        "result": None,
        "elapsed": 0,
    })


def handle_pending_state(machines, db_range):
    """
    Render the appropriate UI for whatever is stored in pending_state.

    Two modes:
      1. selection_required=True  → show analysis-type radio buttons
      2. function present         → show parameter collector
    """
    pending = st.session_state.pending_state
    if not pending:
        return

    # A choice was made and its run is busy: the panel is gone, only the status line, Cancel and the answer area
    # are drawn (the choice itself is already in the chat as the reader's reply). The work is handed back to main(),
    # which runs it only after the chat input below has been drawn disabled.
    pending_run = st.session_state.get("pending_run")
    if pending_run and st.session_state.is_processing:
        with st.chat_message("assistant", avatar=":material/blur_on:"):
            live = _running_status("stop_btn_run")
        return lambda: _execute_pending_run(pending_run, live)

    # The type-selection radios (machine-wise vs plant-wide) aren't tied to
    # the Run Analysis button at all, and never run while a request from
    # elsewhere is in flight - safe to hide entirely while processing.
    if pending.get("selection_required") and st.session_state.is_processing:
        return

    if pending.get("choose") and st.session_state.is_processing and not st.session_state.get("pending_run"):
        return

    with st.chat_message("assistant", avatar=":material/blur_on:"):

        # mode 0: one value to choose, offered as buttons (e.g. the measure for a shift comparison)
        if pending.get("choose"):
            choose = pending["choose"]
            options = choose.get("options") or []
            cols = st.columns(len(options) + 1)
            for col, (label, value) in zip(cols, options):
                if col.button(label, key=f"choose_{choose.get('param')}_{value}", use_container_width=True):
                    arguments = dict(pending.get("arguments") or {}, **{choose["param"]: value})
                    question = f"{pending.get('user_query', '')} ({label})".strip()
                    if not arguments.get("start_date") or not arguments.get("end_date"):
                        # the period is still missing: the usual period picker follows
                        st.session_state.pending_state = {"function": pending["function"], "arguments": arguments,
                                                          "user_query": question,
                                                          **({"queued_parts": pending["queued_parts"]}
                                                             if pending.get("queued_parts") else {})}
                    else:
                        _start_pending_run({"function": pending["function"], "arguments": arguments,
                                            "user_query": question, "pending_state": pending}, label=label)
                    st.rerun()
                    return
            if cols[-1].button("Cancel", key=f"choose_cancel_{choose.get('param')}"):
                st.session_state.pending_state = None
                _append_cancellation_message()
                st.rerun()
            return

        # mode 1: user needs to pick machine-wise vs plant-wide
        if pending.get("selection_required"):
            def _cancel_type_selection():
                st.session_state.pending_state    = None
                st.session_state.show_custom_dates = False
                st.session_state.param_start_date  = None
                st.session_state.param_end_date    = None
                st.session_state.pending_run       = None
                _append_cancellation_message()

            chosen_function, cancelled = render_analysis_type_selector(
                pending, on_cancel=_cancel_type_selection
            )

            if cancelled:
                st.rerun()
                return

            if chosen_function:
                st.session_state.pending_state = {
                    "function": chosen_function,
                    "arguments": pending.get("arguments", {}),
                    "selection_required": False,
                }
                st.session_state.param_start_date = None
                st.session_state.param_end_date = None
                st.session_state.show_custom_dates = False
                st.rerun()
            return

        # mode 2: function is known, collect remaining params
        if pending.get("function"):

            def _cancel_param_collection():
                st.session_state.pending_state    = None
                st.session_state.show_custom_dates = False
                st.session_state.param_start_date  = None
                st.session_state.param_end_date    = None
                st.session_state.pending_run       = None
                _append_cancellation_message()

            arguments, run, cancelled = render_param_collector(
                pending, machines, db_range, on_cancel=_cancel_param_collection
            )

            if cancelled:
                # on_cancel already updated session state, so just rerun
                st.rerun()
                return

            # A click was just registered on THIS render, meaning the Run
            # Analysis button was necessarily drawn (and sent to the
            # browser) while it was still enabled - is_processing only
            # flips to True below. If we ran the (slow, synchronous)
            # analysis right here, the button would sit there fully
            # hoverable/clickable in the browser for the entire duration,
            # since Streamlit never repaints a widget mid-script. Instead,
            # stash the run and force an immediate rerun so the very next
            # render draws the button in its disabled/busy state *before*
            # any analysis work starts.
            if run and not st.session_state.is_processing:
                _start_pending_run({
                    "function": pending["function"],
                    "arguments": arguments,
                    "user_query": pending.get("user_query", ""),
                    "pending_state": pending,
                }, label=_period_label(arguments))
                st.rerun()
                return
    return None


def _execute_pending_run(pending_run, live):
    """Run a Run Analysis request whose busy screen (disabled button and input) is already drawn; ``live`` shows
    its status line and the answer as it arrives (dashboard/presentation.py: LiveAnswer)."""
    try:
        with progress.listen(live.on_event):
            result = execute_and_respond_for_user(
                pending_run["function"], pending_run["arguments"], CURRENT_USER["user_id"],
                user_query=pending_run.get("user_query", ""), on_token=live.on_token,
                pending_state=pending_run.get("pending_state"),
            )
        live.finish((result or {}).get("reply", ""))
    finally:
        live.status.empty()
        st.session_state.pending_run = None
        _end_processing()

    st.session_state.pending_state = None
    st.session_state.show_custom_dates = False
    st.session_state.param_start_date = None
    st.session_state.param_end_date = None

    _prune_resolved_clarifications()
    update_session(result)

    st.session_state.messages.append({
        "role": "assistant",
        "content": result.get("reply", ""),
        "result": result,
        "elapsed": 0,
    })
    _append_follow_on(result)
    st.rerun()


def main():
    ollama_status = check_ollama_status()

    try:
        db_range = get_db_date_range()
        all_machines = get_all_machines()
    except ManufacturingSourceUnavailable as exc:
        # Controlled stop: never invent a date range or machine list and never fall back to sample data.
        st.error(f"The manufacturing database is unavailable ({exc.category}).")
        st.info(exc.message + " Check the connection settings and run `python -m factory_data.diagnose` "
                "on this machine for details.")
        return
    if db_range.get("min_date") is None:
        st.warning("The manufacturing database contains no machine history yet, so there is nothing to analyse.")
        return

    # UI convenience only (NOT the security boundary - server-side
    # authorization in llm/assistant.py is): don't even show machines
    # this user isn't authorized for in the picker dropdown.
    machines = get_authorized_machines(CURRENT_USER["user_id"], all_machines)

    processing = st.session_state.is_processing

    render_nav(CURRENT_USER, disabled=processing)
    render_sidebar(ollama_status, db_range, disabled=processing)
    render_logout_button()
    with st.sidebar:
        st.caption(f"{APP_NAME} · {build_label()}")       # identifies the hosted build

    active_view = st.session_state.get("active_view", "chat")

    if active_view == "machine_status":
        render_machine_status_page(CURRENT_USER, machines, disabled=processing)
        return

    if active_view == "admin_console":
        render_admin_console(CURRENT_USER, all_machines)
        return

    is_welcome = not st.session_state.messages
    if is_welcome:
        welcome()
    else:
        page_heading(APP_NAME.upper(), "Your operations, in focus.", "Manufacturing insights from your authorized machine data.")

    # this loop is the only place chat messages get rendered
    for msg_idx, msg in enumerate(st.session_state.messages):
        with st.chat_message(msg["role"], avatar=":material/person:" if msg["role"] == "user" else ":material/blur_on:"):
            if msg["role"] == "user":
                st.markdown('<span class="cos-user-marker"></span>', unsafe_allow_html=True)
            # The answer leads; its supporting evidence (spans, source notes, method) sits in a collapsed expander.
            main_text, details_text = split_details(msg["content"])
            st.markdown(main_text)
            if details_text:
                with st.expander("Details and data coverage", expanded=False):
                    st.markdown(details_text)

            if msg["role"] == "assistant" and msg.get("result"):
                # best-effort: the user turn that prompted this answer is
                # almost always the immediately preceding message - used
                # only to decide whether "View Complete Dataset" should
                # start open (see _wants_daily_view in dashboard/ui.py).
                preceding_user_text = ""
                if msg_idx > 0 and st.session_state.messages[msg_idx - 1]["role"] == "user":
                    preceding_user_text = st.session_state.messages[msg_idx - 1].get("content", "")

                render_analysis_result(
                    msg["result"],
                    msg.get("elapsed", 0),
                    show_follow_ups=not processing,
                    msg_key=msg_idx,
                    user_text=preceding_user_text,
                )

    # a new question (typed, follow-up button or picker answer) is scrolled to the top of the screen when asked, and
    # once more when its answer is complete (dashboard/presentation.scroll_to_new_question)
    scroll_to_new_question(st.session_state.messages)

    queued_query = st.session_state.get("queued_query") if processing else None

    # A queued chat query draws its own status line and Stop button (handle_user_input); a run started from the
    # refine panel shows its status and Cancel inside that panel (handle_pending_state), right where it was started.
    if processing and not queued_query and not st.session_state.get("pending_run"):
        st.markdown(processing_markup(), unsafe_allow_html=True)
        if st.button("⏹ Cancel Request", type="secondary", key="stop_btn_global"):
            _cancel_running_request()

    deferred_run = handle_pending_state(machines, db_range)

    # Native inline input on the welcome screen; native pinned input in a conversation. The question is taken in
    # the input's submit callback, which Streamlit runs BEFORE the script: the very first redraw after Enter
    # already shows the question, "Working on it…" and a disabled input (no extra pass showing the old screen).
    # While a picker is open (period, machine-wise / plant-wide, measure, other parameters) the input is locked:
    # the picker is answered with its own buttons, and Cancel closes it and unlocks the input.
    picker_open = _picker_open()
    locked = processing or picker_open
    if is_welcome:
        with st.container(key="welcome_composer"):
            st.chat_input(PICKER_OPEN_PLACEHOLDER if picker_open else "Ask about your operations…", disabled=locked,
                          key="welcome_input", on_submit=_queue_submitted_question, args=("welcome_input",))
            st.caption("Your questions. Your operational data. One conversation.")
    else:
        st.chat_input(PICKER_OPEN_PLACEHOLDER if picker_open else "Ask a follow-up or explore something new…",
                      disabled=locked, key="conversation_input",
                      on_submit=_queue_submitted_question, args=("conversation_input",))

    if deferred_run:
        deferred_run()          # Run Analysis: the input above is already drawn disabled

    if queued_query:
        # cleared before the call so an interrupted run (Stop, page reload) is never re-run
        st.session_state.queued_query = None
        handle_user_input(queued_query, machines, db_range)


if __name__ == "__main__":
    try:
        main()
    finally:
        # also after st.rerun()/st.stop(): the newest messages are kept for a page reload (F5)
        remember_session()
        if _SIGN_IN_COVER is not None:
            _SIGN_IN_COVER.empty()          # the whole first page is drawn: show it in one piece
