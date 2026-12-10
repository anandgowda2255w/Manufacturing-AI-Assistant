from unittest.mock import patch
from datetime import datetime

from analytics import analytics_engine as engine
from factory_data.results import Result, Status
from factory_data.window import TimeWindow


W = TimeWindow(datetime(2026, 10, 1), datetime(2026, 10, 2))
REJECTION_DATA = {
    "total_rejected": 3,
    "by_reason": [],
    "unmatched_reason_quantity": 0,
}


class _Service:
    def __init__(self, rejection_result, production_result):
        self.rejection_result = rejection_result
        self.production_result = production_result

    def rejections(self, *args, **kwargs):
        return self.rejection_result

    def production(self, *args, **kwargs):
        return self.production_result


def test_machine_rejection_does_not_claim_complete_when_denominator_is_unavailable():
    service = _Service(Result.success(REJECTION_DATA),
                       Result.unavailable("daily views missing", reason_code="DAILY_VIEW_NOT_MATERIALISED"))
    with patch("backend.manufacturing_source.get_service", return_value=service), \
            patch("analytics.engine.rejections._resolve_machine", return_value="M1"), \
            patch("analytics.engine.rejections._period", return_value=W):
        result = engine.get_machine_rejection("M1", "2026-10-01", "2026-10-01")

    assert result["state"] == "PARTIAL"
    assert result["reason_code"] == "REJECTION_DENOMINATOR_UNAVAILABLE"
    assert result["data"]["total_rejection"] == 3
    assert result["data"]["total_production"] is None
    assert result["data"]["rejection_rate"] is None
    assert "Processed-count source: UNAVAILABLE" in result["warnings"][0]


def test_zero_verified_production_uses_factory_data_zero_rate_convention():
    service = _Service(Result.success(REJECTION_DATA), Result.success({"part_count": 0}))
    with patch("backend.manufacturing_source.get_service", return_value=service), \
            patch("analytics.engine.rejections._resolve_machine", return_value="M1"), \
            patch("analytics.engine.rejections._period", return_value=W):
        result = engine.get_machine_rejection("M1", "2026-10-01", "2026-10-01")

    assert result["state"] == "SUCCESS"
    assert result["data"]["total_production"] == 0
    assert result["data"]["rejection_rate"] == 0.0


def test_machine_rejection_withholds_rate_when_count_has_partial_counter_coverage():
    production = Result.success({"part_count": 100, "counter_quality": {
        "recorded_seconds": 3_600, "period_seconds": 7_200,
    }})
    service = _Service(Result.success(REJECTION_DATA), production)
    with patch("backend.manufacturing_source.get_service", return_value=service), \
            patch("analytics.engine.rejections._resolve_machine", return_value="M1"), \
            patch("analytics.engine.rejections._period", return_value=W):
        result = engine.get_machine_rejection("M1", "2026-10-01", "2026-10-01")

    assert result["state"] == "PARTIAL"
    assert result["data"]["total_production"] == 100  # observed count is retained
    assert result["data"]["production_count_complete"] is False
    assert result["data"]["production_denominator_status"] == "PARTIAL_COUNTER_COVERAGE"
    assert result["data"]["rejection_rate"] is None


def test_plant_rejection_marks_missing_processed_count_denominator_partial():
    rejection_result = Result.success({"machines": {
        "M1": {"status": "SUCCESS", "data": REJECTION_DATA},
    }})
    production_result = Result.partial({"machines": {
        "M1": {"status": "UNAVAILABLE", "reason_code": "DAILY_VIEW_NOT_MATERIALISED", "data": None},
    }}, "MACHINE_RESULTS_MIXED", "Production data incomplete")
    service = _Service(rejection_result, production_result)
    with patch("backend.manufacturing_source.get_service", return_value=service), \
            patch("analytics.engine.rejections._scope", return_value=((("M1",), False), None)), \
            patch("analytics.engine.rejections._period", return_value=W):
        result = engine.get_rejection_analytics("2026-10-01", "2026-10-01", ["M1"])

    assert result["state"] == "PARTIAL"
    assert result["data"][0]["rejection_count"] == 3
    assert result["data"][0]["production_count"] is None
    assert result["data"][0]["rejection_rate"] is None
    assert "M1 (UNAVAILABLE)" in result["warnings"][-1]
