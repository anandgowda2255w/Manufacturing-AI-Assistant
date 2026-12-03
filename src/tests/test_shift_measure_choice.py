"""A shift comparison that names no measure asks which one (OEE, production, downtime, rejections) as buttons,
keeping the machine, shifts and period; the chosen measure runs the shift analysis."""
from unittest.mock import patch

import pytest

from llm import assistant


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("COSMOS_ALLOW_UNAUTHENTICATED_PIPELINE", "1")
    with patch.object(assistant, "extract_machine_mentions", return_value=["_DIGIFAC00001D01M13"]), \
            patch.object(assistant, "_machine_name_only", return_value="VTL-1"):
        yield


def test_no_measure_asks_with_buttons(env):
    r = assistant.process_query("Compare shift A and shift B for _DIGIFAC00001D01M13 on 2026-05-10")
    assert r["reply"] == ("Compare shifts A and B of VTL-1 on 10-May-2026 by which measure: "
                          "OEE, Production, Downtime or Rejections?")
    pending = r["pending_state"]
    assert pending["function"] == "get_shift_analytics"
    assert pending["arguments"] == {"machine_id": "_DIGIFAC00001D01M13", "start_date": "2026-05-10", "end_date": "2026-05-10"}
    assert [o[1] for o in pending["choose"]["options"]] == ["oee", "production", "downtime", "rejection"]


@pytest.mark.parametrize("answer,metric", [("OEE", "oee"), ("production", "production"),
                                           ("Downtime please", "downtime"), ("rejections", "rejection")])
def test_the_chosen_measure_runs_the_shift_analysis(env, answer, metric):
    pending = assistant.process_query("Compare shift A and shift B for _DIGIFAC00001D01M13 on 2026-05-10")["pending_state"]
    calls = []
    with patch.object(assistant, "_execute_and_respond",
                      side_effect=lambda fn, args, q, *a, **k: calls.append((fn, args, q)) or {"reply": "ok"}):
        assistant.process_query(answer, pending_state=pending)
    fn, args, question = calls[0]
    assert fn == "get_shift_analytics" and args["metric"] == metric and args["machine_id"] == "_DIGIFAC00001D01M13"
    assert args["start_date"] == "2026-05-10" and "shift A and shift B" in question


def test_a_missing_period_is_asked_after_the_measure(env):
    pending = assistant.process_query("Compare shift A and shift B for _DIGIFAC00001D01M13")["pending_state"]
    r = assistant.process_query("OEE", pending_state=pending)
    assert r["needs_dates"] is True and r["pending_state"]["arguments"]["metric"] == "oee"


@pytest.mark.parametrize("query", ["Compare OEE of shift A and shift B for _DIGIFAC00001D01M13 on 2026-05-10",
                                   "shift-wise OEE of _DIGIFAC00001D01M13 on 2026-05-10", "OEE of _DIGIFAC00001D01M13 on 2026-05-10"])
def test_a_named_measure_or_no_shift_pair_is_not_asked(env, query):
    assert assistant._shift_measure_choice(query) is None
