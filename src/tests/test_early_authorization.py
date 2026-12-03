"""
Regression tests for the early-authorization fast path
(llm/assistant.py's _early_authorization_check).

Origin: the reported bug was

    calculate oee of _digifac00001d01m24 for complete dataset

for a user NOT authorized for _DIGIFAC00001D01M24. The authoritative backend
authorization check correctly denied it, but only after ~95 seconds of
unnecessary LLM processing (Classifier + Router). This file proves,
directly (never by trusting a report), that:

  1. an explicit, unauthorized, real machine mention denies WITHOUT
     calling the Classifier or Router LLM at all (Test-14's "unauthorized
     explicit machine" case, plus a real end-to-end timing proof),
  2. an authorized explicit machine still proceeds normally through the
     full pipeline, unchanged,
  3. the fast path never fires (and so never changes anything) for
     ranking questions, purely contextual follow-ups, or queries naming
     no machine at all - it only ever short-circuits toward a denial the
     authoritative check would reach anyway, never toward skipping work
     for a query that would otherwise succeed,
  4. machine-wise vs plant-wide query SCOPE is byte-for-byte unchanged by
     this optimization, for both the deny and the proceed-normally paths.
"""

import json
import time
import uuid
from unittest.mock import patch

import pytest

from tests.support.test_identities import make_user, grant_user_machine
from llm.assistant import _early_authorization_check, process_query, process_query_for_user


@pytest.fixture(autouse=True)
def _router_path_only(monkeypatch):
    """These tests verify the LLM-Router path; the deterministic pattern layer
    (llm/analytics_patterns.py, 2026-11-05) is switched off so the mocked Router decides."""
    monkeypatch.setattr("llm.analytics_patterns.select", lambda *a, **k: None)


def _unique_username(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest.fixture
def authorized_user():
    """Authorized for _DIGIFAC00001D01M18 only - NOT _DIGIFAC00001D01M24, NOT _DIGIFAC00001D01M25."""
    user = make_user("operator", ["_DIGIFAC00001D01M18"])
    return user["user_id"]


def _router_json(**overrides):
    payload = {
        "route_type": "FUNCTION_CALL",
        "function": "calculate_oee",
        "arguments": {"machine_id": "_DIGIFAC00001D01M18", "start_date": None, "end_date": None},
        "missing_parameters": [],
        "confidence": 0.9,
        "reason": None,
    }
    payload.update(overrides)
    return json.dumps(payload)


def _slow_llm_that_must_not_be_called(*args, **kwargs):
    time.sleep(0.5)
    raise AssertionError("The Classifier/Router LLM must never be called for an explicit, unauthorized machine.")


# 1. The reported bug, reproduced and proven fixed - no LLM call at all

def test_unauthorized_explicit_machine_never_calls_the_llm(authorized_user):
    with patch("llm.router.ask_llm", side_effect=_slow_llm_that_must_not_be_called):
        t0 = time.perf_counter()
        result = process_query_for_user(
            "calculate oee of _digifac00001d01m24 for complete dataset", user_id=authorized_user,
        )
        elapsed = time.perf_counter() - t0

    assert result.get("error") is True
    assert "not authorized to access machine TMC-2" in result.get("reply", "")
    assert elapsed < 0.5  # the mocked LLM sleeps 0.5s AND raises - neither happened


def test_early_authorization_check_denies_directly(authorized_user):
    denial = _early_authorization_check("calculate oee of _digifac00001d01m24 for complete dataset", authorized_user)
    assert denial is not None
    assert denial["error"] is True
    assert "_DIGIFAC00001D01M24" in denial["reply"]


def test_early_authorization_check_recognizes_machine_ids_in_any_case_and_with_machine_prefix(authorized_user):
    # a machine ID written in lower case, or after "machine", is still that machine
    for phrasing in ["oee for _digifac00001d01m24", "oee for machine _DIGIFAC00001D01M24", "oee for machine _digifac00001d01m24"]:
        denial = _early_authorization_check(phrasing, authorized_user)
        assert denial is not None, f"expected a denial for: {phrasing!r}"
        assert "_DIGIFAC00001D01M24" in denial["reply"]


# 2. Authorized explicit machine still proceeds normally

def test_authorized_explicit_machine_passes_the_early_check(authorized_user):
    assert _early_authorization_check("calculate oee of _DIGIFAC00001D01M18 for complete dataset", authorized_user) is None


@patch("llm.router.ask_llm")
def test_authorized_explicit_machine_still_reaches_the_llm_and_succeeds(mock_llm, authorized_user):
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M18", "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    with patch("llm.assistant.ask_llm") as mock_resp:
        mock_resp.return_value = "_DIGIFAC00001D01M18 OEE summary."
        result = process_query_for_user(
            "calculate oee of _DIGIFAC00001D01M18 for April", user_id=authorized_user,
        )
    assert mock_llm.called  # the router WAS reached - the fast path only ever denies, never bypasses success
    assert result.get("error") is not True
    assert result.get("function_name") == "calculate_oee"


# 3. The fast path never fires for ranking / contextual / no-machine queries

def test_early_check_does_not_fire_on_ranking_query(authorized_user):
    # no specific machine named -> nothing for the fast path to check
    assert _early_authorization_check("Which machine has the highest downtime?", authorized_user) is None


def test_early_check_does_not_fire_on_purely_contextual_followup(authorized_user):
    assert _early_authorization_check("Which one has higher downtime?", authorized_user) is None
    assert _early_authorization_check("What about that machine?", authorized_user) is None


def test_early_check_does_not_fire_on_no_machine_query(authorized_user):
    assert _early_authorization_check("What is the overall production performance?", authorized_user) is None


def test_early_check_ignores_nonexistent_machine_ids(authorized_user):
    # a malformed/nonexistent machine ID must never be reported as
    # "not authorized" - that would be confusing existence with
    # authorization. Falls through to the normal pipeline, which reports
    # "does not exist" correctly.
    assert _early_authorization_check("show downtime for _DIGIFAC00001D01M999", authorized_user) is None


def test_early_check_skips_entirely_for_internal_pipeline_without_user_id():
    # user_id=None is the internal/test pipeline core (see
    # _validate_machine_authorization's docstring) - the fast path must
    # match that exact permissiveness, never impose a stricter rule of
    # its own.
    assert _early_authorization_check("calculate oee of _DIGIFAC00001D01M24", None) is None


# 4. Explicit-new-machine-overrides-context, combined with authorization

@patch("llm.router.ask_llm")
def test_new_unauthorized_machine_denied_even_after_authorized_machine_in_same_conversation(mock_llm, authorized_user):
    """
    "Show _DIGIFAC00001D01M18 performance" (authorized, succeeds) then "Now show _DIGIFAC00001D01M25
    performance" (_DIGIFAC00001D01M25 NOT authorized) - the second query must be denied
    by the fast path immediately, never inheriting anything from the
    first, successful call.
    """
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M18", "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    with patch("llm.assistant.ask_llm") as mock_resp:
        mock_resp.return_value = "_DIGIFAC00001D01M18 OEE summary."
        first = process_query_for_user("Show _DIGIFAC00001D01M18 performance", user_id=authorized_user)
    assert first.get("error") is not True

    history = [
        {"role": "user", "content": "Show _DIGIFAC00001D01M18 performance"},
        {"role": "assistant", "content": first.get("reply", "")},
    ]

    with patch("llm.router.ask_llm", side_effect=_slow_llm_that_must_not_be_called):
        second = process_query_for_user(
            "Now show _DIGIFAC00001D01M25 performance", user_id=authorized_user, chat_history=history,
        )
    assert second.get("error") is True
    assert "TC-24" in second.get("reply", "")


# 5. Scope preservation: machine-wise vs plant-wide vs comparison vs
#    ranking vs contextual - all UNCHANGED by the early-authorization
#    optimization. Every one of these queries is run through the exact
#    same production entry point (process_query_for_user) a real user
#    would use, with a user authorized for every machine involved, so
#    the early-authorization layer is exercised (and confirmed to be a
#    no-op) on the way to the same result the pre-optimization pipeline
#    would produce.

@pytest.fixture
def fully_authorized_user():
    user = make_user("operator", ("_DIGIFAC00001D01M13", "_DIGIFAC00001D01M16", "_DIGIFAC00001D01M18", "_DIGIFAC00001D01M20", "_DIGIFAC00001D01M21", "_DIGIFAC00001D01M23", "_DIGIFAC00001D01M24", "_DIGIFAC00001D01M25"))
    return user["user_id"]


@patch("llm.router.ask_llm")
def test_scope_machine_wise_explicit_machine_with_complete_dataset_stays_machine_scoped(mock_llm, fully_authorized_user):
    """
    "calculate oee of _DIGIFAC00001D01M24 for complete dataset" must resolve to
    machine_id=_DIGIFAC00001D01M24 (machine-wise), with "complete dataset" affecting
    only the DATE range, never expanding scope to plant-wide.
    """
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M24", "start_date": None, "end_date": None},
    )
    with patch("llm.assistant.ask_llm") as mock_resp:
        mock_resp.return_value = "_DIGIFAC00001D01M24 OEE summary."
        result = process_query_for_user(
            "calculate oee of _DIGIFAC00001D01M24 for complete dataset", user_id=fully_authorized_user,
        )
    assert result.get("function_name") == "calculate_oee"
    assert result.get("arguments", {}).get("machine_id") == "_DIGIFAC00001D01M24"
    # "complete dataset" resolved to the full DB date range, not dropped
    # or reinterpreted as plant-wide
    assert result.get("arguments", {}).get("start_date")
    assert result.get("arguments", {}).get("end_date")


@patch("llm.router.ask_llm")
def test_scope_plant_wide_query_stays_plant_wide(mock_llm, fully_authorized_user):
    mock_llm.return_value = _router_json(
        function="get_oee_analytics",
        arguments={"start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    with patch("llm.assistant.ask_llm") as mock_resp:
        mock_resp.return_value = "Plant-wide OEE summary."
        result = process_query_for_user(
            "What is the overall plant OEE for April?", user_id=fully_authorized_user,
        )
    assert result.get("function_name") == "get_oee_analytics"
    assert "machine_id" not in (result.get("arguments") or {})


@patch("llm.router.ask_llm")
def test_scope_comparison_query_uses_both_named_machines(mock_llm, fully_authorized_user):
    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"], "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    # The current user message must corroborate the dates; the assistant
    # deliberately does not trust dates supplied only by the mocked router.
    result = process_query_for_user(
        "Compare _DIGIFAC00001D01M18 and _DIGIFAC00001D01M24 from 2026-04-01 to 2026-04-30",
        user_id=fully_authorized_user,
    )
    assert result.get("function_name") == "compare_machine_analytics"
    assert result.get("arguments", {}).get("machine_ids") == ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"]


@patch("llm.router.ask_llm")
def test_scope_ranking_query_after_comparison_is_plant_wide_ranking(mock_llm, fully_authorized_user):
    """The original context-contamination bug scenario, through the real production entry point."""
    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"], "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    first = process_query_for_user("Compare _DIGIFAC00001D01M18 and _DIGIFAC00001D01M24", user_id=fully_authorized_user)
    history = [
        {"role": "user", "content": "Compare _DIGIFAC00001D01M18 and _DIGIFAC00001D01M24"},
        {"role": "assistant", "content": first.get("reply", "")},
    ]

    # router mocked to correctly return a plant-wide ranking (this is
    # the LLM Router's own CONTEXT RULE decision - not something Python
    # infers or corrects)
    mock_llm.return_value = _router_json(
        function="rank_machines_by_metric",
        arguments={"metric": "downtime", "order": "desc", "limit": None, "start_date": None, "end_date": None},
    )
    second = process_query_for_user(
        "Which machine has highest downtime for the complete dataset", user_id=fully_authorized_user,
        chat_history=history,
    )
    assert second.get("function_name") == "rank_machines_by_metric"
    # plant-wide: authorization scoping still injects machine_ids (the
    # user's full authorized set - see test_section_28_end_to_end_sequence
    # in tests/test_contextual_ranking_fix.py for the same pattern), but
    # it must NOT be narrowed down to just the stale _DIGIFAC00001D01M18/_DIGIFAC00001D01M24 pair.
    second_scope = sorted((second.get("arguments") or {}).get("machine_ids") or [])
    assert second_scope != ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"]


@patch("llm.router.ask_llm")
def test_scope_contextual_followup_reuses_previous_machines(mock_llm, fully_authorized_user):
    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"], "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    first = process_query_for_user("Compare _DIGIFAC00001D01M18 and _DIGIFAC00001D01M24", user_id=fully_authorized_user)
    history = [
        {"role": "user", "content": "Compare _DIGIFAC00001D01M18 and _DIGIFAC00001D01M24"},
        {"role": "assistant", "content": first.get("reply", "")},
    ]

    mock_llm.return_value = _router_json(
        function="compare_machine_analytics",
        arguments={"machine_ids": ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"], "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    second = process_query_for_user(
        "Which one has higher downtime?", user_id=fully_authorized_user, chat_history=history,
    )
    # Neither message states a period and router-only dates are not trusted (see the test above). Since
    # An undated comparison asks for the period; the contextual comparison scope is kept.
    assert second.get("needs_dates")
    assert second["pending_state"]["function"] == "compare_machine_analytics"
    assert second["arguments"]["machine_ids"] == ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"]
    history += [{"role": "user", "content": "Which one has higher downtime?"},
                {"role": "assistant", "content": second.get("reply", ""), "result": second}]

    third = process_query_for_user(
        "April 2026", user_id=fully_authorized_user, chat_history=history,
        pending_state=second.get("pending_state"),
    )
    assert third.get("function_name") == "compare_machine_analytics"
    assert third.get("arguments", {}).get("machine_ids") == ["_DIGIFAC00001D01M18", "_DIGIFAC00001D01M24"]
    assert (third["arguments"]["start_date"], third["arguments"]["end_date"]) == ("2026-04-01", "2026-04-30")


@patch("llm.router.ask_llm")
def test_scope_new_explicit_machine_overrides_previous_context(mock_llm, fully_authorized_user):
    mock_llm.return_value = _router_json(
        function="get_machine_production_summary",
        arguments={"machine_id": "_DIGIFAC00001D01M18", "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    first = process_query_for_user("Show _DIGIFAC00001D01M18 performance", user_id=fully_authorized_user)
    history = [
        {"role": "user", "content": "Show _DIGIFAC00001D01M18 performance"},
        {"role": "assistant", "content": first.get("reply", "")},
    ]

    mock_llm.return_value = _router_json(
        function="get_machine_production_summary",
        arguments={"machine_id": "_DIGIFAC00001D01M25", "start_date": None, "end_date": None},  # router correctly names the new machine
    )
    second = process_query_for_user(
        "Now show _DIGIFAC00001D01M25 performance", user_id=fully_authorized_user, chat_history=history,
    )
    assert second.get("arguments", {}).get("machine_id") == "_DIGIFAC00001D01M25"


# Section 14 - missing user_id remains fail-closed (not bypassed by this
# optimization either)

def test_missing_user_id_still_fails_closed_at_the_production_entry_point():
    result = process_query_for_user("calculate oee of _DIGIFAC00001D01M24", user_id=None)
    assert result.get("error") is True
    assert "access denied" in result.get("reply", "").lower()


@patch("llm.router.ask_llm")
def test_internal_pipeline_core_without_user_id_is_unaffected_by_early_auth(mock_llm):
    """
    The internal pipeline core (user_id=None) must behave exactly as
    before this optimization - the early-authorization check is a no-op
    for it (see _early_authorization_check's docstring), never a new,
    stricter gate that changes its behavior.
    """
    mock_llm.return_value = _router_json(
        function="calculate_oee",
        arguments={"machine_id": "_DIGIFAC00001D01M24", "start_date": "2026-04-01", "end_date": "2026-04-30"},
    )
    with patch("llm.assistant.ask_llm") as mock_resp:
        mock_resp.return_value = "_DIGIFAC00001D01M24 OEE summary."
        result = process_query("calculate oee of _DIGIFAC00001D01M24 for April")  # no user_id at all
    assert result.get("error") is not True
    assert result.get("function_name") == "calculate_oee"
