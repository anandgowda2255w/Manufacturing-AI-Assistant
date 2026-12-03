"""
llm/providers.py — the Manufacturing Assistant's OWN, independent
multi-provider LLM fallback manager.

Fallback order (set per deployment in MFG_LLM_PROVIDERS, never per request;
default when unset):

    Groq -> Ollama/llama3.2:3b

Providers: groq, openai_compat (any OpenAI chat-completions endpoint: OpenAI,
Azure OpenAI, Vertex AI / Bedrock OpenAI-compatible endpoints, vLLM, LiteLLM
proxy, company gateways), custom (the client's own function named by
MFG_CUSTOM_PROVIDER), ollama. Example: MFG_LLM_PROVIDERS=openai_compat,ollama

This module is deliberately self-contained: it imports nothing from any
other project (there is no RAG/Engineering Intelligence Hub module
anywhere in this codebase to share code with), and every one of its
environment variable names is prefixed MFG_ specifically so that running
this Manufacturing Assistant alongside a separate project that also
happens to use Groq or Ollama can never collide on configuration -
each project's provider credentials, model choice, timeouts and retry
counts are entirely its own. Nothing here is exposed as a shared/importable
singleton for another project to reach into either - the only public
surface is call_with_fallback() and the read-only stats getters below.

WHAT THIS MODULE DOES NOT DO
-----------------------------
- It does not decide WHAT to ask the model - callers (llm/router.py,
  llm/assistant.py) build the full prompt/messages exactly as before;
  this module only decides WHICH provider answers it and how failures
  are retried/escalated. Conversation history, machine-scope, and every
  other piece of context is already baked into the prompt text by the
  caller before it ever reaches this module, so which provider ends up
  answering has no way to reset or corrupt that context - there is
  nothing provider-specific for it to live in.
- It does not perform authorization. Authorization (backend/authorization.py)
  is deterministic, non-LLM code that runs in llm/assistant.py entirely
  separately from any ask_llm() call - switching providers mid-conversation
  cannot bypass it because no authorization decision is ever made here,
  by any provider.
- It does not change the JSON/text contract the router/response prompts
  ask for. The prompt itself specifies the expected output shape; that
  is identical regardless of which provider executes it. (What genuinely
  differs between providers is instruction-following QUALITY, not the
  contract - a weaker fallback model may occasionally reply with less
  precise JSON. That is a model-capability caveat, not an architecture
  gap, and is documented in the project report rather than hidden here.)

VERIFICATION STATUS (be honest about this whenever reporting on it)
---------------------------------------------------------------------
This sandbox's network allowlist covers only package registries and
GitHub - it has no route to api.groq.com or a local Ollama daemon. NEITHER provider can
be live-verified from here, Ollama included. Everything in this module is
verified by: (a) unit tests that mock the HTTP layer (requests.post) to
simulate each provider's real success/timeout/error response shapes, and
(b) static inspection (no hardcoded keys, independent env vars, bounded
retries). It has never made a real network call to any of these
providers. Treat any claim beyond that as unverified until it is
actually run against live credentials outside this environment.
"""

import os
import time
import importlib
import contextvars
from urllib.parse import urlsplit, urlunsplit

import requests
from dotenv import load_dotenv

# Load local .env configuration when present. Real credentials are never
# committed or packaged; .env.example is the safe template shipped with the project.
load_dotenv()

# Independent configuration - every value is read from its own MFG_-
# prefixed environment variable, never hardcoded, never shared with any
# other module/project. A provider with no API key configured (Ollama
# excepted, since it needs none) is treated as "not configured" and is
# skipped entirely (not attempted, not counted as a failure) - this lets
# a deployment run with only a subset of providers configured.

def _env_str(name, default=None):
    return os.environ.get(name, default)


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name, default):
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("off", "0", "false", "no")


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


class ProviderConfig:
    """
    One provider's fully independent configuration block. Nothing here
    is derived from, or shared with, any other provider's config.
    """
    def __init__(self, name, api_key_env, model_env, default_model,
                 timeout_env, default_timeout_s, retries_env, default_retries, extra=None):
        self.name = name
        self.api_key = _env_str(api_key_env)
        self.model = _env_str(model_env, default_model)
        self.timeout_seconds = _env_float(timeout_env, default_timeout_s)
        self.max_retries = _env_int(retries_env, default_retries)
        # Provider-specific settings (openai_compat endpoint, custom hook path, ...).
        self.extra = dict(extra or {})

    @property
    def configured(self):
        # Ollama is always "configured" - it's the local, keyless,
        # guaranteed-present last resort every other provider falls back to.
        if self.name == "ollama":
            return True
        if self.name == "openai_compat":
            # Some self-hosted endpoints (vLLM, LM Studio) need no key: the address and model are what is required.
            return bool(self.extra.get("base_url")) and bool(self.model)
        if self.name == "custom":
            return bool(self.extra.get("hook"))
        return bool(self.api_key)


def _build_provider_configs():
    """
    Rebuilt fresh on every call (not cached at import time) so tests can
    monkeypatch os.environ and immediately see the effect, and so a
    deployment can rotate a key without restarting the process picking
    up a stale value from import time.
    """
    return {
        "groq": ProviderConfig(
            "groq", "MFG_GROQ_API_KEY", "MFG_GROQ_MODEL", "openai/gpt-oss-20b",
            "MFG_GROQ_TIMEOUT_SECONDS", 10.0, "MFG_GROQ_MAX_RETRIES", 1,
        ),
        "openai_compat": ProviderConfig(
            "openai_compat", "MFG_OPENAI_COMPAT_API_KEY", "MFG_OPENAI_COMPAT_MODEL", None,
            "MFG_OPENAI_COMPAT_TIMEOUT_SECONDS", 15.0, "MFG_OPENAI_COMPAT_MAX_RETRIES", 1,
            extra={
                "base_url": (_env_str("MFG_OPENAI_COMPAT_BASE_URL") or "").strip(),
                "auth_header": (_env_str("MFG_OPENAI_COMPAT_AUTH_HEADER") or "Authorization").strip(),
                "max_tokens_field": (_env_str("MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD") or "max_tokens").strip(),
                "json_mode": _env_bool("MFG_OPENAI_COMPAT_JSON_MODE", True),
            },
        ),
        "custom": ProviderConfig(
            "custom", "MFG_CUSTOM_API_KEY_UNUSED", "MFG_CUSTOM_MODEL", "custom",
            "MFG_CUSTOM_TIMEOUT_SECONDS_UNUSED", 0.0, "MFG_CUSTOM_MAX_RETRIES", 0,
            extra={"hook": (_env_str("MFG_CUSTOM_PROVIDER") or "").strip()},
        ),
        "ollama": ProviderConfig(
            "ollama", "MFG_OLLAMA_API_KEY_UNUSED", "MFG_OLLAMA_MODEL", "llama3.2:3b",
            "MFG_OLLAMA_TIMEOUT_SECONDS", 30.0, "MFG_OLLAMA_MAX_RETRIES", 0,
        ),
    }


# Every provider this module can call. Which of them are tried, and in what order, comes from MFG_LLM_PROVIDERS
# (comma-separated); unset or empty keeps the original order below, so existing deployments behave exactly as before.
KNOWN_PROVIDERS = ("groq", "openai_compat", "custom", "ollama")
PROVIDER_ORDER = ["groq", "ollama"]


class ProviderConfigurationError(ValueError):
    """The language-model provider settings are wrong (unknown provider name, unloadable custom hook). Never
    retried: replaying the same settings cannot repair them. The message names the setting to fix."""


def active_provider_order():
    """The providers to try, in order, from MFG_LLM_PROVIDERS (default: groq,ollama). Names are case-insensitive and
    a repeated name is tried once. An unknown name raises ProviderConfigurationError rather than being ignored, so
    a typo never silently changes which model answers."""
    raw = (_env_str("MFG_LLM_PROVIDERS") or "").strip()
    if not raw:
        return list(PROVIDER_ORDER)
    order = []
    for part in raw.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in KNOWN_PROVIDERS:
            raise ProviderConfigurationError(
                f"MFG_LLM_PROVIDERS contains unknown provider '{part.strip()}'. "
                f"Allowed: {', '.join(KNOWN_PROVIDERS)}."
            )
        if name not in order:
            order.append(name)
    if not order:
        raise ProviderConfigurationError("MFG_LLM_PROVIDERS is set but names no provider.")
    return order


class AllProvidersFailedError(RuntimeError):
    """
    Raised only once every provider in the active fallback order (Groq,
    Ollama) has been tried and exhausted its own bounded retries. Never
    fabricates a tool call, analytics result, metric, or recommendation
    in its place - callers already treat any exception from ask_llm() as
    "the model is unavailable" and fail closed (see llm/router.py's
    _safe_default/_safe_classification, and llm/assistant.py's
    generate_response/generate_multi_response try/except blocks) exactly
    as they did before this module existed, so no caller needed to change.
    """
    def __init__(self, attempts):
        self.attempts = attempts
        summary = "; ".join(f"{a['provider']}: {a['error']}" for a in attempts)
        super().__init__(f"All LLM providers failed - {summary}")


# Provider health/usage/latency tracking - process-lifetime counters, one
# independent block per provider, never mixed with any other project's
# tracking. A provider's "health_state" is derived only from ITS OWN
# consecutive-failure count, never from another provider's outcome.

_DEGRADED_AFTER = 2   # consecutive failures
_DOWN_AFTER = 4        # consecutive failures

_stats_lock_var: contextvars.ContextVar = contextvars.ContextVar("provider_stats_lock", default=None)


def _blank_stats():
    return {
        "request_count": 0,
        "success_count": 0,
        "failure_count": 0,
        "consecutive_failures": 0,
        "total_latency_ms": 0.0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "last_success": None,
        "last_failure": None,
        "last_error": None,
        "health_state": "healthy",
    }


_provider_stats = {name: _blank_stats() for name in KNOWN_PROVIDERS}


def reset_provider_stats():
    """Test-only: clear all providers back to a blank, healthy state."""
    for name in _provider_stats:
        _provider_stats[name] = _blank_stats()


def get_provider_stats():
    """
    Read-only snapshot of every provider's independent health/usage/
    latency counters - {"groq": {...}, "ollama": {...}}. Safe to
    call at any time (e.g. from an ops/health-check endpoint); never
    mutates state.
    """
    return {name: dict(stats) for name, stats in _provider_stats.items()}


def _record_attempt(name, ok, latency_ms, prompt_tokens=0, completion_tokens=0, error=None):
    stats = _provider_stats[name]
    stats["request_count"] += 1
    stats["total_latency_ms"] += latency_ms
    stats["prompt_tokens"] += prompt_tokens
    stats["completion_tokens"] += completion_tokens
    stats["total_tokens"] += prompt_tokens + completion_tokens
    now = time.time()
    if ok:
        stats["success_count"] += 1
        stats["consecutive_failures"] = 0
        stats["last_success"] = now
        stats["health_state"] = "healthy"
    else:
        stats["failure_count"] += 1
        stats["consecutive_failures"] += 1
        stats["last_failure"] = now
        stats["last_error"] = str(error) if error else None
        if stats["consecutive_failures"] >= _DOWN_AFTER:
            stats["health_state"] = "down"
        elif stats["consecutive_failures"] >= _DEGRADED_AFTER:
            stats["health_state"] = "degraded"
        # else: stays whatever it was - one isolated failure alone
        # doesn't demote a previously-healthy provider to "degraded".


# Per-provider call implementations. Each takes the same
# (messages, config, options, on_token) shape and returns
# (text, prompt_tokens, completion_tokens) or raises - callers below never
# need to know which provider they're talking to beyond that contract.
# Every one of these uses `requests` directly (already a project
# dependency - see requirements.txt) rather than adding a new SDK
# dependency per provider.

def _messages_to_ollama(messages):
    return messages


def _call_groq(messages, config, options, on_token, label):
    """
    Groq's API is OpenAI-chat-completions-compatible.
    https://api.groq.com/openai/v1/chat/completions

    Uses max_completion_tokens (Groq's own current docs example uses
    this field, matching OpenAI's current standard).
    """
    payload = {
        "model": config.model,
        "messages": messages,
        "temperature": (options or {}).get("temperature", 0.2),
        "max_completion_tokens": (options or {}).get("num_predict", 200),
        "top_p": (options or {}).get("top_p", 0.9),
    }

    # GPT-OSS models on Groq are reasoning models. Their reasoning is a
    # separate response field, and the default reasoning budget can consume
    # a small max_completion_tokens allowance before any final content is
    # emitted. For this application we need compact, machine-readable final
    # text, not exposed reasoning. Disable returned reasoning and use low
    # reasoning effort for predictable JSON/text generation. Groq documents
    # both controls for GPT-OSS 20B/120B.
    if str(config.model).startswith("openai/gpt-oss-"):
        payload["reasoning_effort"] = "low"
        payload["include_reasoning"] = False

    # The Classifier and Router already have strict JSON contracts. Groq
    # supports JSON-object response mode, so enforce that contract at the
    # provider boundary instead of relying only on prompt wording. Response
    # generation remains normal text.
    if label in {"Classifier", "Router"}:
        payload["response_format"] = {"type": "json_object"}

    resp = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=config.timeout_seconds,
    )
    resp.raise_for_status()
    body = resp.json()
    text = body["choices"][0]["message"]["content"]
    usage = body.get("usage", {})
    if on_token:
        on_token(text)
    return text, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)


def _call_ollama(messages, config, options, on_token, label):
    """
    The existing local Ollama path - unchanged behavior from before this
    module existed (same client, same streaming, same keep_alive, same
    console diagnostics), just relocated so it can sit as the last entry
    in the same fallback list after Groq instead of
    being the only option.
    """
    from llm.llm_handler import _client, KEEP_ALIVE, DEFAULT_OPTIONS, _sanitize_html, _log_profile, _record_llm_profile

    effective_options = options or DEFAULT_OPTIONS
    chunks = []
    wall_clock_start = time.perf_counter()
    stream = _client.chat(
        model=config.model,
        messages=messages,
        options=effective_options,
        keep_alive=KEEP_ALIVE,
        stream=True,
    )
    last_part = None
    try:
        for part in stream:
            if time.perf_counter() - wall_clock_start > config.timeout_seconds:
                raise TimeoutError("Ollama response exceeded its configured total time limit")
            last_part = part
            token = part.get("message", {}).get("content", "")
            if token:
                chunks.append(token)
                if on_token:
                    on_token(_sanitize_html("".join(chunks)))
    finally:
        close_stream = getattr(stream, "close", None)
        if callable(close_stream):
            close_stream()
    wall_clock_seconds = time.perf_counter() - wall_clock_start
    text = _sanitize_html("".join(chunks))

    _log_profile(label, wall_clock_seconds, last_part, effective_options["num_predict"])
    if last_part is not None and last_part.get("done"):
        _record_llm_profile(label, last_part, wall_clock_seconds, num_predict=effective_options["num_predict"])

    prompt_tokens = (last_part or {}).get("prompt_eval_count", 0) or 0
    completion_tokens = (last_part or {}).get("eval_count", 0) or 0
    return text, prompt_tokens, completion_tokens


def _openai_compat_url(base_url):
    """The chat-completions URL for a configured base URL. Accepts either the API base
    (https://host/v1, https://host/openai/v1/) or the full endpoint (.../chat/completions, query string kept)."""
    parts = urlsplit(base_url)
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _call_openai_compat(messages, config, options, on_token, label):
    """
    Any endpoint that accepts the OpenAI chat-completions request: OpenAI, Azure OpenAI, Mistral, Together,
    DeepSeek, Google Vertex AI's and Amazon Bedrock's OpenAI-compatible endpoints, vLLM, LM Studio, a LiteLLM
    proxy or a company LLM gateway. Only standard request fields are sent.

    MFG_OPENAI_COMPAT_AUTH_HEADER: "Authorization" (default) sends "Bearer <key>"; any other header name (Azure:
    "api-key") sends the key as it is. No key configured -> no auth header (self-hosted endpoints).
    MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD: "max_tokens" (default, widest support) or "max_completion_tokens"
    (OpenAI reasoning models).
    MFG_OPENAI_COMPAT_JSON_MODE: on (default) asks for response_format json_object on the Classifier/Router calls,
    whose prompts already require JSON; set off for an endpoint that rejects that field.
    """
    extra = config.extra
    opts = options or {}
    token_field = extra.get("max_tokens_field") or "max_tokens"
    if token_field not in ("max_tokens", "max_completion_tokens"):
        raise ProviderConfigurationError(
            "MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD must be max_tokens or max_completion_tokens."
        )
    payload = {
        "model": config.model,
        "messages": messages,
        "temperature": opts.get("temperature", 0.2),
        token_field: opts.get("num_predict", 200),
        "top_p": opts.get("top_p", 0.9),
    }
    if extra.get("json_mode", True) and label in {"Classifier", "Router"}:
        payload["response_format"] = {"type": "json_object"}

    headers = {"Content-Type": "application/json"}
    if config.api_key:
        auth_header = extra.get("auth_header") or "Authorization"
        headers[auth_header] = f"Bearer {config.api_key}" if auth_header.lower() == "authorization" else config.api_key

    resp = requests.post(
        _openai_compat_url(extra["base_url"]),
        headers=headers,
        json=payload,
        timeout=config.timeout_seconds,
    )
    resp.raise_for_status()
    body = resp.json()
    text = ((body.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    usage = body.get("usage") or {}
    if on_token and text:
        on_token(text)
    return text, usage.get("prompt_tokens", 0) or 0, usage.get("completion_tokens", 0) or 0


_custom_hook_cache = {}


def _load_custom_hook(spec):
    """Import the function named by MFG_CUSTOM_PROVIDER ("package.module:function"). Cached per spec, so the
    module is imported once; changing the setting loads the new function."""
    if spec in _custom_hook_cache:
        return _custom_hook_cache[spec]
    module_name, sep, func_name = spec.partition(":")
    module_name, func_name = module_name.strip(), func_name.strip()
    if not sep or not module_name or not func_name:
        raise ProviderConfigurationError(
            f"MFG_CUSTOM_PROVIDER must be 'module:function' (for example client_llm.adapter:call), got '{spec}'."
        )
    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise ProviderConfigurationError(
            f"MFG_CUSTOM_PROVIDER: module '{module_name}' could not be imported ({type(exc).__name__}: {exc})."
        ) from exc
    func = getattr(module, func_name, None)
    if not callable(func):
        raise ProviderConfigurationError(
            f"MFG_CUSTOM_PROVIDER: '{module_name}' has no callable '{func_name}'."
        )
    _custom_hook_cache[spec] = func
    return func


def _call_custom(messages, config, options, on_token, label):
    """
    The client's own adapter, named by MFG_CUSTOM_PROVIDER, for an LLM the built-in providers cannot reach.

    Contract the client's function must follow:
        call(messages, options, label) -> str  or  (str, prompt_tokens, completion_tokens)
      messages - [{"role": "user", "content": "<full prompt>"}]
      options  - generation settings (temperature, num_predict = max reply tokens, top_p, ...); may be None
      label    - "Classifier" / "Router" (reply must be JSON only), "Response", "Conversational", ...
    It must enforce its own timeout and raise an exception on failure (COSMOS then retries up to
    MFG_CUSTOM_MAX_RETRIES times and moves on to the next provider). It must never invent an answer.
    """
    func = _load_custom_hook(config.extra["hook"])
    result = func(messages, options, label)
    if isinstance(result, tuple):
        if len(result) != 3:
            raise ValueError("Custom provider must return text or (text, prompt_tokens, completion_tokens).")
        text, prompt_tokens, completion_tokens = result
    else:
        text, prompt_tokens, completion_tokens = result, 0, 0
    if text is not None and not isinstance(text, str):
        raise ValueError("Custom provider returned a reply that is not text.")
    text = text or ""
    if on_token and text:
        on_token(text)
    return text, int(prompt_tokens or 0), int(completion_tokens or 0)


_PROVIDER_CALLERS = {
    "groq": _call_groq,
    "openai_compat": _call_openai_compat,
    "custom": _call_custom,
    "ollama": _call_ollama,
}


# Rate limiting (429) and overload (503) are transient: replaying after the provider's Retry-After succeeds.
# Measured on Groq's free tier: every other Router call returned 429, and the Ollama fallback then timed out on
# the large Router prompt (31 s, no answer). Free tier = 8,000 tokens/min vs ~3,300 tokens per Router call;
# observed Retry-After 3-19 s. Waits are capped so a request never stalls for long.
_TRANSIENT_HTTP = {429, 503}
_MAX_RETRY_AFTER_SECONDS = 20.0


def _http_status(exc: BaseException):
    return getattr(getattr(exc, "response", None), "status_code", None) if isinstance(exc, requests.HTTPError) else None


def _retry_after_seconds(exc: BaseException) -> float:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        wait = float(headers.get("retry-after") or headers.get("Retry-After") or 2.0)
    except (TypeError, ValueError):
        wait = 2.0
    return max(0.0, min(wait, _MAX_RETRY_AFTER_SECONDS))


def _retryable_provider_error(exc: BaseException) -> bool:
    """Do not repeat an identical request after a definitive HTTP 4xx response (429 is transient)."""
    if isinstance(exc, ProviderConfigurationError):
        return False
    status = _http_status(exc)
    if status == 400 and "json_validate_failed" in (getattr(getattr(exc, "response", None), "text", "") or ""):
        # Groq JSON mode: the model sampled invalid JSON. A fresh sample usually succeeds; the request was valid.
        return True
    if status is not None and 400 <= status < 500 and status not in _TRANSIENT_HTTP:
        return False
    return True


def call_with_fallback(messages, label="LLM call", on_token=None, options=None):
    """
    Try the providers in MFG_LLM_PROVIDERS order (default: Groq, then
    Ollama). Each configured provider gets its own bounded number of
    attempts (1 + its own MFG_<PROVIDER>_MAX_RETRIES, independently
    configured - see ProviderConfig) before moving on to the next
    provider; an unconfigured provider (no API key set) is skipped
    without being counted as a failure. Raises AllProvidersFailedError
    only once every configured provider has exhausted its own retries -
    this module never fabricates a reply in that case, exactly as a
    single-provider failure already did before this module existed.

    Returns the same plain reply-text contract llm_handler.ask_llm()
    already promised its callers - nothing about the JSON/text shape a
    caller expects changes based on which provider actually answered.
    """
    configs = _build_provider_configs()
    attempts = []

    for provider_name in active_provider_order():
        config = configs[provider_name]
        if not config.configured:
            continue

        caller = _PROVIDER_CALLERS[provider_name]
        total_tries = max(1, 1 + config.max_retries)

        for attempt_num in range(1, total_tries + 1):
            start = time.perf_counter()
            try:
                text, prompt_tokens, completion_tokens = caller(messages, config, options, on_token, label)
                if not text or not str(text).strip():
                    raise ValueError(f"Provider {provider_name} returned empty response")
                latency_ms = (time.perf_counter() - start) * 1000
                _record_attempt(provider_name, True, latency_ms, prompt_tokens, completion_tokens)
                print(
                    f"[PROVIDER] {provider_name} (model: {config.model}) succeeded for '{label}' "
                    f"(attempt {attempt_num}/{total_tries}, {latency_ms:.0f}ms)"
                )
                return text
            except Exception as exc:
                latency_ms = (time.perf_counter() - start) * 1000
                _record_attempt(provider_name, False, latency_ms, error=exc)
                print(
                    f"[PROVIDER] {provider_name} (model: {config.model}) failed for '{label}' "
                    f"(attempt {attempt_num}/{total_tries}): {exc}"
                )
                attempts.append({"provider": provider_name, "attempt": attempt_num, "error": str(exc)})
                if not _retryable_provider_error(exc):
                    # Invalid request/model/credential/quota responses won't
                    # be repaired by replaying the same payload. Fall through
                    # to the next provider without spending the retry budget.
                    break
                if _http_status(exc) in _TRANSIENT_HTTP and attempt_num < total_tries:
                    time.sleep(_retry_after_seconds(exc))
                # bounded: only this provider's own configured retry
                # count is spent here before moving to the next provider -
                # never an unbounded/infinite retry loop.

    raise AllProvidersFailedError(attempts)
