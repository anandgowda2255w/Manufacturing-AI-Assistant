from factory_data.production_screen import _rows_from_response


def test_counter_increase_emits_one_row_with_accumulated_interval_times():
    payload = [[
        {"machineid": "_FACTORY00001D01M13", "tpct": "7.0", "starttime": "2026-10-01T08:00:00",
         "duratin": "00:05:00", "runningtime": 60, "othertime": 30},
        {"machineid": "_FACTORY00001D01M13", "tpct": "7.9", "starttime": "2026-10-01T08:15:00",
         "duratin": "00:15:00", "runningtime": 90, "othertime": 10},
        {"machineid": "_FACTORY00001D01M13", "tpct": "8.0", "starttime": "2026-10-01T08:30:00",
         "duratin": "00:15:00", "runningtime": 120, "othertime": 0},
        {"ShiftName": "Shift A", "DateFormat": "dd-MM-yyyy", "Date": "2026-10-01"},
    ]]
    rows, has_source_rows = _rows_from_response(payload)

    assert has_source_rows
    assert len(rows) == 1
    assert rows[0]["partcount"] == 1
    assert rows[0]["start_time"] == "2026-10-01T08:00:00"
    assert rows[0]["end_time"] == "2026-10-01T08:30:00"
    assert rows[0]["duration"] == 1200
    assert rows[0]["running_time"] == 150
    assert rows[0]["other_time"] == 40


def test_counter_comparison_matches_javascript_integer_prefix_parse_int():
    payload = [[
        {"machineid": "_FACTORY00001D01M13", "tpct": "9.5", "starttime": "2026-10-01T08:00:00"},
        {"machineid": "_FACTORY00001D01M13", "tpct": "10.0", "starttime": "2026-10-01T08:15:00"},
        {"ShiftName": "Shift A", "Date": "2026-10-01"},
    ]]
    rows, _ = _rows_from_response(payload)
    assert len(rows) == 1
    assert rows[0]["partcount"] == 1


def test_counter_does_not_emit_for_equal_integer_prefix_and_shift_count_resets():
    payload = [
        [
            {"machineid": "_FACTORY00001D01M13", "tpct": "7.0", "starttime": "2026-10-01T08:00:00"},
            {"machineid": "_FACTORY00001D01M13", "tpct": "7.9", "starttime": "2026-10-01T08:15:00"},
            {"ShiftName": "A", "Date": "2026-10-01"},
        ],
        [
            {"machineid": "_FACTORY00001D01M13", "tpct": "30.0", "starttime": "2026-10-01T16:00:00"},
            {"machineid": "_FACTORY00001D01M13", "tpct": "31.0", "starttime": "2026-10-01T16:15:00"},
            {"ShiftName": "B", "Date": "2026-10-01"},
        ],
    ]
    rows, _ = _rows_from_response(payload)
    assert [row["partcount"] for row in rows] == [1]
    assert [row["shift"] for row in rows] == ["B"]
