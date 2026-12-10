from unittest.mock import patch

from analytics import analytics_engine
from factory_data.results import Result, Status
from factory_data.service import ManufacturingService


def test_plant_downtime_keeps_partial_machine_coverage_and_distinguishes_zero():
    partial = Result.partial({"machines": {
        "_FACTORY00001D01M13": {"status": "SUCCESS", "data": {"machine_name": "VC-6",
                                                   "total_downtime_seconds": 0, "reasons": []}},
        "_FACTORY00001D01M16": {"status": "NO_DATA", "reason_code": "NO_MATCHING_RECORDS",
                 "message": "No history."},
        "_FACTORY00001D01M18": {"status": "UNAVAILABLE", "reason_code": "SOURCE_UNAVAILABLE",
                 "message": "View unavailable."},
    }}, "MACHINE_RESULTS_MIXED", "Partial", warnings=["partial source"])
    service = type("Service", (), {"downtime": lambda *a, **kw: partial})()
    with (patch("backend.manufacturing_source.get_service", return_value=service),
          patch("analytics.engine.downtime._period", return_value=object()),
          patch("analytics.engine.downtime._scope", return_value=((['_FACTORY00001D01M13', '_FACTORY00001D01M16', '_FACTORY00001D01M18'], False), None))):
        result = analytics_engine.get_downtime_analytics("2025-01-01", "2025-01-31")

    assert result["state"] == "PARTIAL"
    assert "The total is partial" in result["message"]
    assert result["data"]["coverage"] == {
        "requested": 3, "succeeded": 1, "no_data": 1, "unavailable": 1, "failed": 0}
    rows = {row["machine_id"]: row for row in result["data"]["machines"]}
    assert rows["_FACTORY00001D01M13"]["state"] == "SUCCESS" and rows["_FACTORY00001D01M13"]["downtime_minutes"] == 0
    assert rows["_FACTORY00001D01M16"]["state"] == "NO_DATA" and rows["_FACTORY00001D01M16"]["downtime_minutes"] is None
    assert rows["_FACTORY00001D01M18"]["state"] == "UNAVAILABLE" and rows["_FACTORY00001D01M18"]["downtime_minutes"] is None


def test_all_no_data_fan_out_retains_each_machine_state():
    service = object.__new__(ManufacturingService)
    service.resolve_machines = lambda *a, **kw: Result.success({"machine_ids": ["_FACTORY00001D01M13", "_FACTORY00001D01M16"]})
    result = service._fan_out(lambda mid: Result.no_data(f"No rows for {mid}"), None, True,
                              always_group=True)
    assert result.status == Status.NO_DATA
    assert set(result.data["machines"]) == {"_FACTORY00001D01M13", "_FACTORY00001D01M16"}
    assert result.data["status_by_machine"] == {"_FACTORY00001D01M13": "NO_DATA", "_FACTORY00001D01M16": "NO_DATA"}


def test_all_failed_downtime_queries_are_not_summarized_as_no_data():
    machine_error = Result.error("Database query failed.", reason_code="QUERY_FAILED").to_dict()
    failed = Result.partial({"machines": {"_FACTORY00001D01M13": machine_error}}, "MACHINE_RESULTS_MIXED",
                            "Not every machine returned a complete result.")
    service = type("Service", (), {"downtime": lambda *a, **kw: failed})()
    with (patch("backend.manufacturing_source.get_service", return_value=service),
          patch("analytics.engine.downtime._period", return_value=object()),
          patch("analytics.engine.downtime._scope", return_value=((['_FACTORY00001D01M13'], True), None))):
        result = analytics_engine.get_downtime_analytics("2025-01-01", "2025-01-31")

    assert result["state"] == "ERROR"
    assert result["reason_code"] == "MACHINE_QUERY_FAILED"
    assert "Downtime queries failed" in result["message"]
    assert result["data"]["total_downtime_minutes"] is None
    assert result["data"]["coverage"]["failed"] == 1
    assert result["data"]["machines"][0]["message"] == "Database query failed."
