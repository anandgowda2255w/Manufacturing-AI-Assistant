"""Regression tests for the P4 pipeline fixes.

Everything here is synthetic: machine names, shift rows and counters are produced by the test itself, and the
fake repository is a TEST DOUBLE. Nothing in this file verifies FactoryDB data or FactoryDB business numbers; it
verifies MFGAI's own resolution, routing, coverage and failure-isolation logic.
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from analytics import analytics_engine
from factory_data import production_screen
from llm import assistant, function_selector as fs, machine_resolver as mr

# Registry deliberately contains prefix-colliding names; none of it is read by production code.
NAMES = ["HMC-1", "HMC-2", "HMC-3", "VC-3", "VC-9", "VC-38", "VC-380", "VTL-1", "VTL-4", "VTL-14", "DCMC-1", "SPM 5"]
MACHINES = [{"machine_id": f"_FACTORY00001D01M{i + 1:02d}", "machine_name": n} for i, n in enumerate(NAMES)]
ID = {m["machine_name"]: m["machine_id"] for m in MACHINES}
DB = {"min_date": "2024-01-01", "max_date": "2026-10-29", "reference_date": "2026-10-30", "timezone": "Asia/Kolkata"}


@pytest.fixture()
def registry():
    mr._resolver = None
    with patch.object(mr, "get_all_machines", return_value=MACHINES):
        yield
    mr._resolver = None


# --------------------------------------------------------------------------- machine resolution
@pytest.mark.parametrize("text,expected", [
    ("How many parts has VC-38 produced overall?", ["VC-38"]),
    ("production of VC38", ["VC-38"]), ("production of vc 38", ["VC-38"]), ("production of vc_38.", ["VC-38"]),
    ("production of VC-3", ["VC-3"]), ("production of VC-380", ["VC-380"]),
    ("Compare HMC-2 and VC-38", ["HMC-2", "VC-38"]), ("vc-38 vs vc-3 vs vc-380", ["VC-38", "VC-3", "VC-380"]),
    ("vtl4 and VTL-14", ["VTL-4", "VTL-14"]), ("SPM5 output", ["SPM 5"]), ("show a plant-wide summary", []),
])
def test_machine_names_match_whole_tokens_only(registry, text, expected):
    assert fs.extract_machine_mentions(text, allow_fallback_span=False) == [ID[n] for n in expected]


def test_duplicate_names_are_never_resolved_arbitrarily():
    dup = MACHINES + [{"machine_id": "OTHER-ID", "machine_name": "hmc 2"}]
    assert mr.find_machine_names("production of HMC-2", dup) == []


def test_a_machine_added_to_the_registry_needs_no_code_change():
    extra = MACHINES + [{"machine_id": "_NEW_M99", "machine_name": "ZZ-77"}]
    assert mr.find_machine_names("how much did zz77 make", extra) == ["_NEW_M99"]


# --------------------------------------------------------------------------- the seven questions: routing
@pytest.mark.parametrize("query,function,machines", [
    ("How many parts has VC-38 produced overall?", "get_machine_production_summary", ["VC-38"]),
    ("Show total production of VTL-4 for the complete available dataset.", "get_machine_production_summary", ["VTL-4"]),
    ("Compare the total production of HMC-2 and VC-38 from April 2025 to May 2025.", "get_production_summary", ["HMC-2", "VC-38"]),
    ("Show production trends for VTL-4 during April 2025.", "get_machine_production_summary", ["VTL-4"]),
    ("Show production records for HMC-2 between 23 September 2025 and 28 October 2025.", "get_production_output", ["HMC-2"]),
    ("Which shift produced the most parts on HMC-2 during April 2025?", "get_machine_production_summary", ["HMC-2"]),
    ("Show a plant-wide production summary.", "get_production_summary", []),
    ("How many parts has VC38 produced overall?", "get_machine_production_summary", ["VC-38"]),
    ("Show lifetime production of vtl 14", "get_machine_production_summary", ["VTL-14"]),
])
def test_questions_route_without_clarification(registry, query, function, machines):
    sel = fs._specialized_tool_selection(query)
    assert sel and sel["function"] == function
    args = sel["arguments"]
    got = args.get("machine_ids") or ([args["machine_id"]] if args.get("machine_id") else [])
    assert got == [ID[n] for n in machines]


def test_explicit_dates_win_and_complete_history_fills_the_envelope(registry):
    sel = fs._specialized_tool_selection("Show production of HMC-2 from April 2025 to May 2025")
    a = assistant._resolve_dates_from_query("Show production of HMC-2 from April 2025 to May 2025", dict(sel["arguments"]), DB)
    assert (a["start_date"], a["end_date"]) == ("2025-04-01", "2025-05-31")
    q = "How many parts has VC-38 produced overall?"
    a = assistant._resolve_dates_from_query(q, dict(fs._specialized_tool_selection(q)["arguments"]), DB)
    assert (a["start_date"], a["end_date"]) == (DB["min_date"], DB["max_date"])


# --------------------------------------------------------------------------- history bounds diagnostics
class BoundsRepo:
    def __init__(self, result=None, exc=None):
        self.result, self.exc = result, exc

    def machine_history_bounds(self, machine_id):
        if self.exc:
            raise self.exc
        return self.result


def _bounds(repo, mid="M1"):
    with patch("backend.manufacturing_source.get_service", return_value=SimpleNamespace(repo=repo)):
        return analytics_engine.get_machine_db_date_range(mid)


def test_bounds_ok_is_per_machine_and_dated():
    r = _bounds(BoundsRepo({"status": "OK", "min": datetime(2025, 3, 2, 8), "max": datetime(2026, 1, 9, 9),
                            "source": "machinerealtimehistory", "machine_id": "M1"}))
    assert (r["min_date"], r["max_date"], r["source"]) == ("2025-03-02", "2026-01-09", "machinerealtimehistory")


@pytest.mark.parametrize("status", ["UNKNOWN_MACHINE", "UNSUPPORTED_HISTORY_TYPE", "NO_ROWS"])
def test_bounds_failures_report_their_actual_reason(status):
    r = _bounds(BoundsRepo({"status": status, "source": None, "message": f"because {status}"}))
    assert r["min_date"] is None and r["reason_code"] == status and status in r["message"]


def test_database_error_is_reported_as_failure_not_missing_history():
    from factory_data.errors import FactoryDataSourceError
    err = FactoryDataSourceError("statement timeout while reading history")
    r = _bounds(BoundsRepo(exc=err))
    assert r["min_date"] is None and r["reason_code"] == "SOURCE_ERROR"
    assert "could not be read" in r["message"] and "statement timeout" in r["message"]


def test_complete_history_message_carries_the_real_reason():
    with patch.object(assistant, "get_machine_db_date_range",
                      return_value={"min_date": None, "max_date": None, "reason_code": "NO_ROWS",
                                    "message": "No rows exist in machinerealtimehistory for machine X."}):
        _, err = assistant._machine_complete_dataset_range(
            "total production of X overall", {"machine_id": "X"}, DB, "get_machine_production_summary")
    assert "No rows exist in machinerealtimehistory" in err and "NO_ROWS" in err


# --------------------------------------------------------------------------- production screen: fleet behaviour
class ScreenRepo:
    """Test double. ``spans`` = per-machine (first, last) date; ``parts`` = parts produced per shift."""
    supports_source_daily_view_fallback = True

    def __init__(self, spans, history_types=None, fail=None, parts=2):
        self.spans, self.fail, self.parts = spans, set(fail or []), parts
        self.history_types = history_types or {}
        self.queries = []

    def shift_rows(self):
        t = lambda h: datetime(2000, 1, 1, h)
        return [{"slno": 1, "name": "S1", "start": t(6), "end": t(14)}, {"slno": 2, "name": "S2", "start": t(14), "end": t(22)},
                {"slno": 3, "name": "S3", "start": t(22), "end": t(6)}]

    def history_date_range(self):
        lo = min(a for a, _ in self.spans.values()); hi = max(b for _, b in self.spans.values())
        return {"min": datetime.combine(lo, datetime.min.time()), "max": datetime.combine(hi, datetime.min.time())}

    def get_machine(self, mid):
        if mid not in self.spans:
            return None
        return SimpleNamespace(machine_id=mid, machine_name=f"name-{mid}", history_type=self.history_types.get(mid, 1))

    def machine_history_bounds(self, mid):
        if mid in self.spans:
            lo, hi = self.spans[mid]
            return {"status": "OK", "min": datetime.combine(lo, datetime.min.time()),
                    "max": datetime.combine(hi, datetime.min.time()), "source": "machinerealtimehistory"}
        return {"status": "UNKNOWN_MACHINE", "message": f"{mid} unknown"}

    def existing_views(self, mid, days):
        return list(days)

    def history_rows_exist(self, mid, window):
        return True

    def production_screen_shift_rows(self, machine, window, end, known_views=None, counter_lookback_start=None):
        if machine.machine_id in self.fail:
            raise RuntimeError("synthetic read failure")
        self.queries.append((machine.machine_id, window.start))
        return [{"machine_id": machine.machine_id, "program": "P", "product_id": "X", "work_order_id": "W",
                 "standard_cycle_time": "10", "tpct": str(k), "starttime": window.start.isoformat(),
                 "endtime": window.end.isoformat(), "duration": "00:05:00", "tpctcount": "1",
                 "runningtime": 10, "othertime": 1} for k in range(self.parts + 1)]


def _calc(repo, ids, start, end):
    with patch("backend.authorization.get_authorized_machine_ids", return_value=set(ids)):
        return production_screen.calculate("u", ids, start, end, service=SimpleNamespace(repo=repo))


D = date


def test_each_machine_is_judged_against_its_own_history_for_a_complete_request():
    repo = ScreenRepo({"A": (D(2025, 1, 1), D(2025, 1, 3)), "B": (D(2025, 1, 2), D(2025, 1, 3))})
    r = _calc(repo, ["A", "B"], "2025-01-01", "2025-01-03")
    assert r["status"] == "success" and r["data"]["coverage_state"] == "COMPLETE"
    per = {m["machine_id"]: m for m in r["data"]["machines"]}
    assert per["A"]["coverage"]["effective_start"] == "2025-01-01" and per["B"]["coverage"]["effective_start"] == "2025-01-02"
    # B was never queried for a day before its own first record
    assert min(day for mid, day in repo.queries if mid == "B") >= datetime(2025, 1, 2)
    assert r["data"]["total_production"] == sum(m["total_production"] for m in per.values())


def test_explicit_period_outside_a_machines_history_is_partial_not_zero():
    repo = ScreenRepo({"A": (D(2025, 1, 1), D(2025, 1, 5)), "B": (D(2025, 1, 4), D(2025, 1, 5))})
    r = _calc(repo, ["A", "B"], "2025-01-01", "2025-01-02")        # B has nothing in this window
    assert r["status"] == "partial"
    assert [m["machine_id"] for m in r["data"]["machines"]] == ["A"]
    assert "outside this machine's recorded history" in r["data"]["excluded_machines"]["B"]
    assert r["data"]["coverage_state"] == "PARTIAL"


def test_one_failing_machine_does_not_erase_the_fleet_result():
    repo = ScreenRepo({m: (D(2025, 1, 1), D(2025, 1, 2)) for m in "ABC"}, fail=["B"],
                      history_types={"C": 2})
    r = _calc(repo, ["A", "B", "C"], "2025-01-01", "2025-01-02")
    assert r["status"] == "partial" and [m["machine_id"] for m in r["data"]["machines"]] == ["A"]
    assert set(r["data"]["excluded_machines"]) == {"B", "C"}
    assert "RuntimeError" in r["data"]["excluded_machines"]["B"]
    assert "history type" in r["data"]["excluded_machines"]["C"]
    assert r["data"]["total_production"] == r["data"]["machines"][0]["total_production"] > 0


def test_single_machine_failure_still_reports_the_actual_error():
    repo = ScreenRepo({"A": (D(2025, 1, 1), D(2025, 1, 2))}, fail=["A"])
    r = _calc(repo, ["A"], "2025-01-01", "2025-01-02")
    assert r["status"] == "error" and "RuntimeError" in r["message"]


def test_unknown_machine_is_invalid_not_empty():
    r = _calc(ScreenRepo({"A": (D(2025, 1, 1), D(2025, 1, 2))}), ["NOPE"], "2025-01-01", "2025-01-02")
    assert r["status"] == "error" and "not configured" in r["message"]


def test_unauthorized_machine_is_denied_before_any_query():
    repo = ScreenRepo({"A": (D(2025, 1, 1), D(2025, 1, 2))})
    with patch("backend.authorization.get_authorized_machine_ids", return_value=set()):
        r = production_screen.calculate("u", ["A"], "2025-01-01", "2025-01-02", service=SimpleNamespace(repo=repo))
    assert r["state"] == "UNAUTHORIZED" and repo.queries == []


def test_production_screen_reads_permission_scope_once_for_a_multi_machine_request():
    repo = ScreenRepo({"A": (D(2025, 1, 1), D(2025, 1, 1)),
                       "B": (D(2025, 1, 1), D(2025, 1, 1))})
    with patch("backend.authorization.get_authorized_machine_ids", return_value={"A", "B"}) as lookup:
        result = production_screen.calculate("u", ["A", "B"], "2025-01-01", "2025-01-01",
                                             service=SimpleNamespace(repo=repo))

    assert result["status"] == "success"
    lookup.assert_called_once_with("u")


def test_fleet_size_is_dynamic():
    ids = [f"_FACTORY00001D01M{i:02d}" for i in range(1, 41)]
    repo = ScreenRepo({i: (D(2025, 1, 1), D(2025, 1, 1)) for i in ids}, parts=1)
    r = _calc(repo, ids, "2025-01-01", "2025-01-01")
    assert len(r["data"]["machines"]) == 40 and r["data"]["coverage_state"] == "COMPLETE"
    assert r["data"]["total_production"] == 40 * 3 * 1          # 3 configured shifts, 1 part each
    assert {s["shift"] for s in r["data"]["shift_totals"]} == {"S1", "S2", "S3"}
