"""PostgreSQL-only persistence architecture checks."""
import os
import re
from pathlib import Path

import pytest


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MANUFACTURING_PATHS = ["analytics", "factory_data", os.path.join("backend", "manufacturing_source.py"),
                       os.path.join("backend", "machine_status.py"), os.path.join("backend", "validators.py"),
                       os.path.join("backend", "function_registry.py"), "llm"]


def _py_files(rel):
    path = os.path.join(ROOT, rel)
    if os.path.isfile(path):
        yield path
        return
    for d, _, files in os.walk(path):
        if "__pycache__" in d:
            continue
        for f in files:
            if f.endswith(".py"):
                yield os.path.join(d, f)


def _code(path):
    text = open(path, encoding="utf-8").read()
    text = re.sub(r'""".*?"""', "", text, flags=re.S)
    return re.sub(r"#.*", "", text)


def test_no_prohibited_embedded_database_references_or_artifacts():
    forbidden = "sql" + "ite"
    forbidden_module = forbidden + "3"
    extensions = (".d" + "b", "." + forbidden, "." + forbidden + "3")
    offenders = []
    for path in Path(ROOT).rglob("*"):
        if not path.is_file() or any(part in {"__pycache__", ".pytest_cache", ".git", "venv"} for part in path.parts):
            continue
        if path.suffix.lower() in extensions or path.name.lower().endswith(".db-wal") or path.name.lower().endswith(".db-shm"):
            offenders.append(str(path.relative_to(ROOT)))
            continue
        # Documentation may record the legacy dependency as part of the
        # migration audit. The prohibition is for code/configuration and
        # committed database artifacts, not historical explanatory text.
        if "docs" in path.relative_to(ROOT).parts:
            continue
        try:
            text = path.read_text(encoding="utf-8").casefold()
        except (UnicodeDecodeError, OSError):
            continue
        if forbidden in text or forbidden_module in text or "jdbc:" + forbidden in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_manufacturing_modules_never_import_the_application_store():
    bad = []
    for rel in MANUFACTURING_PATHS:
        for p in _py_files(rel):
            if re.search(r"(from backend\.database import|import backend\.database|from backend import database)", _code(p)):
                bad.append(os.path.relpath(p, ROOT))
    assert bad == []


def test_no_code_refers_to_the_sample_manufacturing_database():
    bad = []
    for d, _, files in os.walk(ROOT):
        if any(x in d for x in ("__pycache__", os.sep + "legacy", os.sep + "tests", ".git", "venv", os.sep + "docs")):
            continue
        for f in files:
            if f.endswith(".py"):
                p = os.path.join(d, f)
                code = _code(p)
                if re.search(r"manufacturing\.db|manufacturing_sample|(?<![A-Za-z_])DB_PATH\b", code) and \
                        os.path.relpath(p, ROOT) != os.path.join("scripts", "migrate_legacy_app_state.py"):
                    bad.append(os.path.relpath(p, ROOT))
    assert bad == []


def test_config_has_no_separate_application_database_requirement():
    import config
    assert not hasattr(config, "DB_PATH")
    assert not hasattr(config, "APP_DB_PATH")
    assert not hasattr(config, "APP_DB_DSN")
    database = open(os.path.join(ROOT, "backend", "database.py"), encoding="utf-8").read()
    assert 'os.environ.get("MFGAI_FACTORY_DSN"' in database
    assert "MFGAI_APP_DSN" not in database


def test_optional_application_schema_contains_only_necessary_service_credentials():
    schema_path = os.path.join(ROOT, "database", "postgres_app_schema.sql")
    ddl = open(schema_path, encoding="utf-8").read().lower()
    assert "create schema" in ddl
    assert "create table" in ddl
    assert "mfgai_app.service_accounts" in ddl
    assert "mfgai_app.users" not in ddl
    assert "user_machine_assignments" not in ddl
    assert all(name not in ddl for name in ("password_reset_tokens", "security_audit_log", "conversation_messages"))


# ---- no silent fallback ---------------------------------------------------------------------------------
@pytest.mark.real_source
def test_without_configuration_every_analytics_call_is_a_controlled_error():
    from analytics import analytics_engine as ae
    from backend.manufacturing_source import ManufacturingSourceUnavailable
    from tests.support.test_identities import TEST_MACHINE_CATALOG, make_user
    for fn, args in ((ae.calculate_oee, ("_FACTORY00001D01M13", "2026-04-01", "2026-04-02")),
                     (ae.get_production_summary, ("2026-04-01", "2026-04-02")),
                     (ae.get_oee_analytics, ("2026-04-01", "2026-04-02")),
                     (ae.get_machine_downtime, ("_FACTORY00001D01M13", "2026-04-01", "2026-04-02")),
                     (ae.get_machine_rejection, ("_FACTORY00001D01M13", "2026-04-01", "2026-04-02")),
                     (ae.rank_machines_by_metric, ("oee", "desc", "2026-04-01", "2026-04-02"))):
        # Ranking requires an authenticated user before anything else (U-12, security first); with one, the
        # missing source must still surface as UNAVAILABLE, never as an empty or zero ranking.
        kwargs = ({"user_id": make_user("admin", sorted(TEST_MACHINE_CATALOG))["user_id"]}
                  if fn is ae.rank_machines_by_metric else {})
        r = fn(*args, **kwargs)
        assert r["status"] == "error" and r["state"] == "UNAVAILABLE" and r["reason_code"] == "SOURCE_NOT_CONFIGURED"
        assert "data" not in r or r["data"] is None
    with pytest.raises(ManufacturingSourceUnavailable) as e:
        ae.get_all_machines()
    assert e.value.category == "SOURCE_NOT_CONFIGURED"
    with pytest.raises(ManufacturingSourceUnavailable):
        ae.get_db_date_range()


@pytest.mark.real_source
def test_unrelated_application_db_path_cannot_be_a_manufacturing_fallback(monkeypatch):
    monkeypatch.setenv("MFGAI_APP_" + "DB_PATH", "unused-test-path")
    monkeypatch.setenv("MFGAI_FACTORY_DSN", "")
    from analytics import analytics_engine as ae
    assert ae.calculate_oee("_FACTORY00001D01M13", "2026-04-01", "2026-04-02")["state"] == "UNAVAILABLE"


@pytest.mark.real_source
def test_rest_api_returns_a_controlled_503_when_the_database_is_unavailable():
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    TestClient = fastapi_testclient.TestClient
    from tests.support.rest_helpers import make_user, user_headers
    import main
    c = TestClient(main.app)
    h = user_headers(make_user("admin"))
    r = c.get("/production-summary", params={"start_date": "2026-04-01", "end_date": "2026-04-02"}, headers=h)
    assert r.status_code == 503
    assert "FactoryDB" in r.text and "password" not in r.text.lower().replace("password=<", "")
    r = c.get("/downtime/machine", params={"machine_id": "_FACTORY00001D01M13", "start_date": "2026-04-01", "end_date": "2026-04-02"},
              headers=h)
    assert r.status_code == 503


def test_rest_api_works_through_the_factory_data_service():
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    TestClient = fastapi_testclient.TestClient
    from tests.support.rest_helpers import make_user, user_headers
    import main
    c = TestClient(main.app)
    h = user_headers(make_user("admin"))
    r = c.get("/oee", params={"machine_id": "_factory00001d01m13", "start_date": "2026-04-01", "end_date": "2026-04-02"}, headers=h)
    assert r.status_code == 200, r.text
    assert c.get("/oee", params={"machine_id": "NOPE", "start_date": "2026-04-01", "end_date": "2026-04-02"},
                 headers=h).status_code == 404


# ---- adapter semantics ----------------------------------------------------------------------------------
def test_period_is_a_production_day_starting_at_the_first_shift():
    from analytics import analytics_engine as ae
    from backend.manufacturing_source import get_service
    days = ae._day_windows(get_service(), "2026-04-01", "2026-04-02")
    assert [(w.start.hour, (w.end - w.start).days) for _, w in days] == [(6, 1), (6, 1)]


def test_no_shift_configuration_blocks_date_queries_explicitly():
    from analytics import analytics_engine as ae
    from backend.manufacturing_source import get_service
    get_service().repo.shift_rows_data = []
    r = ae.get_production_summary("2026-04-01", "2026-04-02", calculation_method="reporting")
    assert r["status"] == "error" and r["reason_code"] == "NO_SHIFT_CONFIGURATION"


def test_unknown_machine_is_explicit_for_oee():
    from analytics import analytics_engine as ae
    assert ae.calculate_oee("NOPE", "2026-04-01", "2026-04-02")["reason_code"] == "UNKNOWN_MACHINE"


def test_only_a_complete_success_is_reported_as_success_and_partial_data_is_kept():
    from analytics import analytics_engine as ae
    from backend.manufacturing_source import get_service
    repo = get_service().repo
    orig = repo.time_and_part_count
    repo.time_and_part_count = lambda m, w: None if m.machine_id == "_FACTORY00001D01M18" else orig(m, w)
    r = ae.get_production_summary("2026-04-01", "2026-04-02", calculation_method="reporting")
    assert r["state"] == "PARTIAL" and r["status"] == "error"
    assert any(m["machine_id"] == "_FACTORY00001D01M18" and m["production"] is None for m in r["data"]["machines"])


def test_ranking_scope_never_includes_machines_outside_the_given_subset():
    from analytics import analytics_engine as ae
    from tests.support.test_identities import TEST_MACHINE_CATALOG, make_user
    admin = make_user("admin", sorted(TEST_MACHINE_CATALOG))["user_id"]   # backend fails closed without a user
    r = ae.rank_machines_by_metric("production", "desc", "2026-04-01", "2026-04-02", machine_ids=["_FACTORY00001D01M16", "_FACTORY00001D01M21"],
                                   user_id=admin)
    assert {x["machine_id"] for x in r["data"]["ranking"]} == {"_FACTORY00001D01M16", "_FACTORY00001D01M21"}
    assert ae.rank_machines_by_metric("production", "desc", "2026-04-01", "2026-04-02", machine_ids=[], user_id=admin)["status"] == "error"
    full = ae.rank_machines_by_metric("production", "desc", "2026-04-01", "2026-04-02", user_id=admin)
    assert [x["machine_id"] for x in full["data"]["ranking"]][:2] == ["_FACTORY00001D01M41", "_FACTORY00001D01M27"]       # sorted in the backend (synthetic: higher index = more parts)
