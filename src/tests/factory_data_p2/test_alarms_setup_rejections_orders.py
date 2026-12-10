from datetime import datetime, timedelta
from factory_data import alarms, orders, rejections, setup_time
from factory_data.repository import AlarmSample, AlarmSetting
from factory_data.results import Status
from factory_data.window import TimeWindow
from tests.factory_data_p2.fake_repo import FakeRepo, machine

W = TimeWindow(datetime(2026, 10, 1, 6), datetime(2026, 10, 1, 14))
T = datetime(2026, 10, 1, 8, 0, 0)


def s(minutes, code, n=1, end_minutes=None):
    return AlarmSample(T + timedelta(minutes=minutes), T + timedelta(minutes=end_minutes) if end_minutes is not None else None, code, n)


# ---- alarms (verified FactoryDB type-specific row/group counts) -------------------------------------------
from factory_data.repository import AlarmEpisode, AlarmEpisodes


def ep(code, start_min, samples=1, end_min=None):
    st = T + timedelta(minutes=start_min)
    return AlarmEpisode(code, st, T + timedelta(minutes=end_min if end_min is not None else start_min), samples)


def alarm_repo(*episodes, source="status", note="orgstatus not requested", rows=100, dups=0, table="machinerealtimehistory"):
    r = FakeRepo()
    r.alarm_settings_rows = [AlarmSetting("101", 1, "Spindle overload", False), AlarmSetting("102", 1, "Door open", True)]
    r.alarm_eps = AlarmEpisodes(tuple(episodes), source, note, table, rows, dups)
    return r


def test_type_one_counts_each_status_13_record_and_does_not_merge_repeated_codes():
    r = alarm_repo(ep("101", 0), ep("101", 10), ep("103", 20))
    res = alarms.get_alarm_history(r, "M1", W)
    d = res.data
    assert res.status == Status.SUCCESS and d["alarm_count"] == 3                    # two 101 records and one 103 record
    assert [e["alarm_code"] for e in d["events"]] == ["101", "101", "103"]
    by = {x["alarm_code"]: x for x in d["by_code"]}
    assert by["101"]["count"] == 2 and by["101"]["duration_seconds"] == 2 * 5
    assert d["counting_unit"] == "records" and "daily-view record" in d["counting_rule"]


def test_sentinel_codes_are_excluded_per_history_type_like_factory_data():
    r = alarm_repo(ep("NA", 0), ep("-1", 5), ep("B", 10), ep("101", 15))
    assert [e["alarm_code"] for e in alarms.get_alarm_history(r, "M1", W).data["events"]] == ["B", "101"]
    r.machines["M1"] = machine("M1", history_type=2)
    assert [e["alarm_code"] for e in alarms.get_alarm_history(r, "M1", W).data["events"]] == ["NA", "101"]


def test_ignored_codes_are_hidden_by_default_and_can_be_included():
    r = alarm_repo(ep("101", 0), ep("102", 5))
    d = alarms.get_alarm_history(r, "M1", W)
    assert [e["alarm_code"] for e in d.data["events"]] == ["101"] and d.data["ignored_episode_count"] == 1
    assert any("hidden" in w for w in d.warnings)
    both = alarms.get_alarm_history(r, "M1", W, include_ignored=True).data
    assert both["alarm_count"] == 2 and {e["ignored_by_setting"] for e in both["events"]} == {True, False}


def test_factory_data_status_source_is_reported_and_parameter_contract_is_preserved():
    r = alarm_repo(ep("101", 0), source="status", note="FactoryDB GetAlarmCount reads status")
    d = alarms.get_alarm_history(r, "M1", W, use_orgstatus="auto").data
    assert d["status_source"] == "status" and "reads status" in d["status_source_reason"]
    assert r.alarm_calls == ["auto"] and "difference_from_factory_data" in d
    alarms.get_alarm_history(r, "M1", W, use_orgstatus="off")
    assert r.alarm_calls == ["auto", "off"]


def test_ignore_alarms_machine_does_not_claim_orgstatus_recovery():
    r = alarm_repo(ep("101", 0), source="status", note="FactoryDB GetAlarmCount reads status")
    r.machines["M1"] = machine("M1", ignore_alarms=True)
    res = alarms.get_alarm_history(r, "M1", W)
    assert res.data["status_source"] == "status" and res.data["machine_ignores_alarms"] is True
    assert not any("orgstatus" in w for w in res.warnings)


def test_unmodified_source_records_and_open_sample_are_reported():
    r = alarm_repo(ep("555", 0), dups=0)
    r.latest_ts = T
    res = alarms.get_alarm_history(r, "M1", W)
    assert res.data["events"][0]["open_at_last_record"] is True
    assert not any("duplicate history row" in w for w in res.warnings) and any("No description" in w for w in res.warnings)
    r.latest_ts = T + timedelta(hours=3)
    assert alarms.get_alarm_history(r, "M1", W).data["events"][0]["open_at_last_record"] is False


def test_no_history_is_no_data_and_history_without_alarms_is_no_data_not_zero_events():
    assert alarms.get_alarm_history(alarm_repo(rows=0), "M1", W).status == Status.NO_DATA
    res = alarms.get_alarm_history(alarm_repo(rows=500), "M1", W)
    assert res.status == Status.NO_DATA and res.data is None


# ---- setup time -----------------------------------------------------------------
def test_setup_keeps_actual_events_and_planned_distinct():
    r = FakeRepo(); r.code_secs = {"2": 1800}; r.setup_events = 3
    r.input_only_data = []
    r.order_data = [{"sapproductionorder": "100123", "picode": 7, "sapsetuptime": "45", "sctsetuptime": "50"}]
    d = setup_time.get_setup_time(r, "M1", W, order="100123").data
    assert d["actual_setup_seconds"] == 1800 and d["setup_event_count"] == 3
    assert d["planned_setup"][0]["planned_setup_raw"] == "45" and "planned_vs_actual" not in d
    assert "unverified" in d["planned_setup_note"]


def test_zero_setup_is_valid_zero_and_type2_has_no_event_count():
    r = FakeRepo(); r.code_secs = {}
    d = setup_time.get_setup_time(r, "M1", W).data
    assert d["actual_setup_seconds"] == 0 and d["setup_event_count"] == 0
    r.machines["M1"] = machine("M1", history_type=2)
    res = setup_time.get_setup_time(r, "M1", W)
    assert res.data["setup_event_count"] is None and any("UNSUPPORTED for this machine" in w for w in res.warnings)
    st = res.data["setup_event_count_status"]
    assert st["status"] == "UNSUPPORTED" and st["reason_code"] == "UNSUPPORTED_HISTORY_TYPE"
    assert res.data["actual_setup_seconds"] == 0                          # the duration is still supported


def test_setup_no_history_is_no_data():
    r = FakeRepo(); r.history_exists = False
    assert setup_time.get_setup_time(r, "M1", W).status == Status.NO_DATA


def test_setup_type_one_does_not_run_unneeded_all_status_aggregation():
    class NoStatusAggregateRepo(FakeRepo):
        def status_seconds_by_status(self, _m, _w):
            raise AssertionError("setup classification query should not run this aggregate")

    r = NoStatusAggregateRepo(); r.code_secs = {"2": 0}
    result = setup_time.get_setup_time(r, "M1", W)
    assert result.status == Status.SUCCESS and result.data["actual_setup_seconds"] == 0


def test_setup_database_failure_is_not_reported_as_zero():
    class BrokenSetupRepo(FakeRepo):
        def setup_episode_count(self, _m, _w):
            raise RuntimeError("simulated database query failure")

    result = setup_time.get_setup_time(BrokenSetupRepo(), "M1", W)
    assert result.status == Status.ERROR
    assert result.reason_code == "SOURCE_READ_FAILED"
    assert result.data is None


def test_setup_episode_query_matches_factory_data_setup_classification_when_driver_is_installed():
    import pytest
    pytest.importorskip("psycopg2.sql")
    from unittest.mock import Mock
    from datetime import datetime
    from factory_data.postgres_repository import PostgresRepository
    from factory_data.window import TimeWindow

    repo = PostgresRepository.__new__(PostgresRepository)
    repo.existing_views = Mock(return_value=[])
    repo.history_rows_exist = Mock(return_value=True)
    repo._q = Mock(return_value=[(2,)])
    window = TimeWindow(datetime(2025, 5, 20, 6), datetime(2025, 5, 27, 14))
    assert repo.setup_episode_count(machine("M1"), window) == 2
    query, params = repo._q.call_args.args
    sql = query.as_string(None)
    assert "sum(commondttime) AS downtimetime" in sql
    assert "WHERE status='12' AND commondowntime='2'" in sql
    assert "row_number() over(partition by status,commondowntime order by starttime)" in sql
    assert params[-3:] == ["M1", window.start, window.end]


def test_alarm_history_type_two_query_matches_source_gap_island_contract():
    import pytest
    pytest.importorskip("psycopg2.sql")
    from unittest.mock import Mock
    from factory_data.postgres_repository import PostgresRepository

    repo = PostgresRepository.__new__(PostgresRepository)
    repo._q = Mock(side_effect=[[(4,)], [("101", T, T, 1)]])
    repo.alarm_episodes(machine("M1", history_type=2), W)
    query, params = repo._q.call_args.args
    assert "row_number() OVER (PARTITION BY alarmcode ORDER BY timestamp1)" in query
    assert "row_number() OVER (ORDER BY timestamp1)" in query
    assert "status='13'" in query and "alarmcode NOT IN ('B', '-1')" in query
    assert "orgstatus" not in query and params == ("M1", W.start, W.end)


def test_alarm_history_type_one_query_counts_filtered_daily_view_rows():
    import pytest
    pytest.importorskip("psycopg2.sql")
    from unittest.mock import Mock
    from psycopg2 import sql as psql
    from factory_data.postgres_repository import PostgresRepository

    repo = PostgresRepository.__new__(PostgresRepository)
    repo._q = Mock(side_effect=[[(10,)], [("101", T, T, 1)]])
    repo._union_days = Mock(return_value=(psql.SQL("SELECT starttime, alarmcode FROM verified_daily_view "), []))
    repo.alarm_episodes(machine("M1", history_type=1), W)
    query, params = repo._q.call_args.args
    assert query.as_string(None) == (
        "SELECT alarmcode, starttime, starttime, 1 FROM "
        "(SELECT starttime, alarmcode FROM verified_daily_view ) alarm_rows ORDER BY starttime"
    )
    assert params == []


# ---- rejections -----------------------------------------------------------------
def rej(q, reason="Burr", desc="Burr on edge"):
    return {"timestamp": T, "rejected_count": q, "reason": reason, "description": desc, "user_id": "u", "shift_id": 1, "program": "P"}


def test_rejection_totals_and_reason_aggregation():
    r = FakeRepo(); r.rej_rows = [rej(3), rej(2), rej(4, "Crack", "Crack")]; r.rej_total = 9
    d = rejections.get_rejections(r, "M1", W)
    assert d.data["total_rejected"] == 9 and d.data["unmatched_reason_quantity"] == 0
    assert [(x["reason"], x["quantity"], x["entries"]) for x in d.data["by_reason"]] == [("Burr", 5, 2), ("Crack", 4, 1)]


def test_entries_without_reason_definition_are_in_total_but_flagged():
    r = FakeRepo(); r.rej_rows = [rej(3)]; r.rej_total = 10
    d = rejections.get_rejections(r, "M1", W)
    assert d.data["total_rejected"] == 10 and d.data["unmatched_reason_quantity"] == 7
    assert any("not defined in the rejection table" in w for w in d.warnings)


def test_no_rejection_entries_is_no_data_but_explicit_zero_entry_is_a_valid_zero():
    r = FakeRepo(); r.rej_rows = []; r.rej_total = None
    assert rejections.get_rejections(r, "M1", W).status == Status.NO_DATA
    r.rej_rows = [rej(0)]; r.rej_total = 0
    d = rejections.get_rejections(r, "M1", W)
    assert d.status == Status.SUCCESS and d.data["total_rejected"] == 0


def test_zero_total_from_matching_base_records_is_not_misreported_as_no_data():
    r = FakeRepo(); r.rej_rows = []; r.rej_total = 0
    d = rejections.get_rejections(r, "M1", W)
    assert d.status == Status.SUCCESS and d.data["total_rejected"] == 0
    assert d.data["entries"] == 0


def test_negative_quantity_entries_are_excluded_and_reported():
    r = FakeRepo(); r.rej_rows = [rej(3), rej(-2)]; r.rej_total = 1
    d = rejections.get_rejections(r, "M1", W)
    assert any("missing or negative" in w for w in d.warnings) and d.data["by_reason"][0]["quantity"] == 3


def test_shift_filter_total_comes_from_rows_and_erp_rejections_are_not_added():
    r = FakeRepo(); r.rej_rows = [rej(3)]; r.rej_total = 99
    d = rejections.get_rejections(r, "M1", W, shift_id=1)
    assert d.data["total_rejected"] == 3 and "never added" in d.data["source_note"]


# ---- orders ---------------------------------------------------------------------
def task(**kw):
    base = {"picode": 1, "pocode": 1, "sapproductionorder": "100123", "sapproductionorderquatity": "200",
            "sctstatus": 1, "sctstartexecution": T, "sctfinishexecution": None,
            "sctpartoutputproductionqty": 50, "sctrejectionqty": 2, "machine_id": "M1", "assigned": True, "closed": False}
    base.update(kw); return base


def test_progress_maps_status_and_computes_ratio():
    r = FakeRepo(); r.order_data = [task()]
    d = orders.get_order_progress(r, order="100123").data["tasks"][0]
    assert d["status"] == "In Progress" and d["completion_ratio"] == 0.25 and d["issues"] == []
    assert d["task_rejected_quantity"] == 2


def test_actual_misspelled_schema_column_is_mapped_and_zero_is_not_missing():
    r = FakeRepo()
    r.order_data = [task(sapproductionorderquatity="1,200", sapfinishmaterialcode="MAT-77",
                         sctpartoutputproductionqty=0, sctrejectionqty=0)]
    item = orders.get_order_progress(r, order="100123").data["tasks"][0]
    assert item["planned_quantity"] == 1200
    assert item["material_code"] == "MAT-77"
    assert item["produced_quantity"] == 0 and item["task_rejected_quantity"] == 0
    r.order_data = [task(sapproductionorderquatity=None, sctpartoutputproductionqty=None)]
    item = orders.get_order_progress(r).data["tasks"][0]
    assert item["planned_quantity"] is None and item["produced_quantity"] is None


def test_repeated_order_operations_keep_row_quantities_without_inventing_order_total():
    r = FakeRepo()
    r.order_data = [task(picode=9, sapproductionorderquatity="1", sctpartoutputproductionqty=3),
                    task(picode=17, sapproductionorderquatity="1", sctpartoutputproductionqty=2)]
    result = orders.get_order_progress(r, order="100123")
    assert [row["planned_quantity"] for row in result.data["tasks"]] == [1, 1]
    assert [row["produced_quantity"] for row in result.data["tasks"]] == [3, 2]
    assert any("not summed or deduplicated" in warning for warning in result.warnings)
    assert "no order-level sum/max rule is established" in result.data["aggregation_note"]


def test_imported_csv_header_row_is_excluded_and_source_is_not_mutated():
    r = FakeRepo()
    r.order_data = [
        task(picode=2, sapproductionorder="Production Order",
             sapproductionorderquatity="Production Order Quatity"),
        task(picode=3, sapproductionorder="100123", sapproductionorderquatity="5"),
    ]
    result = orders.get_order_progress(r, limit=10)
    assert [row["order"] for row in result.data["tasks"]] == ["100123"]
    assert result.data["imported_header_rows_excluded"] == 1
    assert any("source records were not changed" in warning for warning in result.warnings)
    assert r.order_data[0]["sapproductionorder"] == "Production Order"


def test_order_result_limit_uses_lookahead_and_keeps_total_scope_explicit():
    r = FakeRepo()
    r.order_data = [task(pocode=1), task(picode=2, pocode=2)]
    result = orders.get_order_progress(r, limit=1)
    assert result.data["task_count"] == 1
    assert result.data["truncated"] is True
    assert result.data["total_matching_lower_bound"] == 2


def test_order_response_is_factual_and_does_not_call_llm_for_causal_interpretation():
    from llm.assistant import generate_response

    response, recommendations = generate_response(
        "get_production_order_progress", {},
        {"data": {"tasks": [{"order": "31118195", "machine_id": "M1",
                              "status": "Completed", "planned_quantity": 3,
                              "produced_quantity": 0, "task_rejected_quantity": 0}],
                  "task_count": 1}},
    )
    assert "produced quantity of 0" in response
    assert "do not establish stoppage, setup, idle, or equipment-failure causes" in response
    assert "stoppage or setup issue" not in response
    assert recommendations == []


def test_task_mapping_preserves_operation_identifiers_and_null_quantity():
    item = orders._task(task(pocode=47, picode=9, sapfinishmaterialdescription="Valve",
                             sapoperationsequenceno="0010", sapoperataiontext="Turn",
                             sapproductionorderquatity=None, sctpartoutputproductionqty=0))
    assert item["task_id"] == 47 and item["input_row_id"] == 9
    assert item["material_description"] == "Valve"
    assert item["operation_sequence"] == "0010" and item["operation_text"] == "Turn"
    assert item["planned_quantity"] is None and item["produced_quantity"] == 0


def test_order_task_detail_table_preserves_operation_and_source_ids():
    from dashboard.charts import build_detail_table

    frame = build_detail_table("get_production_order_progress", {"data": {"tasks": [{
        "task_id": 47, "input_row_id": 9, "order": "610082925", "material_code": "MAT-1",
        "material_description": "Valve", "operation_sequence": "0010", "operation_text": "Turn",
        "planned_quantity": 1, "produced_quantity": 2, "task_rejected_quantity": 1,
    }]}})
    assert frame.loc[0, "Task ID"] == 47
    assert frame.loc[0, "ERP Input Row"] == 9
    assert frame.loc[0, "Operation Sequence"] == "0010"
    assert frame.loc[0, "Recorded Produced Quantity"] == 2


def test_alarm_history_detail_table_exposes_returned_episodes():
    from dashboard.charts import build_detail_table

    frame = build_detail_table("get_machine_alarm_history", {"data": {"events": [{
        "alarm_code": "A7", "description": "Door", "start": "2025-05-20T08:00:00",
        "end": "2025-05-20T08:00:05", "samples": 1, "duration_seconds": 5,
    }]}})
    assert frame.loc[0, "Alarm Code"] == "A7"
    assert frame.loc[0, "Duration (seconds)"] == 5


def test_erp_prompt_projection_keeps_quantities_in_task_rows():
    from llm.assistant import _trim_for_llm_context

    data = {"tasks": [{"order": "610082925", "material_code": "MAT-77", "planned_quantity": 1,
                       "produced_quantity": 5, "task_rejected_quantity": 1}], "task_count": 1}
    trimmed = _trim_for_llm_context(data, "get_production_order_progress")
    assert trimmed["tasks"] == data["tasks"]
    assert trimmed["tasks"][0]["planned_quantity"] == 1
    large = {"tasks": [{"order": str(i), "planned_quantity": i} for i in range(8)], "task_count": 8}
    context = _trim_for_llm_context(large, "get_production_order_progress")
    assert len(context["tasks"]) == 5 and context["task_context_count"] == 5
    assert context["task_total_count"] == 8 and context["task_context_truncated"] is True


def test_task_only_listing_keeps_execution_state_and_warns_when_erp_order_source_is_missing():
    r = FakeRepo()
    r.order_data = [task(picode=None, sapproductionorder=None, sapproductionorderquatity=None,
                         sctworkcentercode="WC-1",
                         workcentre_name="TC-8",
                         pocode=42, sctstatus=1)]
    r.missing_cols = ["productioninfile (table missing)"]
    r.order_missing_columns = lambda: r.missing_cols
    result = orders.get_order_progress(r, machine_ids=["M1"], tasks_only=True)

    assert result.status == Status.SUCCESS
    assert result.data["tasks"][0]["task_id"] == 42
    assert result.data["tasks"][0]["status"] == "In Progress"
    assert result.data["tasks"][0]["work_centre"] == "WC-1"
    assert result.data["tasks"][0]["work_centre_name"] == "TC-8"
    assert result.data["tasks"][0]["order"] is None
    assert any("order names and planned quantities are unavailable" in warning
               for warning in result.warnings)


def test_task_only_does_not_claim_it_can_filter_by_missing_erp_order_identifier():
    result = orders.get_order_progress(FakeRepo(), machine_ids=["M1"], order="100123", tasks_only=True)
    assert result.status == Status.INVALID_INPUT
    assert result.reason_code == "ERP_ORDER_SOURCE_UNAVAILABLE"


def test_order_progress_forwards_machine_scope_to_repository():
    class ScopedRepo(FakeRepo):
        def order_rows(self, filters):
            self.last_order_filters = filters
            return []

    r = ScopedRepo()
    r.machines["M2"] = machine("M2")
    orders.get_order_progress(r, machine_ids=["M1", "M2"], limit=12)
    assert r.last_order_filters["machine_ids"] == ["M1", "M2"]
    assert r.last_order_filters["limit"] == 13


def test_scoped_order_query_never_falls_back_to_unassigned_input_only_orders():
    class ScopedRepo(FakeRepo):
        def __init__(self):
            super().__init__()
            self.order_queries = []

        def order_rows(self, filters):
            self.order_queries.append(filters)
            return self.input_only_data if filters.get("input_only") else []

    r = ScopedRepo()
    r.input_only_data = [{"picode": 7, "sapproductionorder": "100123"}]
    result = orders.get_order_progress(r, order="100123", machine_ids=["M1"])
    assert result.status == Status.NO_DATA
    assert len(r.order_queries) == 1
    assert r.order_queries[0]["machine_ids"] == ["M1"]


def test_all_five_statuses_have_labels():
    assert orders.STATUS_LABELS == {0: "Not Started", 1: "In Progress", 2: "Completed", 3: "Aborted", 4: "Hold"}


def test_inconsistent_source_rows_are_flagged_not_hidden():
    r = FakeRepo()
    r.order_data = [task(sctstatus=2, sctfinishexecution=None, sctpartoutputproductionqty=None),
                    task(picode=2, sctstatus=9),
                    task(picode=3, sctstatus=2, sctfinishexecution=T - timedelta(hours=1), sctpartoutputproductionqty=10, sctrejectionqty=20),
                    task(picode=4, machine_id=None, sapproductionorderquatity="abc", closed=True)]
    res = orders.get_order_progress(r)
    issues = [set(t["issues"]) for t in res.data["tasks"]]
    assert {"COMPLETED_WITHOUT_FINISH_TIME", "COMPLETED_WITHOUT_PRODUCED_QUANTITY"} <= issues[0]
    assert "UNKNOWN_STATUS" in issues[1]
    assert {"FINISH_BEFORE_START", "REJECTED_EXCEEDS_PRODUCED"} <= issues[2]
    assert {"WORK_CENTRE_NOT_MAPPED_TO_MACHINE", "PLANNED_QUANTITY_NOT_NUMERIC", "CLOSED_ORDER_STILL_ACTIVE"} <= issues[3]
    assert any("inconsistent" in w for w in res.warnings)


def test_order_without_execution_is_reported_distinct_from_unknown_order():
    r = FakeRepo(); r.order_data = []; r.input_only_data = [{"sapproductionorder": "100123", "sapproductionorderquatity": "200"}]
    d = orders.get_order_progress(r, order="100123")
    assert d.status == Status.SUCCESS and d.data["execution"] == "no execution records" and d.data["planned_quantity"] == 200
    r.input_only_data = []
    assert orders.get_order_progress(r, order="NOPE").status == Status.NO_DATA


def test_order_filter_validation_and_missing_columns_warning():
    r = FakeRepo(); r.order_data = [task()]; r.missing_cols = ["productionoutfile.sctsetuptime"]
    assert orders.get_order_progress(r, status=7).reason_code == "INVALID_ORDER_STATUS"
    assert orders.get_order_progress(r, machine_id="ZZ").reason_code == "UNKNOWN_MACHINE"
    assert any("sctsetuptime" in w for w in orders.get_order_progress(r).warnings)


def test_erp_planned_values_execution_status_and_erp_status_stay_separate_and_unconverted():
    r = FakeRepo()
    r.order_data = [task(sapsetuptime="45", sctsetuptime="50", saporderstatus="REL", sapcycletime="2.5", sctstatus=1)]
    t = orders.get_order_progress(r, order="100123").data["tasks"][0]
    assert t["status"] == "In Progress" and t["erp_order_status_raw"] == "REL"            # different concepts, different keys
    assert t["planned_setup_raw"] == "45" and t["execution_setup_raw"] == "50" and t["erp_planned_cycle_time_raw"] == "2.5"
    assert not any("variance" in k or "delta" in k for k in t)                              # no setup-time variance (unit unverified)
    assert "machine_state" not in t and "running" not in str(t).lower().replace("in progress", "")   # an active order != machine running


def test_factory_data_min_value_execution_times_mean_not_recorded():
    """Real FactoryDB rows: 18 not-started tasks carry 0001-01-01 start/finish, 13 in-progress tasks a 0001-01-01
    finish (ProductionFileController inserts DateTime.MinValue). They are empty, not data-quality issues."""
    from datetime import datetime
    from factory_data.orders import _task
    placeholder = datetime(1, 1, 1)
    not_started = _task({"sctstatus": 0, "sctstartexecution": placeholder, "sctfinishexecution": placeholder,
                         "sapproductionorderquatity": "10", "sctpartoutputproductionqty": 0, "machine_id": "M1"})
    assert not_started["start"] is None and not_started["finish"] is None
    assert not_started["issues"] == []
    running = _task({"sctstatus": 1, "sctstartexecution": datetime(2026, 5, 14, 8), "sctfinishexecution": placeholder,
                     "sapproductionorderquatity": "10", "sctpartoutputproductionqty": 4, "machine_id": "M1"})
    assert running["finish"] is None and running["start"] == "2026-05-14T08:00:00"
    assert "IN_PROGRESS_WITH_FINISH_TIME" not in running["issues"] and "FINISH_BEFORE_START" not in running["issues"]
    real = _task({"sctstatus": 0, "sctstartexecution": datetime(2026, 5, 14, 8), "sctfinishexecution": placeholder,
                  "machine_id": "M1"})
    assert "NOT_STARTED_WITH_START_TIME" in real["issues"]          # a genuine inconsistency is still flagged
