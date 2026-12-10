"""
End-to-end proof that provider fallback (llm/providers.py) integrates
correctly with the real Manufacturing Assistant pipeline - specifically
sections 28/29 of the master prompt:

    "Provider fallback must not reset or corrupt conversation context."
    "Fallback must never bypass authorization."

Unlike tests/test_llm_provider_fallback.py (which tests providers.py in
isolation), these tests go through the REAL llm.llm_handler.ask_llm() ->
llm.providers.call_with_fallback() path for a full
process_query_for_user() call - Groq is configured but made to fail,
forcing every classify/route/response call in the turn to actually fall
back to (mocked) Ollama, and the test asserts on the PIPELINE's real
behavior (resolved machine_ids, authorization outcome) rather than on
providers.py's internals.

Same live-provider caveat as test_llm_provider_fallback.py: Ollama here
is a mock of llm.llm_handler._client.chat, not a real local daemon (none
is reachable in this sandbox) - this proves the CODE PATH is correct
when a fallback actually occurs, not that a live Groq/Ollama pair works.
"""

import json
import uuid
from unittest.mock import patch, MagicMock

import pytest
import requests

from analytics.analytics_engine import get_db_date_range
from tests.support.test_identities import make_user
from llm import providers
from llm.assistant import process_query_for_user


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)



DB_RANGE = get_db_date_range()


@pytest.fixture(autouse=True)
def _clean_provider_env(monkeypatch):
    for var in ["MFG_GROQ_API_KEY", "MFG_GROQ_MAX_RETRIES"]:
        monkeypatch.delenv(var, raising=False)
    providers.reset_provider_stats()
    yield
    providers.reset_provider_stats()


def _unique_username(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest.fixture
def fully_authorized_user():
    user = make_user("operator", ("_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"))
    return user["user_id"]


@pytest.fixture
def partially_authorized_user():
    """Authorized for _FACTORY00001D01M13 only - _FACTORY00001D01M16/_FACTORY00001D01M18 are NOT authorized."""
    user = make_user("operator", ("_FACTORY00001D01M13",))
    return user["user_id"]


def _router_payload(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "function": "compare_machine_analytics",
        "arguments": {"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"], "start_date": None, "end_date": None},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


def _ollama_stream_for(text):
    """A fresh one-shot fake ollama.Client().chat(stream=True) iterator."""
    return iter([{
        "message": {"content": text}, "done": True,
        "load_duration": 0, "prompt_eval_duration": 1000, "prompt_eval_count": 5,
        "eval_duration": 2000, "eval_count": 10, "total_duration": 3000,
    }])


def _groq_always_fails(url, **kwargs):
    raise requests.exceptions.ConnectionError("groq is down (simulated)")


class _ScriptedOllama:
    """
    Returns a fresh stream iterator per call, cycling through a script of
    texts (classify/route responses reuse the same router JSON; whatever
    is left over serves as the plain-text Response LLM reply).
    """
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    def __call__(self, model=None, messages=None, options=None, keep_alive=None, stream=True):
        text = self.script[min(self.calls, len(self.script) - 1)]
        self.calls += 1
        return _ollama_stream_for(text)


def test_groq_failure_falls_back_to_ollama_without_resetting_context(monkeypatch, fully_authorized_user):
    monkeypatch.setenv("MFG_GROQ_API_KEY", "configured-but-unreachable")

    router_json = _router_payload()
    scripted = _ScriptedOllama([
        router_json,                         # turn 1: classify
        router_json,                         # turn 1: route
        "Comparison complete.\nRecommendation: keep monitoring.",  # turn 1: response
    ])

    with patch("requests.post", side_effect=_groq_always_fails) as mock_post, \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.side_effect = scripted
        first = process_query_for_user(
            "Compare _FACTORY00001D01M13, _FACTORY00001D01M16 and _FACTORY00001D01M18 for the complete dataset", user_id=fully_authorized_user,
        )

    # Groq really was tried and really did fail (not skipped) - proves
    # this is exercising the fallback path, not silently no-op'ing.
    assert mock_post.called
    stats = providers.get_provider_stats()
    assert stats["groq"]["failure_count"] >= 1
    assert stats["ollama"]["success_count"] >= 1

    assert first.get("error") is False
    assert first.get("function_name") == "compare_machine_analytics"
    # context established despite every LLM call in this turn having
    # fallen back from Groq to Ollama
    assert first.get("arguments", {}).get("machine_ids") == ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"]

    # --- turn 2: contextual ranking follow-up, ALSO forced through the
    # same Groq-fails-then-Ollama-fallback path, with fresh history ---
    history = [
        {"role": "user", "content": "Compare _FACTORY00001D01M13, _FACTORY00001D01M16 and _FACTORY00001D01M18 for the complete dataset"},
        {"role": "assistant", "content": first.get("reply", "")},
    ]
    ranking_router_json = json.dumps({
        "route_type": "FUNCTION_CALL",
        "function": "rank_machines_by_metric",
        "arguments": {"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
        "missing_parameters": [], "confidence": 0.9, "reason": None,
    })
    scripted2 = _ScriptedOllama([
        ranking_router_json,   # turn 2: classify
        ranking_router_json,   # turn 2: route
        "_FACTORY00001D01M13 has the highest downtime.\nRecommendation: inspect _FACTORY00001D01M13.",  # turn 2: response
    ])

    with patch("requests.post", side_effect=_groq_always_fails), \
         patch("llm.llm_handler._client") as mock_client2:
        mock_client2.chat.side_effect = scripted2
        second = process_query_for_user(
            "Which one has the highest downtime for the complete dataset?", user_id=fully_authorized_user,
            chat_history=history,
        )

    assert second.get("error") is False
    assert second.get("function_name") == "rank_machines_by_metric"
    # the _FACTORY00001D01M13/_FACTORY00001D01M16/_FACTORY00001D01M18 context from turn 1 correctly carried into turn
    # 2's ranking scope, even though BOTH turns had every LLM call
    # silently fail over from Groq to Ollama.
    assert sorted(second.get("arguments", {}).get("machine_ids") or []) == ["_FACTORY00001D01M13", "_FACTORY00001D01M16", "_FACTORY00001D01M18"]


def test_fallback_never_bypasses_authorization(monkeypatch, partially_authorized_user):
    # partially_authorized_user only has _FACTORY00001D01M13 - _FACTORY00001D01M16 and _FACTORY00001D01M18 are NOT
    # authorized. Groq is configured but fails, forcing an Ollama
    # fallback for every LLM call; authorization must still deny this
    # exactly as if no fallback had ever happened.
    monkeypatch.setenv("MFG_GROQ_API_KEY", "configured-but-unreachable")

    router_json = _router_payload()  # names _FACTORY00001D01M13, _FACTORY00001D01M16, _FACTORY00001D01M18
    scripted = _ScriptedOllama([router_json, router_json, "should never be reached"])

    with patch("requests.post", side_effect=_groq_always_fails), \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.side_effect = scripted
        result = process_query_for_user(
            "Compare _FACTORY00001D01M13, _FACTORY00001D01M16 and _FACTORY00001D01M18 for the complete dataset", user_id=partially_authorized_user,
        )

    assert result.get("error") is True

    stats = providers.get_provider_stats()
    # The unauthorized machine was denied by the deterministic, non-LLM
    # early-authorization check (llm/assistant.py's
    # _early_authorization_check) BEFORE any classify/route call was
    # even made - this is actually the strongest possible evidence that
    # fallback can't bypass authorization: there was no LLM call at all
    # for a provider switch to interfere with.
    assert stats["groq"]["request_count"] == 0
    assert stats["ollama"]["request_count"] == 0


def test_authorization_scoping_still_applies_after_a_genuine_fallback(monkeypatch, partially_authorized_user):
    # Complementary to the test above: this scenario does NOT trip the
    # early fast-path (no machine is named in the query text at all, so
    # _early_authorization_check returns None and the full LLM pipeline
    # genuinely runs) - Groq is configured but fails, so every LLM call
    # in this turn genuinely falls back to (mocked) Ollama, and THEN
    # authorization scoping (_apply_ranking_authorization_scope) must
    # still narrow the plant-wide ranking candidate pool down to only
    # this user's authorized machine (_FACTORY00001D01M13), proving authorization is
    # enforced AFTER a real fallback occurred, not just before one could.
    monkeypatch.setenv("MFG_GROQ_API_KEY", "configured-but-unreachable")

    plant_ranking_json = json.dumps({
        "route_type": "FUNCTION_CALL",
        "function": "rank_machines_by_metric",
        "arguments": {"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
        "missing_parameters": [], "confidence": 0.9, "reason": None,
    })
    scripted = _ScriptedOllama([
        plant_ranking_json, plant_ranking_json,
        "_FACTORY00001D01M13 has the highest downtime.\nRecommendation: inspect _FACTORY00001D01M13.",
    ])

    with patch("requests.post", side_effect=_groq_always_fails) as mock_post, \
         patch("llm.llm_handler._client") as mock_client:
        mock_client.chat.side_effect = scripted
        result = process_query_for_user(
            "Which machine has the highest downtime for the complete dataset?", user_id=partially_authorized_user,
        )

    # this time the fallback genuinely happened - proves the LLM pipeline
    # actually ran (not short-circuited) before authorization was applied
    assert mock_post.called
    stats = providers.get_provider_stats()
    assert stats["groq"]["failure_count"] >= 1
    assert stats["ollama"]["request_count"] >= 1

    assert result.get("error") is False
    assert result.get("function_name") == "rank_machines_by_metric"
    # scoped down to ONLY the authorized machine - _FACTORY00001D01M16/_FACTORY00001D01M18 (which this
    # user has no access to) never entered the ranking candidate pool,
    # even though a provider switch happened mid-request.
    assert result.get("arguments", {}).get("machine_ids") == ["_FACTORY00001D01M13"]
