from llm.router import _ROUTER_PROMPT_TEMPLATE, _format_function_schemas, _format_history
from llm.assistant import (
    _build_response_prompt,
    _resolve_machine_display,
    _compact_data_for_prompt,
)


def _sample_router_prompt(query="OEE of _FACTORY00001D01M13"):
    return _ROUTER_PROMPT_TEMPLATE.format(
        functions=_format_function_schemas(),
        history=_format_history(None),
        query=query,
    )


def test_router_prompt_gates_generic_words_as_non_metrics():
    prompt = _sample_router_prompt()
    for word in ("recommendation", "analysis", "summary", "report"):
        assert word in prompt  # named explicitly as NOT a metric on its own
    assert "NOT metrics alone" in prompt


def test_router_prompt_lists_all_supported_metrics():
    # "performance"/"availability"/"quality" are real supported metrics
    # (OEE sub-metrics), not generic words like "recommendation"/"summary"
    # - the router must never gate them out or ask for clarification when
    # one of them is already named in the query.
    prompt = _sample_router_prompt()
    for metric in (
        "oee", "availability", "performance", "quality",
        "downtime", "rejection", "production",
    ):
        assert metric in prompt


def test_router_prompt_has_manufacturing_context_examples():
    prompt = _sample_router_prompt()
    assert "recommend a movie" in prompt
    assert "any recommendation for __MACHINE_9__" in prompt


def test_router_examples_use_configured_machine_names_not_fixed_ids(monkeypatch):
    import re
    from unittest.mock import patch
    from llm import router
    monkeypatch.setattr(router, "_example_machines_cache", [])
    with patch("llm.machine_resolver.MachineResolver.all_machines",
               return_value=[{"machine_id": f"_D{i}", "machine_name": f"PLANT-{i}"} for i in range(1, 10)]):
        filled = router._with_example_machines(router._ROUTER_PROMPT_PREFIX)
    assert "any recommendation for PLANT-9" in filled
    assert not re.search(r"\b[Mm]00\d\b|__MACHINE_|__machine_", filled)


def test_router_prompt_decides_route_type_before_function_list():
    prompt = _sample_router_prompt()
    step1_pos = prompt.index("STEP 1")
    step2_pos = prompt.index("STEP 2")
    functions_pos = prompt.index("calculate_oee")
    assert step1_pos < step2_pos < functions_pos


def test_router_prompt_never_asks_model_for_intent():
    prompt = _sample_router_prompt()
    assert '"intent"' not in prompt


def test_router_function_list_dedupes_alias_by_intent():
    functions = _format_function_schemas()
    assert "get_production_summary" in functions
    assert "get_plant_production_summary" not in functions


def test_router_alias_function_still_valid_if_returned():
    # Not advertised in the prompt (see above), but must still be a
    # structurally valid function name so route_query() never rejects it
    # as "unknown" if a model names it anyway.
    from llm.router import _VALID_FUNCTIONS
    assert "get_plant_production_summary" in _VALID_FUNCTIONS


# Schema-driven parameters (Priority 1 - single source of truth): the
# router prompt must derive every parameter name, its required/optional
# flag, and its description directly from FUNCTION_SCHEMAS, with no
# separate hardcoded parameter table living in router.py.

def test_router_prompt_has_no_hardcoded_parameter_table():
    prompt = _sample_router_prompt()
    # This exact hardcoded mapping used to live in the STEP 2 line and
    # must never come back - function_schemas.py is the only source of
    # parameter info now.
    assert "machine-specific -> machine_id,start_date,end_date" not in prompt
    assert "comparison -> machine1,machine2,start_date,end_date" not in prompt


def test_router_prompt_lists_parameters_per_function_from_schema():
    from llm.function_schemas import FUNCTION_SCHEMAS
    prompt = _sample_router_prompt()
    for schema in FUNCTION_SCHEMAS:
        for pname in schema["parameters"]["properties"]:
            assert pname in prompt


def test_router_prompt_marks_required_vs_optional_parameters():
    prompt = _sample_router_prompt()
    # calculate_oee's machine_id is required
    assert "machine_id[required]" in prompt


def test_router_prompt_reflects_schema_change_automatically():
    # Adding a brand-new parameter to a schema's "parameters.properties"
    # must show up in the generated prompt without touching router.py -
    # this is the actual single-source-of-truth guarantee, exercised
    # end-to-end rather than just asserted in prose.
    import copy
    from llm import function_schemas as fs_module

    original = copy.deepcopy(fs_module.FUNCTION_SCHEMAS)
    try:
        fs_module.FUNCTION_SCHEMAS[0]["parameters"]["properties"]["shift"] = {
            "type": "string", "description": "Shift name e.g. Night"
        }
        prompt = _sample_router_prompt()
        assert "shift[optional]: Shift name e.g. Night" in prompt
    finally:
        fs_module.FUNCTION_SCHEMAS[:] = original


def test_router_prompt_never_includes_message_field():
    # The router only classifies - it must never ask the model to draft
    # any user-facing text.
    prompt = _sample_router_prompt()
    assert '"message"' not in prompt


_SAMPLE_DATA = "Machine: TC-32 (_FACTORY00001D01M27)\nOEE: 62%\nAvailability: 80%\nPerformance: 85%\nQuality: 91%"


def test_response_prompt_requires_yes_no_opener_for_questions():
    prompt = _build_response_prompt("calculate_oee", _SAMPLE_DATA, "Is _FACTORY00001D01M27 healthy?", None)
    assert '"Yes" or "No"' in prompt


def test_response_prompt_never_uses_machine_health_header():
    for fn in ("calculate_oee", "get_oee_analytics", "compare_machine_analytics"):
        prompt = _build_response_prompt(fn, _SAMPLE_DATA, "some question", None)
        assert "Machine Health:" not in prompt
        assert '"Machine Health"' in prompt  # explicitly forbidden, not silently omitted






def test_response_prompt_non_maintenance_asks_for_data_driven_recommendation():
    # Every other analytics function has no backend rule table, so the
    # single "Response" call itself must be asked for a short,
    # data-driven Recommendation section - never a hardcoded per-metric
    # mapping, and never a second LLM call.
    for fn in (
        "calculate_oee", "get_oee_analytics", "get_downtime_analytics",
        "get_machine_downtime", "get_machine_rejection", "get_rejection_analytics",
        "get_production_summary", "get_machine_production_summary",
        "compare_machine_analytics",
    ):
        prompt = _build_response_prompt(fn, _SAMPLE_DATA, "some question", None)
        assert "Recommendation:" in prompt
        assert "based only on the specific figures shown above" in prompt




def test_response_prompt_non_maintenance_analysis_still_kept_factual():
    # The analysis portion (before the Recommendation section) must still
    # read as factual/objective - only the trailing Recommendation
    # section is allowed to give advice.
    for fn in ("calculate_oee", "get_oee_analytics", "compare_machine_analytics"):
        prompt = _build_response_prompt(fn, _SAMPLE_DATA, "some question", None)
        assert "be strictly factual and objective" in prompt.lower()
        assert "save any recommendation for the separate" in prompt


def test_response_prompt_plant_wide_forbids_naming_a_machine():
    prompt = _build_response_prompt("get_oee_analytics", "OEE: 71%", "Is plant OEE high?", None)
    assert "never mention, name, or invent any individual machine" in prompt


# Time scope acknowledgment (Response Generation Refactor addendum): a
# stated time scope ("complete dataset", "from April to May", "last
# month", a custom range) must be guaranteed - via an explicit prompt
# instruction quoting the user's own phrase - not left to chance.

from llm.assistant import _detect_time_scope_phrase


def test_detects_complete_dataset_phrase():
    assert _detect_time_scope_phrase("Does _FACTORY00001D01M27 need servicing for the complete dataset?") == "the complete dataset"
    assert _detect_time_scope_phrase("Production summary for the entire dataset") == "the complete dataset"


def test_detects_month_range_phrase():
    assert _detect_time_scope_phrase("OEE of _FACTORY00001D01M18 from April to May") == "from April to May"


def test_detects_relative_period_phrase():
    assert _detect_time_scope_phrase("Plant downtime last month") == "last month"
    assert _detect_time_scope_phrase("Show downtime this week") == "this week"


def test_detects_explicit_custom_date_range():
    phrase = _detect_time_scope_phrase("OEE of _FACTORY00001D01M18 from 2026-01-01 to 2026-02-15")
    assert phrase == "from 2026-01-01 to 2026-02-15"


def test_no_time_scope_phrase_when_none_stated():
    assert _detect_time_scope_phrase("OEE of _FACTORY00001D01M18") is None
    assert _detect_time_scope_phrase("Compare _FACTORY00001D01M13 and _FACTORY00001D01M16") is None


def test_response_prompt_includes_time_scope_instruction_when_stated():
    prompt = _build_response_prompt(
        "calculate_oee", "Machine: _FACTORY00001D01M18\nOEE: 71%", "OEE of _FACTORY00001D01M18 from April to May", None
    )
    assert 'time scope: "from April to May"' in prompt
    assert "never omit it, invent a different one" in prompt


def test_response_prompt_omits_time_scope_instruction_when_not_stated():
    prompt = _build_response_prompt(
        "calculate_oee", "Machine: _FACTORY00001D01M18\nOEE: 71%", "OEE of _FACTORY00001D01M18", None
    )
    assert "time scope:" not in prompt


def test_response_prompt_time_scope_instruction_present_in_every_branch():
    # compare, plant-wide analytics, machine-specific analytics - every branch must wire
    # the instruction through, not just the default one.
    cases = [
        ("compare_machine_analytics", "Compare _FACTORY00001D01M13 and _FACTORY00001D01M16 for the complete dataset"),
        ("get_oee_analytics", "Plant OEE for the complete dataset"),
        ("calculate_oee", "OEE of _FACTORY00001D01M18 for the complete dataset"),
    ]
    for fn, query in cases:
        prompt = _build_response_prompt(fn, "sample data", query, None)
        assert 'time scope: "the complete dataset"' in prompt


def test_time_scope_instruction_worked_examples_read_naturally():
    # A phrase that already starts with a preposition ("from April to
    # May") must not produce a doubled-up "Based on from April to May"
    # example inside the instruction.
    prompt = _build_response_prompt(
        "calculate_oee", "Machine: _FACTORY00001D01M18\nOEE: 71%", "OEE of _FACTORY00001D01M18 from April to May", None
    )
    assert "Based on from" not in prompt
    assert "for from April to May" not in prompt


# Deterministic intent detection (YES_NO / INFORMATION / ACTION_ADVICE),
# decided in code before the prompt is built, not left to the LLM.

from llm.assistant import _detect_query_intent


def test_detects_yes_no_intent():
    for q in ("Does _FACTORY00001D01M27 need servicing?", "Is plant downtime high?", "Does Machine 4 require maintenance?"):
        assert _detect_query_intent(q) == "yes_no"


def test_detects_information_intent():
    for q in (
        "OEE of _FACTORY00001D01M18", "Availability of _FACTORY00001D01M16", "Plant downtime analysis",
        "Production summary", "Maintenance recommendation for _FACTORY00001D01M27",
        "OEE of _FACTORY00001D01M18 from April to May",
    ):
        assert _detect_query_intent(q) == "information"


def test_detects_action_advice_intent():
    for q in (
        "Any preventive measures for _FACTORY00001D01M27?", "Suggestions for Machine 3",
        "How can downtime be reduced?", "How can I improve OEE?",
    ):
        assert _detect_query_intent(q) == "action_advice"


def test_action_advice_takes_priority_over_modal_verb_openers():
    # Starts with "Can", a yes/no auxiliary, but is clearly an advice
    # request - advice detection must win.
    assert _detect_query_intent("Can you suggest preventive measures for _FACTORY00001D01M27?") == "action_advice"


def test_yes_no_response_prompt_never_reframes_as_advice_language():
    prompt = _build_response_prompt(
        "calculate_oee", "Machine: _FACTORY00001D01M27\nOEE: 41%",
        "Does _FACTORY00001D01M27 need servicing?", None,
    )
    assert '"Yes" or "No"' in prompt
    assert "request for advice" not in prompt


def test_action_advice_response_prompt_forbids_yes_no_and_reframing():
    prompt = _build_response_prompt(
        "calculate_oee", "Machine: _FACTORY00001D01M27\nOEE: 41%",
        "Any preventive measures for _FACTORY00001D01M27?", None,
    )
    assert "request for advice" in prompt
    assert "do not reframe it as asking whether servicing is needed" in prompt
    assert 'never start every reply with "The"' in prompt  # shared tail still present


def test_information_response_prompt_forbids_yes_no_opener():
    prompt = _build_response_prompt(
        "calculate_oee", "Machine: _FACTORY00001D01M18\nOEE: 71%", "OEE of _FACTORY00001D01M18 from April to May", None
    )
    assert 'never start with "Yes" or "No"' in prompt


def test_intent_detection_applies_across_all_prompt_branches():
    cases = [
        ("compare_machine_analytics", "Any preventive measures for _FACTORY00001D01M13 vs _FACTORY00001D01M16?"),
        ("get_oee_analytics", "Suggestions to improve plant OEE?"),
        ("calculate_oee", "How can I improve OEE for _FACTORY00001D01M18?"),
    ]
    for fn, query in cases:
        prompt = _build_response_prompt(fn, "sample data", query, None)
        assert "request for advice" in prompt, f"failed for {fn}"


# Machine display formatting: "<Machine Name> (<ID>)" everywhere a resolved
# machine appears in AI-generated chat text - not just the dashboard. Uses
# the real seeded database (same resolver every other module uses), never a
# hardcoded machine/name pair, so this stays valid for any machine in the
# dataset, not just one hand-picked example.

def _any_seeded_machine():
    from llm.machine_resolver import get_resolver
    machines = get_resolver().all_machines()
    assert machines, "expected at least one machine in the seeded database"
    return machines[0]


def test_resolve_machine_display_uses_name_and_id_format():
    machine = _any_seeded_machine()
    display = _resolve_machine_display(machine["machine_id"])
    assert display == machine["machine_name"]          # names only in user text (ID only for duplicate names)


def test_resolve_machine_display_falls_back_to_raw_id_when_unknown():
    assert _resolve_machine_display("_FACTORY00001D01M99") == "_FACTORY00001D01M99"




def test_compact_data_for_prompt_shows_name_and_id_on_machine_line():
    machine = _any_seeded_machine()
    data = [{
        "machine_id": machine["machine_id"],
        "machine_name": machine["machine_name"],
        "oee": 62.0,
        "needs_attention": True,
    }]
    compact = _compact_data_for_prompt(data)
    assert f"Machine: {machine['machine_name']}" in compact and machine["machine_id"] not in compact
    # the raw machine_name field must not be duplicated as its own line
    # once it's already folded into the "Machine: Name (ID)" line above.
    assert compact.count(machine["machine_name"]) == 1


def test_router_prompt_distinguishes_assistant_identity_from_external_creator():
    # System Interaction is limited to questions about THIS assistant's own
    # usage/capabilities; a question about who built/created it (an
    # external subject) must be routed OUT_OF_SCOPE, never GENERAL_CHAT -
    # confirm the router prompt actually carries that semantic rule.
    prompt = _sample_router_prompt("who created you")
    assert "external subject" in prompt
    assert "who created you" in prompt
