"""Documentation / configuration / dependency consistency checks."""
import os
import re

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _read(*parts):
    return open(os.path.join(ROOT, *parts), encoding="utf-8").read()


def _code_files():
    for base in ("analytics", "backend", "factory", "llm", "dashboard", "scripts", "main.py", "config.py"):
        path = os.path.join(ROOT, base)
        if os.path.isfile(path):
            yield path
            continue
        for d, _, files in os.walk(path):
            if "__pycache__" in d:
                continue
            for f in files:
                if f.endswith(".py"):
                    yield os.path.join(d, f)


def test_every_mfgai_environment_variable_read_by_the_code_is_documented():
    names = set()
    for p in _code_files():
        names |= set(re.findall(r"""["'](MFGAI_[A-Z0-9_]+)["']""", open(p, encoding="utf-8").read()))
    docs = _read(".env.example") + _read("readme.md")
    undocumented = sorted(n for n in names if n not in docs)
    assert undocumented == [], undocumented


def test_env_example_contains_placeholders_not_secrets():
    text = _read(".env.example")
    assert "<POSTGRES_SERVER>" in text and "<PASSWORD>" in text and "<FACTORY_RUNTIME_ROLE>" in text
    assert not re.search(r"(password|secret|key)=\S{12,}", text.replace("<PASSWORD>", ""), re.I)
    assert "MFGAI_LIVE_STATUS=database" in text


def test_requirements_cover_the_runtime_and_test_imports():
    req = _read("requirements.txt").lower()
    pinned = dict(re.findall(r"^([a-z0-9-]+)==(\d+(?:\.\d+)*)", req, re.M))
    for pkg in ("psycopg2-binary", "cryptography", "tzdata", "httpx", "streamlit", "fastapi", "pydantic"):
        assert pkg in pinned, pkg
    version = {pkg: tuple(int(n) for n in v.split(".")) for pkg, v in pinned.items()}
    assert version["cryptography"] >= (42,) and version["streamlit"] >= (1, 52)


def test_documentation_does_not_describe_removed_components_as_present():
    readme = _read("readme.md")
    assert "manufacturing.db" not in readme and "create_db.py" not in readme
    assert "API_KEY=your-test-key" not in readme


def test_documented_scripts_and_modules_exist():
    for rel in ("scripts/manage_service_accounts.py", "scripts/parity/db_probe.py",
                "scripts/parity/parity_runner.py", "scripts/parity/parity_compare.py", "factory_data/diagnose.py"):
        assert os.path.exists(os.path.join(ROOT, rel)), rel


def test_external_legacy_migration_utility_exists_when_its_workspace_is_present():
    # The legacy utility is intentionally maintained OUTSIDE the runtime project (work/outputs/ in the
    # original workspace). A plain checkout does not contain that workspace, so only check it there,
    # or at an explicitly configured path.
    import pytest
    configured = os.environ.get("MFGAI_EXTERNAL_MIGRATION_UTILITY", "").strip()
    external_migration = configured or os.path.abspath(os.path.join(
        ROOT, "..", "..", "..", "outputs", "legacy_app_state_migration_external.py"))
    if not configured and not os.path.isdir(os.path.dirname(external_migration)):
        pytest.skip("external work/outputs workspace is not part of this checkout")
    assert os.path.exists(external_migration), external_migration
