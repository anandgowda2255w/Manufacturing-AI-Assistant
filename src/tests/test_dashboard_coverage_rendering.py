from types import SimpleNamespace


def test_partial_result_warns_and_still_renders_available_records(monkeypatch):
    from dashboard import ui

    events = []
    for method in ("warning", "info", "error", "markdown", "caption", "dataframe"):
        monkeypatch.setattr(ui.st, method, lambda *args, _method=method, **kwargs: events.append(_method))
    monkeypatch.setattr(ui, "build_detail_table", lambda *_: SimpleNamespace(empty=False))
    monkeypatch.setattr(ui, "_render_export_button", lambda *_: events.append("export"))
    response = {
        "function_name": "get_production_output",
        "summary": "Output is partial; two matching rows were returned.",
        "arguments": {}, "recommendations": [], "error": False,
        "raw_data": {"status": "error", "state": "PARTIAL", "message": "One day was unavailable.",
                     "data": [{"pocode": "PO1"}, {"pocode": "PO2"}]},
    }

    ui.render_analysis_result(response)

    assert "warning" in events
    assert "dataframe" in events
    assert "error" not in events


def test_empty_result_is_reported_without_rendering_zero_or_table(monkeypatch):
    from dashboard import ui

    events = []
    monkeypatch.setattr(ui.st, "info", lambda *args, **kwargs: events.append("info"))
    monkeypatch.setattr(ui.st, "dataframe", lambda *args, **kwargs: events.append("dataframe"))
    response = {"function_name": "get_production_output", "arguments": {}, "recommendations": [],
                "raw_data": {"status": "no_data", "state": "NO_DATA", "message": "No matching records.",
                             "data": None}}

    ui.render_analysis_result(response)

    assert events == ["info"]
