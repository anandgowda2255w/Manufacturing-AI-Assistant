"""
Configurable language-model providers (llm/providers.py): MFG_LLM_PROVIDERS order, the openai_compat adapter and
the custom hook. No real network call is made: requests.post and the Ollama client are mocked, so these tests prove
the code paths, not that any real endpoint or credential works.
"""

import sys
import types
from unittest.mock import MagicMock, patch

import pytest
import requests

from llm import providers

_ENV = [
    "MFG_GROQ_API_KEY", "MFG_GROQ_MAX_RETRIES",
    "MFG_LLM_PROVIDERS", "MFG_OPENAI_COMPAT_BASE_URL", "MFG_OPENAI_COMPAT_API_KEY",
    "MFG_OPENAI_COMPAT_MODEL", "MFG_OPENAI_COMPAT_TIMEOUT_SECONDS", "MFG_OPENAI_COMPAT_MAX_RETRIES",
    "MFG_OPENAI_COMPAT_AUTH_HEADER", "MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD", "MFG_OPENAI_COMPAT_JSON_MODE",
    "MFG_CUSTOM_PROVIDER", "MFG_CUSTOM_MODEL", "MFG_CUSTOM_MAX_RETRIES",
]
MSG = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in _ENV:
        monkeypatch.delenv(var, raising=False)
    providers.reset_provider_stats()
    providers._custom_hook_cache.clear()
    yield
    providers.reset_provider_stats()
    providers._custom_hook_cache.clear()


def _ok_response(text="compat reply", usage=None):
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"choices": [{"message": {"content": text}}],
                              "usage": usage if usage is not None else {"prompt_tokens": 7, "completion_tokens": 3}}
    return resp


def _http_error(status):
    resp = requests.Response()
    resp.status_code = status
    return requests.HTTPError(f"{status} error", response=resp)


def _compat(monkeypatch, base="https://llm.example.com/v1", model="m-1", key="k-1"):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "openai_compat,ollama")
    monkeypatch.setenv("MFG_OPENAI_COMPAT_BASE_URL", base)
    monkeypatch.setenv("MFG_OPENAI_COMPAT_MODEL", model)
    if key is not None:
        monkeypatch.setenv("MFG_OPENAI_COMPAT_API_KEY", key)


def _ollama_stream(text="ollama reply"):
    return iter([{"message": {"content": text}, "done": True, "prompt_eval_count": 1, "eval_count": 1}])


def _install_hook(monkeypatch, func, module="cosmos_test_hook", name="call"):
    mod = types.ModuleType(module)
    setattr(mod, name, func)
    monkeypatch.setitem(sys.modules, module, mod)
    return f"{module}:{name}"


# Provider order

def test_default_order_is_unchanged_when_unset():
    assert providers.active_provider_order() == ["groq", "ollama"]


def test_order_is_read_from_env_case_insensitive_and_deduplicated(monkeypatch):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", " OpenAI_Compat , custom,openai_compat,, ollama ")
    assert providers.active_provider_order() == ["openai_compat", "custom", "ollama"]


@pytest.mark.parametrize("value", ["bedrock,ollama", "groq,olama", " , "])
def test_unknown_or_empty_provider_list_is_refused(monkeypatch, value):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", value)
    with pytest.raises(providers.ProviderConfigurationError):
        providers.call_with_fallback(MSG, label="test")


def test_provider_not_in_the_list_is_never_called(monkeypatch):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "ollama")
    monkeypatch.setenv("MFG_GROQ_API_KEY", "configured")
    with patch("requests.post") as post, patch("llm.llm_handler._client") as client:
        client.chat.return_value = _ollama_stream("local")
        assert providers.call_with_fallback(MSG, label="test") == "local"
    post.assert_not_called()


# openai_compat

def test_openai_compat_needs_base_url_and_model(monkeypatch):
    assert providers._build_provider_configs()["openai_compat"].configured is False
    monkeypatch.setenv("MFG_OPENAI_COMPAT_BASE_URL", "http://localhost:8000/v1")
    assert providers._build_provider_configs()["openai_compat"].configured is False
    monkeypatch.setenv("MFG_OPENAI_COMPAT_MODEL", "local-model")
    assert providers._build_provider_configs()["openai_compat"].configured is True  # no key needed


@pytest.mark.parametrize("base, expected", [
    ("https://api.example.com/v1", "https://api.example.com/v1/chat/completions"),
    ("https://api.example.com/v1/", "https://api.example.com/v1/chat/completions"),
    ("https://api.example.com/v1/chat/completions", "https://api.example.com/v1/chat/completions"),
    ("https://gw.example.com/llm?tenant=a", "https://gw.example.com/llm/chat/completions?tenant=a"),
])
def test_openai_compat_url(base, expected):
    assert providers._openai_compat_url(base) == expected


def test_openai_compat_request_shape_and_reply(monkeypatch):
    _compat(monkeypatch)
    tokens = []
    with patch("requests.post", return_value=_ok_response()) as post:
        out = providers.call_with_fallback(MSG, label="Response", on_token=tokens.append,
                                           options={"temperature": 0.1, "num_predict": 50, "top_p": 0.8})
    assert out == "compat reply" and tokens == ["compat reply"]
    url, kwargs = post.call_args[0][0], post.call_args[1]
    assert url == "https://llm.example.com/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer k-1"
    assert kwargs["json"] == {"model": "m-1", "messages": MSG, "temperature": 0.1, "max_tokens": 50, "top_p": 0.8}
    assert kwargs["timeout"] == 15.0
    stats = providers.get_provider_stats()["openai_compat"]
    assert stats["success_count"] == 1 and stats["prompt_tokens"] == 7 and stats["completion_tokens"] == 3


@pytest.mark.parametrize("label, wants_json", [("Router", True), ("Classifier", True), ("Response", False)])
def test_openai_compat_json_mode_only_for_json_calls(monkeypatch, label, wants_json):
    _compat(monkeypatch)
    with patch("requests.post", return_value=_ok_response("{}")) as post:
        providers.call_with_fallback(MSG, label=label)
    assert ("response_format" in post.call_args[1]["json"]) is wants_json


def test_openai_compat_json_mode_can_be_turned_off(monkeypatch):
    _compat(monkeypatch)
    monkeypatch.setenv("MFG_OPENAI_COMPAT_JSON_MODE", "off")
    with patch("requests.post", return_value=_ok_response("{}")) as post:
        providers.call_with_fallback(MSG, label="Router")
    assert "response_format" not in post.call_args[1]["json"]


def test_openai_compat_custom_auth_header_and_token_field(monkeypatch):
    _compat(monkeypatch)
    monkeypatch.setenv("MFG_OPENAI_COMPAT_AUTH_HEADER", "api-key")
    monkeypatch.setenv("MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD", "max_completion_tokens")
    with patch("requests.post", return_value=_ok_response()) as post:
        providers.call_with_fallback(MSG, label="Response")
    headers, body = post.call_args[1]["headers"], post.call_args[1]["json"]
    assert headers["api-key"] == "k-1" and "Authorization" not in headers
    assert "max_completion_tokens" in body and "max_tokens" not in body


def test_openai_compat_without_key_sends_no_auth_header(monkeypatch):
    _compat(monkeypatch, key=None)
    with patch("requests.post", return_value=_ok_response()) as post:
        providers.call_with_fallback(MSG, label="Response")
    assert set(post.call_args[1]["headers"]) == {"Content-Type"}


def test_openai_compat_bad_token_field_falls_back_without_retry(monkeypatch):
    _compat(monkeypatch)
    monkeypatch.setenv("MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD", "tokens")
    with patch("requests.post") as post, patch("llm.llm_handler._client") as client:
        client.chat.return_value = _ollama_stream("local")
        assert providers.call_with_fallback(MSG, label="test") == "local"
    post.assert_not_called()
    assert providers.get_provider_stats()["openai_compat"]["request_count"] == 1


def test_openai_compat_auth_error_falls_back_without_retry(monkeypatch):
    _compat(monkeypatch)
    resp = MagicMock()
    resp.raise_for_status.side_effect = _http_error(401)
    with patch("requests.post", return_value=resp) as post, patch("llm.llm_handler._client") as client:
        client.chat.return_value = _ollama_stream("local")
        assert providers.call_with_fallback(MSG, label="test") == "local"
    assert post.call_count == 1


def test_openai_compat_empty_content_is_a_failure(monkeypatch):
    _compat(monkeypatch)
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "openai_compat")
    monkeypatch.setenv("MFG_OPENAI_COMPAT_MAX_RETRIES", "0")
    with patch("requests.post", return_value=_ok_response(text=None)):
        with pytest.raises(providers.AllProvidersFailedError):
            providers.call_with_fallback(MSG, label="test")


# custom hook

def test_custom_hook_receives_messages_options_label_and_tokens_are_tracked(monkeypatch):
    seen = []

    def call(messages, options, label):
        seen.append((messages, options, label))
        return "custom reply", 11, 4

    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom,ollama")
    monkeypatch.setenv("MFG_CUSTOM_PROVIDER", _install_hook(monkeypatch, call))
    tokens = []
    out = providers.call_with_fallback(MSG, label="Router", on_token=tokens.append, options={"num_predict": 9})
    assert out == "custom reply" and tokens == ["custom reply"]
    assert seen == [(MSG, {"num_predict": 9}, "Router")]
    stats = providers.get_provider_stats()["custom"]
    assert stats["success_count"] == 1 and stats["prompt_tokens"] == 11 and stats["completion_tokens"] == 4


def test_custom_hook_may_return_plain_text(monkeypatch):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom")
    monkeypatch.setenv("MFG_CUSTOM_PROVIDER", _install_hook(monkeypatch, lambda m, o, l: "plain"))
    assert providers.call_with_fallback(MSG, label="test") == "plain"


def test_custom_hook_failure_falls_back_to_next_provider(monkeypatch):
    def call(messages, options, label):
        raise RuntimeError("gateway down")

    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom,ollama")
    monkeypatch.setenv("MFG_CUSTOM_PROVIDER", _install_hook(monkeypatch, call))
    with patch("llm.llm_handler._client") as client:
        client.chat.return_value = _ollama_stream("local")
        assert providers.call_with_fallback(MSG, label="test") == "local"
    assert providers.get_provider_stats()["custom"]["failure_count"] == 1


def test_custom_hook_retries_are_bounded(monkeypatch):
    calls = []

    def call(messages, options, label):
        calls.append(1)
        raise TimeoutError("slow")

    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom")
    monkeypatch.setenv("MFG_CUSTOM_MAX_RETRIES", "2")
    monkeypatch.setenv("MFG_CUSTOM_PROVIDER", _install_hook(monkeypatch, call))
    with pytest.raises(providers.AllProvidersFailedError):
        providers.call_with_fallback(MSG, label="test")
    assert len(calls) == 3


@pytest.mark.parametrize("spec", ["no_colon_here", "missing_module_xyz:call", "cosmos_test_hook:nope", ":call"])
def test_bad_custom_hook_setting_is_not_retried_and_falls_back(monkeypatch, spec):
    _install_hook(monkeypatch, lambda m, o, l: "x")
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom,ollama")
    monkeypatch.setenv("MFG_CUSTOM_MAX_RETRIES", "3")
    monkeypatch.setenv("MFG_CUSTOM_PROVIDER", spec)
    with patch("llm.llm_handler._client") as client:
        client.chat.return_value = _ollama_stream("local")
        assert providers.call_with_fallback(MSG, label="test") == "local"
    assert providers.get_provider_stats()["custom"]["request_count"] == 1
    assert "MFG_CUSTOM_PROVIDER" in providers.get_provider_stats()["custom"]["last_error"]


@pytest.mark.parametrize("bad", [123, ("a", 1), None, ""])
def test_custom_hook_bad_or_empty_reply_is_a_failure(monkeypatch, bad):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom")
    monkeypatch.setenv("MFG_CUSTOM_PROVIDER", _install_hook(monkeypatch, lambda m, o, l: bad))
    with pytest.raises(providers.AllProvidersFailedError):
        providers.call_with_fallback(MSG, label="test")


def test_custom_hook_not_configured_is_skipped(monkeypatch):
    monkeypatch.setenv("MFG_LLM_PROVIDERS", "custom,ollama")
    with patch("llm.llm_handler._client") as client:
        client.chat.return_value = _ollama_stream("local")
        assert providers.call_with_fallback(MSG, label="test") == "local"
    assert providers.get_provider_stats()["custom"]["request_count"] == 0
