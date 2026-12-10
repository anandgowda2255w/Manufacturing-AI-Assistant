"""FactoryDB Dashboard API row contract.

The contract is verified from DashboardController.cs (SQL column list) and the FactoryDB UI sample row; fields whose JSON
type is unverified are asserted only as present. Rows here come from a TEST-ONLY synthetic source (tests/support).
These tests do NOT prove API compatibility with a captured response.
"""
import json
import os
import re

import pytest

from factory_data import dashboard_source
from factory_data.dashboard_contract import (DASHBOARD_COLUMNS, DURATION_COLUMNS, IN_UI_SAMPLE, SQL_ONLY,
                                        duration_to_seconds, format_duration, validate_row)
from factory_data.dashboard_source import PostgresDashboardSource
from tests.support.synthetic_dashboard_source import (VALID_STATUS_CODES, SyntheticDashboardSource,
                                                      SyntheticMachine)

IDS = ["_FACTORY00002D01M01", "_FACTORY00002D01M02", "_FACTORY00001D01M13", "ZZ-9", "plain"]
CATALOG = lambda: [SyntheticMachine(i, f"Name {i}") for i in IDS]


def src():
    return SyntheticDashboardSource(catalog=CATALOG, scenario={"as_of": "2026-10-16T09:00:00"})


def test_contract_has_the_26_dashboard_columns_in_query_order():
    assert len(DASHBOARD_COLUMNS) == 26
    assert DASHBOARD_COLUMNS[:5] == ("groupname", "categoryname", "inchargename", "machineid", "machinename")
    assert DASHBOARD_COLUMNS[-1] == "commondowntimename" and DASHBOARD_COLUMNS[9] == "status"
    assert SQL_ONLY == {"categoryname", "inchargename", "machinetype", "spinldethreshold", "feedthreshold"}
    assert len(IN_UI_SAMPLE) == 21


def test_the_contract_is_a_row_list_not_a_status_data_message_envelope():
    rows = src().fetch().rows
    assert isinstance(rows, list) and isinstance(rows[0], dict)
    assert not ({"status", "data", "message"} <= set(rows[0]) and "data" in rows[0])      # 'status' is a machine status code
    assert json.loads(json.dumps(rows)) == rows                                           # plain JSON values only


@pytest.mark.parametrize("mid", IDS)
def test_every_contract_row_conforms_exactly(mid):
    row = src().fetch(mid).rows[0]
    assert list(row) == list(DASHBOARD_COLUMNS)
    assert validate_row(row) == []
    assert row["status"] in VALID_STATUS_CODES and row["machineid"] == mid
    for c in DURATION_COLUMNS:
        assert duration_to_seconds(row[c]) is not None


def test_postgres_source_passes_the_repository_rows_through_unchanged():
    row = src().fetch("_FACTORY00001D01M13").rows[0]

    class Repo:
        def dashboard_rows(self, machine_id=None):
            self.asked = machine_id
            return [row]
    repo = Repo()
    fetched = PostgresDashboardSource(repo).fetch("_FACTORY00001D01M13")
    assert fetched.rows == [row] and repo.asked == "_FACTORY00001D01M13" and fetched.source.startswith("factory:")


def test_mfgai_has_no_simulated_status_source():
    names = {n.lower() for n in dir(dashboard_source)}
    assert not any("sim" in n for n in names), sorted(n for n in names if "sim" in n)


def test_validate_row_detects_contract_violations():
    row = dict(src().fetch("_FACTORY00001D01M13").rows[0])
    bad = {**row, "currentpartcount": 5, "statusduration": "5 minutes"}
    del bad["feedoverride"]
    problems = " | ".join(validate_row(bad))
    assert "missing columns" in problems and "currentpartcount should be a string" in problems and "not H+:MM:SS" in problems


def test_durations_round_trip_including_over_24_hours():
    assert duration_to_seconds("771:57:44") == 771 * 3600 + 57 * 60 + 44
    assert format_duration(duration_to_seconds("771:57:44")) == "771:57:44"
    assert duration_to_seconds("1.03:00:00") is None and duration_to_seconds(None) is None


def test_no_mqtt_or_prohibited_embedded_database_engine_in_the_factory_data_package():
    root = os.path.join(os.path.dirname(__file__), "..", "factory_data")
    for name in os.listdir(root):
        if name.endswith(".py"):
            text = open(os.path.join(root, name), encoding="utf-8").read()
            code = re.sub(r'""".*?"""', "", text, flags=re.S)                       # ignore docstrings
            assert not re.search(r"^\s*(import|from)\s+(paho|asyncio_mqtt|gmqtt|aiomqtt|MQTTnet)", code, re.M), name
            assert ("sql" + "ite" + "3") not in code, name
