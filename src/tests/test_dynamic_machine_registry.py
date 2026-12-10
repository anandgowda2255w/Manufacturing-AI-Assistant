from llm import function_selector, machine_resolver


def _registry(count=40):
    return [
        {"machine_id": f"_PLANT_LINE{index:02d}_M{index:03d}",
         "machine_name": f"Configured Cell-{index:02d}"}
        for index in range(1, count + 1)
    ]


def setup_function():
    machine_resolver._resolver = None


def test_machine_catalogue_resolves_arbitrary_configured_ids_names_and_format_variants(monkeypatch):
    rows = _registry()
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: rows)
    resolver = machine_resolver.MachineResolver(refresh_seconds=0)

    assert len(resolver.all_machines()) == 40
    assert resolver.resolve("configured cell-37") == rows[36]["machine_id"]
    assert resolver.resolve("Configured Cell 37") == rows[36]["machine_id"]
    assert resolver.resolve(rows[36]["machine_id"].lower()) == rows[36]["machine_id"]
    assert resolver.resolve("a made-up cell") is None


def test_duplicate_machine_names_are_ambiguous_instead_of_selecting_one(monkeypatch):
    rows = [
        {"machine_id": "_PLANT_A_M01", "machine_name": "DCMC-1"},
        {"machine_id": "_PLANT_B_M01", "machine_name": "DCMC-1"},
    ]
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: rows)
    resolver = machine_resolver.MachineResolver(refresh_seconds=0)

    assert resolver.resolve("DCMC-1") is None
    assert {row["machine_id"] for row in resolver.get_ambiguous_matches("DCMC-1")} == {
        "_PLANT_A_M01", "_PLANT_B_M01"
    }


def test_registry_refresh_discovers_newly_configured_machines(monkeypatch):
    rows = _registry(2)
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: list(rows))
    now = [0.0]
    resolver = machine_resolver.MachineResolver(refresh_seconds=10, clock=lambda: now[0])
    assert resolver.resolve("Configured Cell-02") == rows[1]["machine_id"]

    rows.append(_registry(3)[2])
    now[0] = 11.0
    assert resolver.resolve("Configured Cell-03") == rows[2]["machine_id"]


def test_extractor_does_not_truncate_multiple_configured_machines(monkeypatch):
    rows = _registry(25)
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: rows)
    machine_resolver._resolver = machine_resolver.MachineResolver(refresh_seconds=0)
    query = "Compare " + " and ".join(row["machine_name"] for row in rows)

    found = function_selector.extract_machine_mentions(query, allow_fallback_span=False)
    assert found == [row["machine_id"] for row in rows]

    selected = function_selector.select_function(
        "Compare production for " + " and ".join(row["machine_name"] for row in rows)
    )
    assert selected["function"] == "get_production_summary"
    assert selected["arguments"]["machine_ids"] == [row["machine_id"] for row in rows]


def test_legacy_machine_alias_is_not_resolved_without_a_registry_record(monkeypatch):
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: [])
    resolver = machine_resolver.MachineResolver(refresh_seconds=0)

    assert resolver.resolve("hydraulic press") is None


def test_ambiguity_detector_recognizes_dynamic_configured_machine_names(monkeypatch):
    from llm import ambiguity

    rows = [{"machine_id": "_DG_PLANT_LINE_Q9", "machine_name": "Q-Line Finisher"}]
    monkeypatch.setattr(machine_resolver, "get_all_machines", lambda: rows)
    machine_resolver._resolver = machine_resolver.MachineResolver(refresh_seconds=0)

    assert ambiguity._detect_ambiguous_type("Show production for Q-Line Finisher") is None


def test_ambiguous_machine_choices_are_limited_to_the_users_authorized_registry(monkeypatch):
    from llm import assistant

    candidates = [
        {"machine_id": "_PLANT_A_M01", "machine_name": "DCMC-1"},
        {"machine_id": "_PLANT_B_M01", "machine_name": "DCMC-1"},
    ]

    class Resolver:
        def id_from_name_or_id(self, _raw):
            return None, candidates

    monkeypatch.setattr(assistant, "get_resolver", lambda: Resolver())
    monkeypatch.setattr(assistant, "_is_authorized", lambda user_id, mid: mid == "_PLANT_B_M01")
    resolved, error = assistant._resolve_machine_params(
        "calculate_oee", {"machine_id": "DCMC-1"}, "OEE for DCMC-1", "operator-1"
    )

    assert error is None
    assert resolved["machine_id"] == "_PLANT_B_M01"


def test_ambiguous_machine_error_does_not_disclose_unauthorized_candidates(monkeypatch):
    from llm import assistant

    candidates = [
        {"machine_id": "_PLANT_A_M01", "machine_name": "DCMC-1"},
        {"machine_id": "_PLANT_B_M01", "machine_name": "DCMC-1"},
    ]

    class Resolver:
        def id_from_name_or_id(self, _raw):
            return None, candidates

    monkeypatch.setattr(assistant, "get_resolver", lambda: Resolver())
    monkeypatch.setattr(assistant, "_is_authorized", lambda _user_id, _mid: False)
    _resolved, error = assistant._resolve_machine_params(
        "calculate_oee", {"machine_id": "DCMC-1"}, "OEE for DCMC-1", "operator-1"
    )

    assert "available to your account" in error
    assert "_PLANT_A_M01" not in error and "_PLANT_B_M01" not in error
