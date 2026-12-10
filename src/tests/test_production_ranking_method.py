"""Production comparisons/rankings share FactoryDB's Production-screen values."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from analytics import analytics_engine as analytics


class _Repo:
    def __init__(self, ids):
        self.machines = [SimpleNamespace(machine_id=mid, machine_name=f"Machine {mid}") for mid in ids]

    def list_machines(self):
        return self.machines


def _service(ids):
    return SimpleNamespace(repo=_Repo(ids))


def _screen_result(rows, state="SUCCESS", excluded=None):
    return {
        "status": "success" if state == "SUCCESS" else "partial",
        "state": state,
        "message": "screen calculation",
        "excluded_machines": excluded or {},
        "data": {"machines": rows},
    }


def _screen_machine(mid, total, coverage="COMPLETE"):
    return {"machine_id": mid, "machine_name": f"Machine {mid}", "total_production": total,
            "coverage": {"state": coverage}}


def test_production_ranking_uses_production_screen_and_orders_its_values():
    ids = ["A", "B", "C"]
    svc = _service(ids)
    screen = _screen_result([_screen_machine("A", 10), _screen_machine("B", 30), _screen_machine("C", 20)])
    with patch("backend.manufacturing_source.get_service", return_value=svc), \
         patch("analytics.engine.ranking._period", return_value=object()), \
         patch("factory_data.production_screen.calculate", return_value=screen) as calculate:
        result = analytics.rank_machines_by_metric("production", start_date="2025-05-20",
                                                    end_date="2025-05-30", machine_ids=ids,
                                                    user_id="operator-1")

    calculate.assert_called_once_with("operator-1", ids, "2025-05-20", "2025-05-30")
    assert result["state"] == "SUCCESS"
    assert result["data"]["calculation_method"] == "production_screen"
    assert result["data"]["ranking"][0]["machine_id"] == "B"
    assert result["data"]["ranking"][0]["value"] == 30


def test_partial_production_coverage_cannot_name_an_overall_winner():
    ids = ["A", "B"]
    svc = _service(ids)
    screen = _screen_result([_screen_machine("A", 50), _screen_machine("B", 2, "PARTIAL")],
                            state="PARTIAL")
    with patch("backend.manufacturing_source.get_service", return_value=svc), \
         patch("analytics.engine.ranking._period", return_value=object()), \
         patch("factory_data.production_screen.calculate", return_value=screen):
        result = analytics.rank_machines_by_metric("production", start_date="2025-05-20",
                                                    end_date="2025-05-30", machine_ids=ids,
                                                    user_id="operator-1")

    assert result["state"] == "PARTIAL"
    assert result["status"] == "partial"
    assert result["data"]["coverage_complete"] is False
    assert "top" not in result["data"]                  # no overall winner from partially covered values
    # The partially covered machine is listed with its value and marked, never hidden or zeroed
    rows = {r["machine_id"]: r for r in result["data"]["ranking"]}
    assert rows["A"]["value"] == 50 and rows["A"]["partial_coverage"] is False
    assert rows["B"]["value"] == 2 and rows["B"]["partial_coverage"] is True


def test_production_comparison_uses_screen_output_and_marks_incomplete_scope():
    ids = ["A", "B"]
    svc = _service(ids)
    screen = _screen_result([_screen_machine("A", 100), _screen_machine("B", 5, "PARTIAL")],
                            state="PARTIAL")
    other_metrics = {mid: {"downtime": 1, "rejection": 0, "availability": 90,
                           "performance": 80, "quality": 100, "oee": 72}
                     for mid in ids}
    with patch("backend.manufacturing_source.get_service", return_value=svc), \
         patch("analytics.engine.comparison._period", return_value=object()), \
         patch("analytics.engine.comparison._metric_table", return_value=(other_metrics, {})), \
         patch("factory_data.production_screen.calculate", return_value=screen) as calculate:
        result = analytics.compare_machine_analytics(ids, "2025-05-20", "2025-05-30", user_id="operator-1")

    calculate.assert_called_once_with("operator-1", ids, "2025-05-20", "2025-05-30")
    assert result["state"] == "PARTIAL"
    assert result["calculation_method"] == "production_screen"
    # B's production covers only part of the period: its value is shown and flagged (never hidden, never zero),
    # the comparison stays PARTIAL, and B's other metrics stay in the comparison.
    assert [(r["machine_id"], r["production"]) for r in result["data"]] == [("A", 100), ("B", 5)]
    b = next(r for r in result["data"] if r["machine_id"] == "B")
    assert b["partial_coverage"] == ["production"] and b["downtime"] == 1


def test_comparison_without_identity_is_denied_before_manufacturing_queries():
    with patch("backend.manufacturing_source.get_service", side_effect=AssertionError("must not query without identity")), \
         patch("analytics.engine.comparison._metric_table", side_effect=AssertionError("must not query without identity")):
        result = analytics.compare_machine_analytics(
            ["A", "B"], "2025-05-20", "2025-05-30", user_id=None,
        )

    assert result["state"] == "UNAUTHORIZED"
    assert result["reason_code"] == "AUTHENTICATED_USER_REQUIRED"


def test_production_rank_without_identity_is_denied_before_registry_lookup():
    with patch("backend.manufacturing_source.get_service", side_effect=AssertionError("must not query without identity")):
        result = analytics.rank_machines_by_metric(
            "production", start_date="2025-05-20", end_date="2025-05-30", user_id=None,
        )

    assert result["state"] == "UNAUTHORIZED"
    assert result["reason_code"] == "AUTHENTICATED_USER_REQUIRED"


def test_period_resolution_reads_shift_configuration_once_for_long_range():
    class Repo:
        calls = 0

        def shift_rows(self):
            self.calls += 1
            return [
                {"slno": 1, "name": "A", "start": datetime(2000, 1, 1, 6), "end": datetime(2000, 1, 1, 14)},
                {"slno": 2, "name": "B", "start": datetime(2000, 1, 1, 14), "end": datetime(2000, 1, 1, 22)},
                {"slno": 3, "name": "C", "start": datetime(2000, 1, 1, 22), "end": datetime(2000, 1, 2, 6)},
            ]

    repo = Repo()
    days = analytics._day_windows(SimpleNamespace(repo=repo), "2025-01-01", "2025-12-31")
    assert len(days) == 365
    assert repo.calls == 1
    assert days[0][1].start == datetime(2025, 1, 1, 6)
    assert days[-1][1].end == datetime(2026, 1, 1, 6)
