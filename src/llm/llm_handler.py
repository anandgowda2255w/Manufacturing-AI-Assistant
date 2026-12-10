import re
import time
import contextvars
import os
import ollama
import requests

MODEL_NAME = "llama3.2:3b"

# [LLM PROFILE] capture - per-call Ollama timing/profile metadata (model,
# load time, prompt eval time, generation time, tokens/sec, whether the
# num_predict cap was hit, Ollama's own total_duration, and the measured
# wall-clock time of the call), restored for console debugging.
# ask_llm()'s return contract (a plain text string) is unchanged - the
# profile is recorded into a contextvar-backed bucket instead, so callers
# that just want the text keep working exactly as before, while
# assistant.py's console log can pull the accumulated profiles for this
# request via get_llm_profiles() and print them once at the end.
_llm_profiles_var: contextvars.ContextVar = contextvars.ContextVar("llm_profiles", default=None)


def reset_llm_profiles() -> None:
    """Start a fresh [LLM PROFILE] bucket for one process_query() request."""
    _llm_profiles_var.set([])


def get_llm_profiles() -> list:
    bucket = _llm_profiles_var.get()
    return list(bucket) if bucket else []


def _record_llm_profile(label, part, wall_clock_seconds, num_predict=None):
    bucket = _llm_profiles_var.get()
    if bucket is None:
        return

    def _ms(nanoseconds):
        return (nanoseconds or 0) / 1_000_000

    eval_count = part.get("eval_count") or 0
    eval_duration_ns = part.get("eval_duration") or 0
    tokens_per_sec = (eval_count / (eval_duration_ns / 1_000_000_000)) if eval_duration_ns else 0.0
    cap = num_predict if num_predict is not None else DEFAULT_OPTIONS["num_predict"]

    bucket.append({
        "label": label,
        "model": part.get("model") or MODEL_NAME,
        "model_load_time_ms": _ms(part.get("load_duration")),
        "prompt_eval_time_ms": _ms(part.get("prompt_eval_duration")),
        "generation_time_ms": _ms(part.get("eval_duration")),
        "tokens_per_sec": tokens_per_sec,
        "hit_num_predict_cap": eval_count >= cap,
        "ollama_total_time_ms": _ms(part.get("total_duration")),
        "wall_clock_time_ms": wall_clock_seconds * 1000,
    })

# HTML SANITIZATION: the model occasionally emits raw HTML (most often
# <br> line breaks, sometimes <p> paragraphs) instead of plain-text
# newlines/Markdown, even though it is only ever asked for prose. The
# chat UI renders replies with st.markdown(..., unsafe_allow_html=False)
# (the safe default - flipping that on app-wide just to accommodate the
# model would be a much bigger change in blast radius, and would let any
# future LLM output inject arbitrary HTML), which shows an unrecognized
# tag as literal text, e.g. a user sees "<br>" instead of a line break.
# Converting the tags to their plain-text/Markdown equivalent here - once,
# at the single choke point every LLM call already passes through - fixes
# every caller (streamed tokens and the final concatenated reply) without
# touching the prompts, the callers, or the render layer.
_BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_P_CLOSE_TAG_RE = re.compile(r"</p\s*>", re.IGNORECASE)
_P_OPEN_TAG_RE = re.compile(r"<p\s*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")


def _sanitize_html(text):
    """
    Replace known line-break/paragraph tags with their plain-text
    equivalent, then strip any other stray HTML tag as a safety net so
    nothing raw ever reaches the UI. Applied to the cumulative text on
    every streamed chunk (not just the newly-arrived token), so a tag
    split across two chunks - e.g. "<b" then "r>" - is still caught
    once both pieces have arrived.
    """
    if not text:
        return text
    text = _BR_TAG_RE.sub("\n\n", text)
    text = _P_CLOSE_TAG_RE.sub("\n\n", text)
    text = _P_OPEN_TAG_RE.sub("", text)
    text = _ANY_TAG_RE.sub("", text)
    return text

# PERFORMANCE: generation options shared by every call.
# These do not change WHAT the model is asked to do (prompts are untouched)
# or the structure of any response - only how the Ollama call itself is
# configured. Every request now makes exactly ONE LLM call (summary + key
# findings + recommendation combined) over a short, field-pruned prompt, so
# the settings below are tuned for that: small input, small output.
# - num_predict: hard cap on generated tokens. The Response LLM's answer
#   now includes both the factual explanation AND a short, LLM-generated
#   "Recommendation:" section in the same single call (see
#   llm/assistant.py's generate_response/_parse_combined_reply) - grounded
#   strictly in the backend facts it was given, never invented.
#   Raised from a prior 110 -> 200 after live use showed 110 was too
#   tight and produced mid-sentence cutoffs (e.g. compare-machine replies
#   citing several decimal percentages like "93.74%"/"86.15%" - each such
#   number tokenizes into several small tokens, so a metric-dense 2-4
#   sentence answer runs the model much closer to a plain-prose token cap
#   than the sentence count alone suggests). 200 gives that case
#   realistic headroom while still being well below the model's default
#   and far below "no cap". This is deliberately paired with, not a
#   substitute for, the deterministic completeness check in
#   llm/assistant.py's _finalize_complete_summary - that guarantees the
#   final summary always ends on a whole sentence even on the rare call
#   that still hits this cap, so a cutoff can never reach the user
#   regardless of the underlying cause (cap, stream interruption, etc).
#   [LLM PROFILE] logs whether a given call actually hit this cap
#   (eval_count >= num_predict) so that is never just an assumption.
# - temperature: lowered from Ollama's 0.8 default to 0.2. This is
#   factual/analytical business writing, not creative writing - a lower
#   temperature produces more focused, consistent completions that reach a
#   stop token sooner.
# - top_p: narrows sampling to the most likely tokens (nucleus sampling).
#   Paired with the low temperature, this keeps generation on the most
#   probable/direct continuation instead of exploring less likely phrasing,
#   which also tends to reach a stop token sooner.
# - repeat_penalty: discourages the model from repeating the same phrase
#   or looping (a known failure mode on small models that otherwise burns
#   tokens - and time - restating itself).
# - num_ctx: the context window the model allocates and attends over on
#   every call. These options are shared by every ask_llm() caller in the
#   app - including function_selector.py's parameter-extraction prompt,
#   which (function list + machine alias table + rules) runs to roughly
#   800 tokens on its own before the response is even generated. 2048
#   comfortably covers that plus its JSON reply, and the response-
#   generation prompts (built from compact, field-pruned summaries) are
#   far smaller still. This is already well below the model's own default
#   context window, so it's a real reduction in per-call KV-cache setup
#   work - just not pushed so low it risks silently truncating the larger
#   prompt.
# None of this changes the CONTENT sent to the model or the response
# format expected back - only removes unnecessary generation overhead.
DEFAULT_OPTIONS = {
    "num_predict": 200,
    "temperature": 0.2,
    "top_p": 0.9,
    "repeat_penalty": 1.05,
    "num_ctx": 2048,
}

# PERFORMANCE: the single "Response" call (llm/assistant.py generate_response)
# now also produces a short, data-driven Recommendation line for every
# manufacturing analytics query, in addition to the factual analysis - still
# in the same one call, never a second LLM round trip. That modestly larger
# expected output needs a little more headroom than the plain-analysis cap
# above, so RESPONSE_OPTIONS raises num_predict from 200 -> 260 for ONLY
# that call. Every other caller (router classification, function-selector
# parameter extraction) keeps the unchanged, already-tuned DEFAULT_OPTIONS
# cap, since neither of those outputs grew - this is a deliberately
# narrow, additive change, not a blanket increase.
RESPONSE_OPTIONS = {**DEFAULT_OPTIONS, "num_predict": 360}

# PERFORMANCE: keep the model resident in memory for the whole session
# instead of letting Ollama unload it after its default idle window.
# Reloading a 3B model from disk costs several seconds on its own - paying
# that cost mid-conversation (e.g. after a short pause between user
# messages, or between the summary and recommendations calls) is pure
# waste for an app that makes multiple LLM calls per turn.
KEEP_ALIVE = "30m"

# PERFORMANCE: reuse a single client instead of letting each call implicitly
# create its own. Avoids repeating connection setup on every request - cheap
# compared to generation time, but free to fix and adds up over a session
# with many calls.
def _ollama_timeout_seconds():
    """Return the bounded transport timeout shared with provider configuration."""
    try:
        timeout = float(os.environ.get("MFG_OLLAMA_TIMEOUT_SECONDS", "30"))
    except (TypeError, ValueError):
        timeout = 30.0
    return min(300.0, max(1.0, timeout))


_client = ollama.Client(timeout=_ollama_timeout_seconds())


def _log_request_diagnostics(prompt, label, options):
    """
    DIAGNOSTIC LOGGING ONLY - printed before every single LLM request so a
    slow or oversized call can be traced back to its config (model,
    options, prompt size) without dumping the full prompt text to the
    console. Restored (in compact form, minus the old full-prompt dump)
    from the pre-schema-migration version of this file for console
    debugging; never affects the request sent to Ollama or the value
    returned by ask_llm().
    """
    chars = len(prompt)
    est_tokens = max(1, chars // 4)
    print(f"\n[LLM REQUEST] LLM call ({label})")
    try:
        from llm.providers import _build_provider_configs, active_provider_order
        configs = _build_provider_configs()
        configured = [configs[p] for p in active_provider_order() if configs[p].configured]
        if configured:
            primary = configured[0]
            print(f"Provider: {primary.name}")
            print(f"Model: {primary.model}")
            if len(configured) > 1:
                chain = " -> ".join(f"{c.name}:{c.model}" for c in configured)
                print(f"Fallback Chain: {chain}")
        else:
            print(f"Provider: ollama")
            print(f"Model: {MODEL_NAME}")
    except Exception:
        print(f"Model: {MODEL_NAME}")
    print(f"Options: {options}")
    print(f"Prompt Character Count: {chars}")
    print(f"Estimated Token Count: {est_tokens}")
    print(f"Total Prompt Size: {chars} characters (~{est_tokens} tokens)")


def _log_profile(label, wall_seconds, final_chunk, num_predict):
    """
    DIAGNOSTIC LOGGING ONLY - breaks down exactly where the time in one
    LLM call went, using Ollama's own per-request stats (returned on the
    final streamed chunk). Restored from the pre-schema-migration version
    of this file; purely additive console output, never affects control
    flow or the value returned by ask_llm().
    """
    final_chunk = final_chunk or {}
    ns = lambda key: final_chunk.get(key, 0) or 0
    load_s = ns("load_duration") / 1e9
    prompt_eval_s = ns("prompt_eval_duration") / 1e9
    prompt_eval_count = ns("prompt_eval_count")
    eval_s = ns("eval_duration") / 1e9
    eval_count = ns("eval_count")
    total_ollama_s = ns("total_duration") / 1e9
    tokens_per_sec = (eval_count / eval_s) if eval_s > 0 else 0.0
    unaccounted_s = max(0.0, wall_seconds - total_ollama_s)

    print(f"\n[LLM PROFILE] LLM call ({label})")
    print(f"  Model load time........: {load_s:.3f}s"
          + ("  <-- model was reloaded!" if load_s > 0.5 else " (resident, no reload)"))
    print(f"  Prompt eval time.......: {prompt_eval_s:.3f}s  ({prompt_eval_count} prompt tokens)")
    print(f"  Generation time........: {eval_s:.3f}s  ({eval_count} tokens generated)")
    print(f"  Tokens/sec.............: {tokens_per_sec:.1f}")
    print(f"  Hit num_predict cap....: {'yes' if eval_count and eval_count >= num_predict else 'no'}")
    print(f"  Ollama-reported total..: {total_ollama_s:.3f}s")
    print(f"  Wall-clock (this call).: {wall_seconds:.3f}s")
    print(f"  Unaccounted/transport..: {unaccounted_s:.3f}s"
          + ("  <-- bottleneck is NOT inference" if unaccounted_s > 1.0 else ""))


def check_ollama_status():
    """Returns True if Ollama is running and the model is available."""
    try:
        response = requests.get("http://localhost:11434/api/tags", timeout=3)
        if response.status_code == 200:
            models = response.json().get("models", [])
            model_names = [m.get("name", "") for m in models]
            return any(MODEL_NAME in name for name in model_names)
        return False
    except Exception:
        return False


def ask_llm(prompt, label="LLM call", on_token=None, options=None):
    """
    Send a single-turn prompt to the model and return its reply text.
    Same external contract as before this module gained multi-provider
    fallback (same input, same return value, still raises on total
    failure) - every existing caller (llm/router.py, llm/assistant.py)
    works completely unchanged.

    Internally this now goes through llm.providers.call_with_fallback():
    Groq -> Ollama/llama3.2:3b, in that fixed order
    (see llm/providers.py for the independent per-provider configuration,
    bounded retries, and health/usage/latency tracking). A deployment
    with no Groq API key configured (the situation this
    project ships in today) skips straight to Ollama, exactly as before
    this module existed - nothing about the Ollama-only behavior changed.

    on_token: optional callback invoked with the cumulative/final text as
    it arrives, e.g. `on_token=lambda text: placeholder.markdown(text)` -
    called incrementally, token by token, when Ollama answers (unchanged
    streaming behavior); called once with the complete text when a
    remote provider (Groq) answers, since its REST API
    used here are not currently wired for token-level streaming (see
    llm/providers.py's module docstring for why that's an honest,
    disclosed limitation rather than a hidden one).

    options: optional generation-options override for this call only.
    Omitting it uses the shared DEFAULT_OPTIONS, exactly as before.

    `label` identifies the call for the console pipeline log and for
    per-provider request tracking; it never affects the request sent to
    any provider or the value returned.
    """
    _log_request_diagnostics(prompt, label, options or DEFAULT_OPTIONS)
    from llm.providers import call_with_fallback
    return call_with_fallback(
        [{"role": "user", "content": prompt}], label=label, on_token=on_token, options=options,
    )

