"""Answers show machine names, not internal machine IDs; the result data keeps its IDs."""
from unittest.mock import patch

from llm import assistant

NAMES = {"_DIGIFAC00001D01M01": "HMC -2", "_DIGIFAC00001D01M02": "STAR-02(SR-32)", "_DIGIFAC00001D01M10": "VC-38"}


def _name(mid):
    return NAMES.get(mid, mid)


def test_ids_are_removed_or_replaced_by_names():
    with patch.object(assistant, "_machine_name_only", side_effect=_name):
        h = assistant.hide_machine_ids
        assert h("HMC -2 (_DIGIFAC00001D01M01) – High: 110431.5 min of breakdown downtime.") == \
            "HMC -2 – High: 110431.5 min of breakdown downtime."
        assert h("1. **STAR-02(SR-32)** (_DIGIFAC00001D01M02) - High") == "1. **STAR-02(SR-32)** - High"
        assert h("Machine _DIGIFAC00001D01M10 has no records.") == "Machine VC-38 has no records."
        assert h("(_DIGIFAC00001D01M10) only") == "(VC-38) only"
        assert h("Unknown (_XYZ12345678) stays.") == "Unknown (_XYZ12345678) stays."


def test_only_the_text_changes_not_the_data():
    response = {"reply": "HMC -2 (_DIGIFAC00001D01M01) - High", "summary": "HMC -2 (_DIGIFAC00001D01M01)",
                "recommendations": ["Check _DIGIFAC00001D01M01 spindle"],
                "raw_data": {"data": [{"machine_id": "_DIGIFAC00001D01M01"}]}, "arguments": {"machine_id": "_DIGIFAC00001D01M01"}}
    with patch.object(assistant, "_machine_name_only", side_effect=_name):
        out = assistant._for_users(response)
    assert out["reply"] == "HMC -2 - High" and out["summary"] == "HMC -2"
    assert out["recommendations"] == ["Check HMC -2 spindle"]
    assert out["raw_data"]["data"][0]["machine_id"] == "_DIGIFAC00001D01M01"
    assert out["arguments"]["machine_id"] == "_DIGIFAC00001D01M01"
