"""End-to-end: the seven reported questions through the REAL authenticated pipeline and REAL analytics code.

Test doubles: the repository (synthetic rows) and the LLM (must never be needed for these questions).
This proves MFGAI's routing, date resolution, per-machine coverage and response generation; it does NOT
prove FactoryDB numbers (no FactoryDB database is involved).
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from analytics import analytics_engine
from llm import assistant, machine_resolver as mr
from tests.support import test_identities
from tests.test_p4_pipeline_regression import ScreenRepo, NAMES, MACHINES, ID

D = date


class FleetRepo(ScreenRepo):
    """VC-38 starts late in the fleet; VTL-14 is configured for the unsupported history type."""

    def __init__(self):
        spans = {m["machine_id"]: (D(2025, 1, 1), D(2025, 6, 30)) for m in MACHINES}
        spans[ID["VC-38"]] = (D(2025, 4, 20), D(2025, 6, 30))
        spans[ID["VTL-4"]] = (D(2025, 1, 1), D(2025, 4, 30))
        super().__init__(spans, history_types={ID["VTL-14"]: 2}, parts=1)


@pytest.fixture()
def world():
    mr._resolver = None
    repo = FleetRepo()
    service = SimpleNamespace(repo=repo)
    user = test_identities.make_user("operator", [m["machine_id"] for m in MACHINES])
    from backend import authorization
    with patch.object(mr, "get_all_machines", return_value=MACHINES), \
         patch.object(analytics_engine, "get_service", return_value=service), \
         patch("backend.manufacturing_source.get_service", return_value=service), \
         patch.object(assistant, "classify_query", return_value={"intent": "manufacturing",
                                                                 "query_class": "MANUFACTURING_ANALYTICS"}), \
         patch.object(assistant, "_application_reference_date", return_value=D(2026, 10, 30)), \
         patch.object(authorization, "is_machine_authorized", return_value=True), \
         patch.object(authorization, "get_authorized_machine_ids",
                      return_value=[m["machine_id"] for m in MACHINES]), \
         patch("llm.router.ask_llm", side_effect=AssertionError("LLM must not be needed")), \
         patch.object(assistant, "ask_llm", side_effect=AssertionError("LLM must not be needed"), create=True):
        yield repo, user
    mr._resolver = None


def ask(world, q):
    repo, user = world
    return assistant.process_query_for_user(q, user["user_id"]), repo


def text(resp):
    return resp.get("reply") or resp.get("summary") or ""


def test_A_complete_history_uses_the_machines_own_recorded_span(world):
    resp, repo = ask(world, "How many parts has VC-38 produced overall?")
    assert resp.get("needs_params") is not True and "could not be determined" not in text(resp)
    days = {d.date() for mid, d in repo.queries if mid == ID["VC-38"]}
    assert min(days) >= D(2025, 4, 20) - __import__("datetime").timedelta(days=1) and max(days) <= D(2025, 7, 1)
    assert "parts" in text(resp)


def test_B_vtl4_complete_dataset(world):
    resp, repo = ask(world, "Show total production of VTL-4 for the complete available dataset.")
    assert resp.get("needs_params") is not True and "parts" in text(resp)
    assert max(d.date() for mid, d in repo.queries if mid == ID["VTL-4"]) <= D(2025, 5, 1)


def test_C_comparison_selects_machine_wise_without_asking(world):
    resp, _ = ask(world, "Compare the total production of HMC-2 and VC-38 from April 2025 to May 2025.")
    t = text(resp)
    assert resp.get("needs_params") is not True and "machine-wise" not in t.lower()
    assert "HMC-2" in t or ID["HMC-2"] in t
    assert "VC-38" in t or ID["VC-38"] in t
    # VC-38's recorded history starts mid-April, so the reply must say why no winner is declared
    assert "recorded history is 2025-04-20 to 2025-06-30" in t and "not counted as zero" in t


def test_D_production_trend_asks_no_metric_question(world):
    resp, _ = ask(world, "Show production trends for VTL-4 during April 2025.")
    assert resp.get("needs_params") is not True and "metric" not in text(resp).lower()


def test_F_shift_question_uses_configured_shifts_without_clarifying(world):
    resp, _ = ask(world, "Which shift produced the most parts on HMC-2 during April 2025?")
    t = text(resp)
    assert "clarify" not in t.lower() and "schedule" not in t.lower()
    assert all(s in t for s in ("S1", "S2", "S3"))          # the configured shift names, read from the repo


def test_G_plant_wide_summary_reports_every_machine_and_names_unusable_ones(world):
    resp, repo = ask(world, "Show a plant-wide production summary.")
    t = text(resp)
    assert resp.get("needs_params") is not True
    assert "By machine: " in t
    # VTL-14 (unsupported history type) is surfaced as unusable, never silently dropped or counted as zero
    assert ("VTL-14" in t or ID["VTL-14"] in t) and "missing data rather than zero" in t.lower()
    assert "plant result is incomplete" in t or "incomplete" in t
    assert len({mid for mid, _ in repo.queries}) == len(MACHINES) - 1
