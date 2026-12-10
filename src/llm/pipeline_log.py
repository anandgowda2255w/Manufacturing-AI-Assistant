"""The AI Pipeline console log of one chat request: stage timings, resolved parameters, selected function."""
from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, List, Optional, Sequence
from llm.function_schemas import FUNCTION_SCHEMAS
from llm.function_selector import _has_contextual_reference
from llm.llm_handler import reset_llm_profiles
from importlib import import_module


def _core():
    """llm.assistant, looked up at call time: shared pipeline helpers live (and are patched in tests) there."""
    return import_module("llm.assistant")

@contextmanager
def _stage(label, pipeline_key=None):
    """
    PERFORMANCE INSTRUMENTATION ONLY - wraps a block of code, prints how
    long it took as "[TIMING] <label>: X.XXXs" immediately when the block
    finishes, and re-raises any exception unchanged. Never alters control
    flow, return values, or error handling of the wrapped code - purely
    for measuring where time actually goes (query classification, intent
    routing, backend execution, prompt creation, LLM calls, response
    parsing, total request time) so bottlenecks can be identified from
    the console/server logs, the same diagnostic behaviour this project
    had before the schema/LLM migration.

    When pipeline_key is given, the duration is ALSO recorded into this
    request's timing dict (see _pipeline_add_timing) so the final total
    printed in _print_timing() at the end of process_query() stays
    accurate; this is purely additive bookkeeping and never suppresses
    the per-stage [TIMING] line above.
    """
    start = time.perf_counter()
    try:
        progress.stage(label)                 # the live status line ("Getting data from FactoryDB…"); no-op otherwise
    except Exception:
        pass
    try:
        yield
    finally:
        elapsed = time.perf_counter() - start
        print(f"[TIMING] {label}: {elapsed:.3f}s")
        if pipeline_key:
            _pipeline_add_timing(pipeline_key, elapsed)


# AI PIPELINE LOGGING
# Exactly one consolidated block is printed to the console per
# process_query() call, holding only what the product spec asks for:
# User Query, Detected Intent, Detected Metric, Detected Scope, Selected
# Function, Raw Parameters, Resolved Parameters, Validation Result, and a
# Timing breakdown (Router LLM / Backend / Response LLM / Total Execution
# Time). This replaces the previous scattered prompt dumps, per-call
# character/token counts, and multiple partial "AI Pipeline"/"AI Function
# Selection" blocks printed at different points in the request.
# Implemented with a contextvar rather than threading a log object through
# every helper's signature: process_query() starts a fresh context, the
# helpers below fill it in as the request progresses through routing,
# validation, and response generation, and process_query()'s finally
# block prints it exactly once before returning. contextvars are
# per-thread/per-async-task, so concurrent requests (e.g. separate
# Streamlit sessions) never share or clobber each other's log state.

_pipeline_ctx = contextvars.ContextVar("pipeline_ctx", default=None)


def _pipeline_start():
    """Begin a fresh AI Pipeline log for one process_query() call."""
    _pipeline_ctx.set({"timing": {}, "_start_time": time.perf_counter()})
    reset_llm_profiles()


def _pipeline_set(**fields):
    """Record/overwrite fields on the current request's AI Pipeline log. No-op if no pipeline is active."""
    ctx = _pipeline_ctx.get()
    if ctx is None:
        return
    ctx.update(fields)


def _pipeline_add_timing(label, seconds):
    ctx = _pipeline_ctx.get()
    if ctx is None:
        return
    ctx["timing"][label] = seconds


# function_name -> (metric family, scope) purely for the "Detected
# Metric"/"Detected Scope" log fields - display-only, never used for
# routing. requested_metric (when set on the arguments) overrides the
# metric shown here so a single OEE sub-metric query logs as e.g.
# "performance" instead of the generic "oee". Derived from FUNCTION_SCHEMAS'
# own "metric"/"scope" fields (llm/function_schemas.py) - not hand-maintained
# here.
_FUNCTION_METRIC = {schema["name"]: schema["metric"] for schema in FUNCTION_SCHEMAS}
_FUNCTION_SCOPE = {schema["name"]: schema["scope"] for schema in FUNCTION_SCHEMAS}


def _detect_metric_and_scope(function_name, arguments):
    arguments = arguments or {}
    metric = arguments.get("requested_metric") or _FUNCTION_METRIC.get(function_name)
    scope = _FUNCTION_SCOPE.get(function_name)
    return metric, scope


_MACHINE_PARAM_KEYS = ("machine_id",)
_PARAMETER_DISPLAY_ORDER = ("machine_id", "machine_ids", "start_date", "end_date", "requested_metric")

# Query-level intent (see _detect_query_intent, defined further below) only
# ever affects response wording, never routing - but it's what the console
# log's "Intent" field means for a manufacturing query (Yes/No vs
# Information vs Action/Advice). For anything that never reached a
# backend function (small talk, out-of-scope, gibberish, ...), the log
# falls back to the route-level classification instead.
_QUERY_INTENT_LABELS = {"yes_no": "Yes/No", "action_advice": "Action/Advice", "information": "Information"}
_ROUTE_INTENT_LABELS = {
    "conversational": "Conversational", "gibberish": "Gibberish", "incomplete": "Incomplete",
    "out_of_scope": "Out of Scope", "multi_analytics": "Multi Analytics",
}


def _pipeline_machines(ctx):
    params = ctx.get("resolved_parameters") or ctx.get("raw_parameters") or {}
    machines = [params[k] for k in _MACHINE_PARAM_KEYS if params.get(k)]
    machine_ids = params.get("machine_ids")
    if machine_ids:
        machines.extend(str(m) for m in machine_ids)
    return ", ".join(machines) if machines else None


def _pipeline_parameter_source_lines(ctx):
    """
    Debug-only breakdown of WHERE each machine parameter's value came
    from, so context-contamination (a stale machine carried over from a
    previous turn) is immediately visible in the console log rather than
    silently merged in. A value is:
      - current_query          : it's textually present in the CURRENT
                                  message itself.
      - conversation_context    : it's NOT in the current message, but
                                  the current message contains an
                                  explicit backward reference ("it",
                                  "that machine", "which one", ...) that
                                  legitimately licenses reusing it.
      - default/uncorroborated  : neither of the above - this would be
                                  exactly the contamination bug pattern,
                                  and should never appear if the guards
                                  in llm/function_selector.py are working.
    """
    query = ctx.get("user_query") or ""
    params = ctx.get("resolved_parameters") or ctx.get("raw_parameters") or {}
    machine_params = {k: params[k] for k in _MACHINE_PARAM_KEYS if params.get(k)}
    machine_ids = params.get("machine_ids")
    if not machine_params and not machine_ids:
        return None

    current_machines = {
        str(m).upper() for m in _core().extract_machine_mentions(query, allow_fallback_span=False)
    }
    # "conversation_context" only when a follow-up rule really took the machines from the conversation: a
    # back-reference in the wording alone ("among them") does not mean the machines came from it
    contextual = _has_contextual_reference(query) and bool(ctx.get("selection_context"))
    every_machine = bool(params.get("all_authorized_machines"))

    lines = []
    for key, value in machine_params.items():
        if str(value).upper() in current_machines:
            source = "current_query"
        elif contextual:
            source = "conversation_context"
        else:
            source = "default/uncorroborated"
        lines.append(f"  {key}: {value} [source={source}]")

    if machine_ids:
        ids_upper = {str(m).upper() for m in machine_ids}
        if ids_upper & current_machines:
            source = "current_query"
        elif every_machine:
            source = "default/all authorized machines"
        elif contextual:
            source = "conversation_context"
        else:
            source = "default/uncorroborated"
        lines.append(f"  machine_ids: {', '.join(str(m) for m in machine_ids)} [source={source}]")

    return "\n".join(lines)


def _pipeline_intent_label(ctx):
    route_intent = ctx.get("intent")
    if route_intent == "manufacturing":
        # _detect_query_intent is defined later in this module (used to
        # pick the response's answer-style rule); reused here purely for
        # the log label, so the two never fall out of sync.
        return _QUERY_INTENT_LABELS.get(_core()._detect_query_intent(ctx.get("user_query") or ""), "Information")
    return _ROUTE_INTENT_LABELS.get(route_intent, (route_intent or "-").title())


def _format_parameters(params):
    if not params:
        return "(none)"
    parts = []
    for key in _PARAMETER_DISPLAY_ORDER:
        value = params.get(key)
        if value in (None, ""):
            continue
        if isinstance(value, (list, tuple)):
            parts.append(f"{key}={','.join(str(v) for v in value)}")
        else:
            parts.append(f"{key}={value}")
    return ", ".join(parts) if parts else "(none)"


def _format_status(ctx):
    errors = ctx.get("errors")
    if errors:
        return f"Error: {errors}"
    value = ctx.get("validation_result")
    if not value:
        return "Valid"
    text = str(value)
    return text[0].upper() + text[1:]


def _print_ai_pipeline():
    """
    Print the compact diagnostic block exactly once per request,
    immediately once routing, parameter extraction/resolution, and
    validation have finished - i.e. as soon as the request's fate
    (execute / ask for more info / refuse / error) is decided, and
    strictly BEFORE any backend function executes or any response LLM
    call is made. Every response-building helper in this module
    (_error_response, _non_manufacturing_response, _needs_params_response,
    _scope_selection_response, _check_same_machine, and the top of
    _execute_and_respond) calls this right before it returns, so the
    block always appears at the right point in the console regardless of
    which branch a given request takes. A ctx flag guards against ever
    printing the block twice for the same request (no duplicate logs).

    Restored (in this compact, non-full-prompt form) from the
    pre-schema-migration version of this file: plain "LABEL:\\nvalue"
    lines rather than a decorative "====" block, since this is console
    debugging output only, never shown in the chat UI.
    """
    ctx = _pipeline_ctx.get()
    if ctx is None or ctx.get("_pipeline_printed"):
        return
    ctx["_pipeline_printed"] = True

    missing = ctx.get("missing_parameters") or []

    print(f"\nUSER QUERY:\n{ctx.get('user_query') or '-'}")
    print(f"\nINTENT:\n{ctx.get('intent') or '-'}")
    print(f"\nSELECTED FUNCTION:\n{ctx.get('function_name') or '-'}")
    print(f"\nEXTRACTED PARAMETERS (raw):\n{ctx.get('raw_parameters') or {}}")
    print(f"\nEXTRACTED PARAMETERS (resolved):\n{ctx.get('resolved_parameters') or {}}")
    context_lines = _pipeline_parameter_source_lines(ctx)
    if context_lines:
        print(f"\nCONTEXT PARAMETERS USED:\n{context_lines}")
    print(f"\nMISSING PARAMETERS:\n{missing}")
    if ctx.get("errors"):
        print(f"\nERRORS:\n{ctx.get('errors')}")


def _print_ai_function_selection(function_name, parameters):
    """
    Print the compact "Selected Function"/"Parameters" lines once, right
    after the backend function has actually executed - separate from,
    and always after, the pipeline block above. Only reached on the path
    where a backend function actually runs, so this never duplicates for
    requests that were refused/errored/needed more params. Restored (in
    compact form) from the pre-schema-migration version of this file.
    """
    print(f"\nSelected Function: {function_name or '-'}")
    if parameters:
        print("Parameters:")
        for key, value in parameters.items():
            if value is not None:
                print(f"  {key:<15}: {value}")


def _print_timing():
    """
    Print the final "[TIMING] Total execution time" line exactly once, at
    the very end of process_query(), once the whole request (routing,
    backend execution, and response generation) has completed. Every
    other stage already printed its own [TIMING] line live, as it
    finished, via _stage() above - this is only the grand total, matching
    the pre-schema-migration console output.
    """
    ctx = _pipeline_ctx.get()
    if ctx is None:
        return
    timing = ctx.get("timing", {})
    print(f"[TIMING] Total execution time: {timing.get('Total Execution Time', 0.0):.3f}s")


def _log_backend_field_count(compact_text):
    """
    DIAGNOSTIC LOGGING ONLY - print how many backend analytics fields
    actually made it into the response prompt (one per non-empty
    "Label: value" line in the compacted text). Restored from the
    pre-schema-migration version of this file; the character/token count
    of the prompt itself is logged separately by llm_handler.ask_llm()
    right before the request goes out (see [LLM REQUEST] below) - this is
    the one extra piece of diagnostic info only this layer knows.
    """
    field_count = sum(1 for line in compact_text.splitlines() if ": " in line)
    print(f"Backend Fields Included: {field_count}")

# -- live progress: the status line and the parts of a mixed question shown when ready ----------------------------
# The pipeline reports its stages here (see _stage) and the app listens for the duration of one request
# ("Understanding your question…", "Getting OEE for HMC-2…", "Writing the answer…"). Without a listener every call
# is a no-op, so the pipeline, tests and scripts behave exactly as before; a failing listener never breaks a request.
_progress_log = logging.getLogger(__name__)
_progress_listener: contextvars.ContextVar = contextvars.ContextVar("mfgai_progress_listener", default=None)
_progress_part_label: contextvars.ContextVar = contextvars.ContextVar("mfgai_progress_part", default=None)

# pipeline stage (_stage label) -> what the user sees; stages not listed are too short to show
PROGRESS_STAGE_TEXT = {
    "Query Classification": "Understanding your question…",
    "Router": "Understanding your question…",
    "Parameter Resolution: dates": "Working out the machine and period…",
    "Result Formatting and Response Generation": "Writing the answer…",
    "Answer wording": "Writing the answer…",
    "Response LLM": "Writing the answer…",
}


class _Progress:
    """``progress.listen(callback)`` for one request; the pipeline calls ``stage`` / ``doing`` / ``say`` /
    ``part_ready``; ``part(label)`` prefixes the stage texts of one part of a mixed question."""

    @staticmethod
    @contextlib.contextmanager
    def listen(callback: Callable[[dict], None]):
        """Send this request's progress events to ``callback`` (also from the worker threads of parallel parts)."""
        token = _progress_listener.set(callback)
        try:
            yield
        finally:
            _progress_listener.reset(token)

    @staticmethod
    @contextlib.contextmanager
    def part(label: str):
        """Stage texts inside this block are prefixed with the part's name ("OEE: getting data…")."""
        token = _progress_part_label.set(label)
        try:
            yield
        finally:
            _progress_part_label.reset(token)

    @staticmethod
    def _emit(event: dict) -> None:
        callback = _progress_listener.get()
        if callback is None:
            return
        try:
            callback(event)
        except Exception:
            _progress_log.debug("progress listener failed", exc_info=True)

    @staticmethod
    def _with_part(text: str) -> str:
        label = _progress_part_label.get()
        return f"{label}: {text[0].lower()}{text[1:]}" if label and text else text

    @classmethod
    def stage(cls, pipeline_label: str) -> None:
        text = PROGRESS_STAGE_TEXT.get(pipeline_label)
        if text:
            cls._emit({"kind": "stage", "text": cls._with_part(text)})

    @classmethod
    def doing(cls, text: str) -> None:
        """A status text of the caller's own, prefixed with the part it belongs to (if any)."""
        cls._emit({"kind": "stage", "text": cls._with_part(text)})

    @classmethod
    def say(cls, text: str) -> None:
        """A status text of the caller's own ("Answering 3 parts…")."""
        cls._emit({"kind": "stage", "text": text})

    @classmethod
    def part_ready(cls, label: str, question: str, response: Optional[dict]) -> None:
        """One part of a mixed question is answered: shown at once, before the slower parts finish."""
        cls._emit({"kind": "part", "label": label, "question": question, "response": response or {}})

    @staticmethod
    def active() -> bool:
        return _progress_listener.get() is not None


progress = _Progress()

# -- independent parts of one question, run at the same time --------------------------------------------------
# Run the independent parts of one question at the same time.
#
# A question with several parts (OEE of HMC-2 and downtime of VC-9, or a list of measures) used to answer them one
# after the other, so the wait was the sum of the parts. The parts do not depend on each other, so they run on a few
# worker threads and the wait is about the slowest part. Results come back in the order the parts were asked; an error
# in a part is raised exactly as if the parts had run one by one.
#
# Each worker runs in a copy of the caller's context (the request's pipeline log and settings snapshot are context
# variables). Database reads stay safe: the FactoryDB repository serialises use of its connection and opens extra
# connections for parallel readers (factory_data/postgres_repository.py).
#
# MFGAI_PARALLEL_PARTS=off runs the parts one by one again; MFGAI_PARALLEL_PARTS_MAX sets the worker count
# (default 6, the most parts a question may have).
def _parallel_enabled() -> bool:
    return os.environ.get("MFGAI_PARALLEL_PARTS", "on").strip().lower() not in ("off", "0", "false", "no")


def _parallel_max_workers() -> int:
    try:
        return max(1, min(8, int(os.environ.get("MFGAI_PARALLEL_PARTS_MAX", "6"))))
    except ValueError:
        return 6


_thread_hooks: List[Callable[[], Callable[[Callable], Callable]]] = []


def add_thread_hook(hook: Callable[[], Callable[[Callable], Callable]]) -> None:
    """Register ``hook``: called in the submitting thread, it returns a wrapper applied to every task, e.g. the app
    attaching its Streamlit page context so a part can update the live status line from its worker thread."""
    if hook not in _thread_hooks:
        _thread_hooks.append(hook)


def _wrapped(task):
    for hook in _thread_hooks:
        try:
            task = hook()(task)
        except Exception:
            pass
    return task


def run_all(tasks: Sequence[Callable[[], Any]]) -> List[Any]:
    """Call every task (no arguments) and return their results in order."""
    tasks = list(tasks)
    if len(tasks) < 2 or not _parallel_enabled():
        return [task() for task in tasks]
    workers = min(_parallel_max_workers(), len(tasks))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mfgai-part") as pool:
        futures = [pool.submit(contextvars.copy_context().run, _wrapped(task)) for task in tasks]
        return [f.result() for f in futures]
