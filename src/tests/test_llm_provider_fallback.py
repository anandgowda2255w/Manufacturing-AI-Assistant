"""
Tests for llm/providers.py - the Manufacturing Assistant's independent
Groq -> Ollama/llama3.2:3b fallback manager.

IMPORTANT, READ BEFORE TRUSTING THESE TESTS: this sandbox has no network
route to api.groq.com or a local Ollama daemon (see network_configuration / the pre-existing
"requires live Ollama" skip elsewhere in this suite). None of these tests
make a real call to any provider. They verify the FALLBACK LOGIC ITSELF
(order, bounded retries, skip-when-unconfigured, health/usage tracking,
controlled failure) by mocking requests.post (for Groq)
and llm.llm_handler._client.chat (for Ollama) to return the real shapes
each provider's API actually returns on success/failure. That proves the
CODE is correct; it does not and cannot prove the real providers are
reachable or that real credentials work - that can only be verified by
running this against live credentials outside this environment.
"""

import os
from unittest.mock import patch, MagicMock

import pytest
import requests

from llm import providers


@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch):
    """
    Every test starts from a totally clean, unconfigured provider slate -
    no leftover env vars from the real environment, no leftover stats
    from a previous test - so each test's assertions are about ONLY what
    it itself configured/exercised.
    """
    for var in [
        "MFG_GROQ_API_KEY", "MFG_GROQ_MODEL", "MFG_GROQ_TIMEOUT_SECONDS", "MFG_GROQ_MAX_RETRIES",
        "MFG_OLLAMA_MODEL", "MFG_OLLAMA_TIMEOUT_SECONDS", "MFG_OLLAMA_MAX_RETRIES",
        "MFG_LLM_PROVIDERS", "MFG_OPENAI_COMPAT_BASE_URL", "MFG_OPENAI_COMPAT_API_KEY",
        "MFG_OPENAI_COMPAT_MODEL", "MFG_OPENAI_COMPAT_TIMEOUT_SECONDS", "MFG_OPENAI_COMPAT_MAX_RETRIES",
        "MFG_OPENAI_COMPAT_AUTH_HEADER", "MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD", "MFG_OPENAI_COMPAT_JSON_MODE",
        "MFG_CUSTOM_PROVIDER", "MFG_CUSTOM_MODEL", "MFG_CUSTOM_MAX_RETRIES",
    ]:
        monkeypatch.delenv(var, raising=False)
    providers.reset_provider_stats()
    yield
    providers.reset_provider_stats()


def _mock_ollama_stream(text="ollama reply"):
    """A minimal fake of ollama.Client().chat(stream=True)'s chunk iterator."""
    return iter([
        {"message": {"content": text}, "done": True,
         "load_duration": 0, "prompt_eval_duration": 1000, "prompt_eval_count": 5,
         "eval_duration": 2000, "eval_count": 10, "total_duration": 3000},
    ])


# 1. Independent configuration - no hardcoded keys, each provider reads
#    only its own env vars, unconfigured providers are skipped.

def test_no_api_keys_are_hardcoded_in_source():
    import inspect
    source = inspect.getsource(providers)
    # every credential must come from os.environ - never a literal-looking key
    assert "os.environ" in source or "_env_str" in source
    # a crude but real check: no suspicious long alphanumeric literal
    # assigned directly to something that looks like a key
    import re
    suspicious = re.findall(r'api_key["\']?\s*[:=]\s*["\'][A-Za-z0-9_\-]{20,}["\']', source)
    assert suspicious == []


def test_unconfigured_providers_are_all_skipped_to_ollama(monkeypatch):
    # No Groq key set anywhere -> only Ollama is attempted.
    with patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.return_value = _mock_ollama_stream("hello from ollama")
        result = providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    assert result == "hello from ollama"
    stats = providers.get_provider_stats()
    assert stats["groq"]["request_count"] == 0     # skipped, not attempted
    assert stats["ollama"]["request_count"] == 1
    assert stats["ollama"]["success_count"] == 1


def test_ollama_transport_timeout_is_bounded_and_configurable(monkeypatch):
    from llm.llm_handler import _ollama_timeout_seconds

    monkeypatch.setenv("MFG_OLLAMA_TIMEOUT_SECONDS", "47")
    assert _ollama_timeout_seconds() == 47
    monkeypatch.setenv("MFG_OLLAMA_TIMEOUT_SECONDS", "900")
    assert _ollama_timeout_seconds() == 300
    monkeypatch.setenv("MFG_OLLAMA_TIMEOUT_SECONDS", "invalid")
    assert _ollama_timeout_seconds() == 30
    assert providers._build_provider_configs()["ollama"].max_retries == 0


def test_ollama_stream_stops_after_total_deadline():
    from types import SimpleNamespace

    stream = iter([
        {"message": {"content": "late"}, "done": False},
    ])
    with patch("llm.llm_handler._client") as mock_client, \
         patch.object(providers.time, "perf_counter", side_effect=[0.0, 2.0]):
        mock_client.chat.return_value = stream
        with pytest.raises(TimeoutError, match="total time limit"):
            providers._call_ollama(
                [{"role": "user", "content": "test"}],
                SimpleNamespace(model="test-model", timeout_seconds=1.0),
                {}, None, "test",
            )


def test_groq_configured_and_succeeds_is_used_first(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "test-groq-key")

    fake_response = MagicMock()
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {
        "choices": [{"message": {"content": "groq says hi"}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 4},
    }
    with patch("requests.post", return_value=fake_response) as mock_post:
        result = providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    assert result == "groq says hi"
    assert mock_post.call_count == 1
    called_url = mock_post.call_args[0][0]
    assert "groq.com" in called_url
    # the configured key was actually sent, not silently ignored
    assert mock_post.call_args[1]["headers"]["Authorization"] == "Bearer test-groq-key"

    stats = providers.get_provider_stats()
    assert stats["groq"]["success_count"] == 1
    assert stats["groq"]["prompt_tokens"] == 12
    assert stats["groq"]["completion_tokens"] == 4
    assert stats["ollama"]["request_count"] == 0  # never even attempted


# 2. Fallback order and bounded retries

def test_groq_failure_falls_back_to_ollama(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "0")  # 1 attempt only, for a crisp assertion
    with patch("requests.post", side_effect=requests.exceptions.Timeout("groq timed out")) as mock_post, \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.return_value = _mock_ollama_stream("ollama fallback")
        result = providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    assert result == "ollama fallback"
    assert mock_post.call_count == 1

    stats = providers.get_provider_stats()
    assert stats["groq"]["failure_count"] == 1
    assert stats["groq"]["success_count"] == 0
    assert stats["ollama"]["success_count"] == 1


def test_groq_client_error_skips_retries_and_falls_back(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "test-groq-key")
    error_response = MagicMock(status_code=400)
    error = requests.HTTPError("bad request", response=error_response)
    with patch("requests.post", side_effect=error) as mock_post, \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.return_value = _mock_ollama_stream("ollama fallback")
        result = providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    assert result == "ollama fallback"
    assert mock_post.call_count == 1
    assert providers.get_provider_stats()["groq"]["failure_count"] == 1


def test_full_chain_falls_all_the_way_to_ollama(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "0")

    with patch("requests.post", side_effect=requests.exceptions.ConnectionError("down")), \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.return_value = _mock_ollama_stream("ollama saved the day")
        result = providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    assert result == "ollama saved the day"
    stats = providers.get_provider_stats()
    assert stats["groq"]["failure_count"] == 1
    assert stats["ollama"]["success_count"] == 1


def test_retries_are_bounded_per_provider(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "2")  # 1 + 2 = 3 total attempts

    with patch("requests.post", side_effect=requests.exceptions.Timeout("always times out")) as mock_post, \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.return_value = _mock_ollama_stream("ollama fallback")
        providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    # exactly 3 groq attempts - never unbounded/infinite retrying
    assert mock_post.call_count == 3
    stats = providers.get_provider_stats()
    assert stats["groq"]["failure_count"] == 3
    assert stats["groq"]["request_count"] == 3


def test_all_providers_failing_raises_controlled_error_never_fabricates_reply(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "0")

    with patch("requests.post", side_effect=requests.exceptions.ConnectionError("down")), \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.side_effect = ConnectionError("ollama also down")
        with pytest.raises(providers.AllProvidersFailedError) as exc_info:
            providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    assert "groq" in str(exc_info.value)
    assert "ollama" in str(exc_info.value)


# 3. Provider health/usage/latency tracking

def test_health_state_degrades_after_repeated_consecutive_failures(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "0")

    with patch("requests.post", side_effect=requests.exceptions.Timeout("timeout")), \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.side_effect = lambda *args, **kwargs: _mock_ollama_stream("fallback")
        for _ in range(4):
            providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    stats = providers.get_provider_stats()
    assert stats["groq"]["consecutive_failures"] == 4
    assert stats["groq"]["health_state"] == "down"


def test_health_state_recovers_to_healthy_after_a_success(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "0")

    fail_then_succeed = MagicMock()
    fail_then_succeed.raise_for_status.return_value = None
    fail_then_succeed.json.return_value = {
        "choices": [{"message": {"content": "groq recovered"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
    calls = {"n": 0}

    def flaky_post(url, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise requests.exceptions.Timeout("timeout")
        return fail_then_succeed

    with patch("requests.post", side_effect=flaky_post), \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.side_effect = lambda *args, **kwargs: _mock_ollama_stream("fallback")
        providers.call_with_fallback([{"role": "user", "content": "1"}], label="test")
        providers.call_with_fallback([{"role": "user", "content": "2"}], label="test")
        result = providers.call_with_fallback([{"role": "user", "content": "3"}], label="test")

    assert result == "groq recovered"
    stats = providers.get_provider_stats()
    assert stats["groq"]["consecutive_failures"] == 0
    assert stats["groq"]["health_state"] == "healthy"
    assert stats["groq"]["success_count"] == 1
    assert stats["groq"]["failure_count"] == 2


def test_latency_and_token_usage_are_tracked_per_provider(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    fake_response = MagicMock()
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {
        "choices": [{"message": {"content": "hi"}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }
    with patch("requests.post", return_value=fake_response):
        providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")

    stats = providers.get_provider_stats()
    assert stats["groq"]["total_latency_ms"] >= 0
    assert stats["groq"]["prompt_tokens"] == 100
    assert stats["groq"]["completion_tokens"] == 50
    assert stats["groq"]["total_tokens"] == 150
    assert stats["groq"]["last_success"] is not None


def test_reset_provider_stats_clears_everything():
    providers._record_attempt("groq", True, 100, 10, 5)
    assert providers.get_provider_stats()["groq"]["request_count"] == 1
    providers.reset_provider_stats()
    fresh = providers.get_provider_stats()["groq"]
    assert fresh["request_count"] == 0
    assert fresh["health_state"] == "healthy"


# 4. Independence: providers never share config, ordering is fixed

def test_provider_order_is_groq_then_ollama():
    assert providers.PROVIDER_ORDER == ["groq", "ollama"]
    assert providers._build_provider_configs()["ollama"].model == "llama3.2:3b"


def test_each_provider_env_var_is_independently_prefixed():
    configs = providers._build_provider_configs()
    # every env var name this module reads is prefixed MFG_ - guarantees
    # no collision with a separate project's generic GROQ_API_KEY etc.
    assert configs["groq"].api_key is None  # unset in this clean-env test
    # verify the actual env-var NAMES used, not just behavior
    import inspect
    source = inspect.getsource(providers._build_provider_configs)
    for var in ["MFG_GROQ_API_KEY", "MFG_OLLAMA_MODEL"]:
        assert var in source


def test_a_provider_only_reads_its_own_env_vars(monkeypatch):
    # Groq is configured only by its own key; Ollama needs none.
    configs = providers._build_provider_configs()
    assert configs["groq"].configured is False
    assert configs["ollama"].configured is True  # always available, no key needed
    monkeypatch.setenv("MFG_GROQ_API_KEY", "only-groq")
    assert providers._build_provider_configs()["groq"].configured is True


def test_known_providers_have_configs_and_stats():
    expected = {"groq", "openai_compat", "custom", "ollama"}
    assert set(providers._build_provider_configs()) == expected
    assert set(providers.get_provider_stats()) == expected
    # With no settings, only the keyless local Ollama counts as configured.
    configs = providers._build_provider_configs()
    assert [n for n in providers.KNOWN_PROVIDERS if configs[n].configured] == ["ollama"]


# 5. Provider-specific request/response shape - confirmed against Groq's
#    own current documentation. Locks in the exact field names.

def test_groq_request_uses_max_completion_tokens_not_max_tokens(monkeypatch):
    # Groq's own current docs example uses max_completion_tokens.
    monkeypatch.setenv("MFG_GROQ_API_KEY", "k1")
    fake_response = MagicMock()
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {
        "choices": [{"message": {"content": "hi"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
    config = providers._build_provider_configs()["groq"]
    with patch("requests.post", return_value=fake_response) as mock_post:
        providers._call_groq([{"role": "user", "content": "hi"}], config, None, None, "test")

    sent_json = mock_post.call_args[1]["json"]
    assert "max_completion_tokens" in sent_json
    assert "max_tokens" not in sent_json


def test_groq_endpoint_and_auth_header_are_correct(monkeypatch):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "groq-key")
    fake_response = MagicMock()
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {
        "choices": [{"message": {"content": "hi"}}], "usage": {},
    }
    with patch("requests.post", return_value=fake_response) as mock_post:
        providers.call_with_fallback([{"role": "user", "content": "hi"}], label="test")
    assert mock_post.call_args[0][0] == "https://api.groq.com/openai/v1/chat/completions"
    assert mock_post.call_args[1]["headers"]["Authorization"] == "Bearer groq-key"


def test_groq_rate_limit_is_retried_after_retry_after_before_falling_back(monkeypatch):
    """Live finding: Groq's free tier answered every other Router call with 429, and the Ollama fallback then timed
    out (31 s, no answer). A 429 is transient: wait the (capped) Retry-After and retry Groq within its budget."""
    import requests
    from llm import providers as p
    monkeypatch.setenv("MFG_GROQ_API_KEY", "test-key")
    monkeypatch.setenv("MFG_GROQ_MAX_RETRIES", "1")
    sleeps, calls = [], []

    def http_error(status, retry_after=None):
        resp = requests.Response()
        resp.status_code = status
        if retry_after is not None:
            resp.headers["retry-after"] = retry_after
        return requests.HTTPError(f"{status} Client Error", response=resp)

    def groq(messages, config, options, on_token, label):
        calls.append(label)
        if len(calls) == 1:
            raise http_error(429, "3")
        return "OK", 1, 1

    monkeypatch.setitem(p._PROVIDER_CALLERS, "groq", groq)
    monkeypatch.setattr(p.time, "sleep", sleeps.append)
    assert p.call_with_fallback([{"role": "user", "content": "x"}], label="Router") == "OK"
    assert calls == ["Router", "Router"] and sleeps == [3.0]
    # capped wait, and other 4xx still are not replayed
    assert p._retry_after_seconds(http_error(429, "120")) == p._MAX_RETRY_AFTER_SECONDS
    assert p._retryable_provider_error(http_error(401)) is False
    assert p._retryable_provider_error(http_error(429)) is True
