"""
perf_logger.py — lightweight performance-timing helper.

PURPOSE
-------
Requirement #10 asks for timing visibility into every stage of a single
process_query() call (intent detection, parameter extraction, backend
execution, prompt generation, the two LLM calls, response parsing, and
the end-to-end total) WITHOUT touching business logic, changing any
function's return value, or changing any function signature that other
modules/tests already depend on.

A contextvars-based accumulator is used instead of threading a
"timings" dict through every function call:
  - contextvars are isolated per async task / call stack, so concurrent
    Streamlit/FastAPI requests never mix up each other's timings.
  - Call sites only need to wrap the code they want measured in
    `with perf.track("stage_name"):` — no signatures change, so this is
    purely additive and cannot introduce a functional regression.

USAGE
-----
    from llm.perf_logger import track, record, start_tracking, log_summary

    start_tracking()                       # call once at the top of a request
    with track("summary_llm_call"):
        reply = ask_llm(prompt)
    ...
    log_summary()                          # prints the breakdown once, at the end

`record(stage, seconds)` is provided for stages that already measure
their own elapsed time (e.g. backend execution already does
`elapsed = time.time() - start`) so that value is *reused* instead of
timed a second time.
"""

import time
import contextvars
from contextlib import contextmanager

# One dict of {stage_name: cumulative_seconds} per logical "request"
# (a single process_query() call). Using a ContextVar (rather than a
# module-level global) means nothing leaks between concurrent requests.
_timings_var: contextvars.ContextVar = contextvars.ContextVar("perf_timings", default=None)


def start_tracking() -> None:
    """Reset the timing bucket for a new top-level request."""
    _timings_var.set({})


def _bucket() -> dict:
    bucket = _timings_var.get()
    if bucket is None:
        # Never crash a request just because start_tracking() wasn't
        # called first (e.g. a stray direct call to an inner function
        # during a test) — lazily create the bucket instead.
        bucket = {}
        _timings_var.set(bucket)
    return bucket


def record(stage: str, seconds: float) -> None:
    """Add an already-measured duration to `stage` (avoids re-timing)."""
    bucket = _bucket()
    bucket[stage] = bucket.get(stage, 0.0) + max(seconds, 0.0)


@contextmanager
def track(stage: str):
    """Context manager: times the wrapped block and adds it to `stage`."""
    t0 = time.perf_counter()
    try:
        yield
    finally:
        record(stage, time.perf_counter() - t0)


def get_timings() -> dict:
    return dict(_bucket())


def log_summary(prefix: str = "PERFORMANCE BREAKDOWN") -> None:
    """Print the collected per-stage timings for this request (ms)."""
    timings = _bucket()
    if not timings:
        return
    line = "=" * 40
    print(f"\n{line}\n{prefix}\n{line}")
    total = timings.get("total_execution_time")
    for stage, elapsed in timings.items():
        if stage == "total_execution_time":
            continue
        print(f"  {stage:<26}: {elapsed * 1000:8.1f} ms")
    if total is not None:
        print(f"  {'-' * 26}")
        print(f"  {'total_execution_time':<26}: {total * 1000:8.1f} ms")
    print(line)
