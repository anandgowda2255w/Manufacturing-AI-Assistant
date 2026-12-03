from llm.assistant import _tool_error_response


def test_partial_tool_envelope_preserves_data_for_frontend_rendering():
    raw = {"status": "error", "state": "PARTIAL", "message": "Some coverage is missing.",
           "data": {"records": [{"id": "verified-row"}]}}
    response = _tool_error_response("get_production_output", {}, raw)

    assert response["error"] is False
    assert response["raw_data"] is raw
    assert response["raw_data"]["data"]["records"] == [{"id": "verified-row"}]


def test_failed_tool_envelope_remains_terminal():
    raw = {"status": "error", "state": "ERROR", "message": "Database timed out.", "data": None}
    response = _tool_error_response("get_production_output", {}, raw)

    assert response["error"] is True
    assert response["raw_data"]["state"] == "ERROR"
