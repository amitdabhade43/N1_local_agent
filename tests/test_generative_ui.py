import json

import pytest

from generative_ui import UI_COMPONENTS, build_ui_spec, extract_ui_evidence


def test_extract_ui_evidence_requires_explicit_live_record_provenance():
    raw = json.dumps({"ok": True, "data": [
        {"id": 7, "systemName": "LAPTOP-7", "status": "HEALTHY"},
    ]})
    # Tool names are not a trust boundary. The registry must declare the
    # result as live records; unknown and schema/documentation outputs fail closed.
    assert extract_ui_evidence("call_api", raw) is None
    assert extract_ui_evidence("inspect_api", raw, result_kind="schema") is None
    assert extract_ui_evidence("mcp__inventory__list_assets", raw) is None
    assert extract_ui_evidence(
        "call_api", raw, result_kind="records"
    )["records"][0]["systemName"] == "LAPTOP-7"
    assert extract_ui_evidence(
        "mcp__inventory__list_assets", raw, result_kind="records"
    )["records"][0]["systemName"] == "LAPTOP-7"


def test_extract_ui_evidence_accepts_script_catalog_rows():
    raw = json.dumps({
        "total": 1,
        "returned": 1,
        "scripts": [{"id": 71, "name": "Inventory check", "active": True}],
        "catalog_complete": True,
        "truncated": False,
    })

    evidence = extract_ui_evidence(
        "list_automation_scripts", raw, result_kind="records"
    )

    assert evidence is not None
    assert evidence["records"] == [
        {"id": 71, "name": "Inventory check", "active": True}
    ]


def test_extract_ui_evidence_removes_credential_fields_and_bounds_rows():
    raw = json.dumps({"rows": [
        {"id": 1, "name": "Device A", "accessToken": "should-not-leak",
         "nested": {"password": "hidden"}},
    ]})
    evidence = extract_ui_evidence("call_api", raw, result_kind="records")
    assert evidence is not None
    assert evidence["records"] == [{"id": 1, "name": "Device A"}]


def test_ui_spec_uses_server_evidence_not_model_supplied_records():
    evidence = [{
        "source_tool": "call_api",
        "records": [
            {"id": 1, "systemName": "NODE-1", "status": "HEALTHY"},
            {"id": 2, "systemName": "NODE-2", "status": "OFFLINE"},
        ],
    }]
    spec = build_ui_spec({
        "component": "device_table",
        "title": "Device inventory",
        "columns": ["systemName", "status", "nonexistent"],
        "records": [{"systemName": "MODEL-INVENTED"}],
    }, evidence)
    assert spec["schema"] == "ninjaone.ui.v1"
    assert spec["evidence_backed"] is True
    assert spec["columns"] == ["systemName", "status"]
    assert [row["systemName"] for row in spec["records"]] == ["NODE-1", "NODE-2"]
    assert spec["metrics"]["status_counts"] == {"HEALTHY": 1, "OFFLINE": 1}


def test_ui_spec_rejects_unknown_component_and_missing_evidence():
    assert "device_table" in UI_COMPONENTS
    assert build_ui_spec({"component": "arbitrary_html", "title": "x"}, [{"records": [{"x": 1}]}]) is None
    assert build_ui_spec({"component": "device_table", "title": "x"}, []) is None


def test_ui_spec_caps_records_and_columns():
    rows = [{"field_" + str(i): i for i in range(12)} for _ in range(80)]
    spec = build_ui_spec(
        {"component": "generic_table", "title": "Bounded", "columns": list(rows[0])},
        [{"source_tool": "call_api", "records": rows}],
    )
    assert len(spec["records"]) == 80
    assert len(spec["columns"]) == 8



def test_ui_spec_sends_only_selected_columns_to_frontend():
    spec = build_ui_spec(
        {"component": "generic_table", "title": "Minimized", "columns": ["name"]},
        [{"source_tool": "call_api", "records": [{"name": "NODE-1", "email": "person@example.com", "id": 1}]}],
    )
    assert spec["records"] == [{"name": "NODE-1"}]


def test_ui_spec_marks_partial_evidence():
    spec = build_ui_spec(
        {"component": "device_table", "title": "Partial"},
        [{"source_tool": "call_api", "verification_status": "partial",
          "records": [{"systemName": "NODE-1", "status": "ONLINE"}]}],
    )
    assert spec["completeness"] == "partial"



@pytest.mark.parametrize("component", [
    "device_detail", "relationship_graph", "investigation_report",
])
def test_additional_ui_components_are_allowlisted_and_evidence_bound(component):
    evidence = [{
        "source_tool": "call_api",
        "records": [{"id": 10, "systemName": "NODE-10", "status": "ONLINE"}],
    }]
    spec = build_ui_spec({"component": component, "title": "Verified evidence"}, evidence)
    assert spec is not None
    assert spec["component"] == component
    assert spec["records"] == [{"id": 10, "systemName": "NODE-10", "status": "ONLINE"}]
    assert spec["evidence_backed"] is True



def test_choose_ui_presentation_selects_device_table_without_model_tool_call():
    from generative_ui import choose_ui_presentation

    evidence = [{"source_tool": "call_api", "records": [
        {"id": 52, "systemName": "RENE-LAPTOP", "dnsName": "rene-laptop.example"},
    ]}]
    choice = choose_ui_presentation("List accessible devices for Rene", evidence)
    assert choice["component"] == "generic_table"
    assert "systemName" in choice["columns"]
    spec = build_ui_spec(choice, evidence)
    assert spec["records"] == evidence[0]["records"]


def test_choose_ui_presentation_selects_timeline_for_audit_history():
    from generative_ui import choose_ui_presentation

    evidence = [{"source_tool": "call_api", "records": [
        {"activityTime": "2026-12-24T10:00:00Z", "activityType": "NODE_DELETED"},
    ]}]
    choice = choose_ui_presentation("Show device deletion audit history", evidence)
    assert choice["component"] == "activity_timeline"


def test_choose_ui_presentation_does_not_invent_cards_without_verified_rows():
    from generative_ui import choose_ui_presentation

    assert choose_ui_presentation("List devices", []) is None
    assert choose_ui_presentation("List devices", [{"records": []}]) is None



def test_operation_result_is_an_allowlisted_component():
    assert "operation_result" in UI_COMPONENTS


def test_ui_selection_uses_generic_schema_without_resource_specific_fields():
    from generative_ui import choose_ui_presentation

    evidence = [{"source_tool": "mcp__custom__search", "records": [
        {"recordKey": "A-1", "displayLabel": "Example", "lifecycleState": "active"},
        {"recordKey": "A-2", "displayLabel": "Another", "lifecycleState": "inactive"},
    ]}]
    choice = choose_ui_presentation("Show these records", evidence)
    assert choice["component"] == "generic_table"
    spec = build_ui_spec(choice, evidence)
    assert spec["records"] == evidence[0]["records"]
    assert spec["columns"] == ["recordKey", "displayLabel", "lifecycleState"]


def test_ui_evidence_accepts_arbitrary_mcp_tool_name():
    raw = json.dumps({"data": [{"key": "value"}]})
    evidence = extract_ui_evidence("mcp__custom__read", raw, result_kind="records")
    assert evidence is not None
    assert evidence["records"] == [{"key": "value"}]


def test_ui_evidence_rejects_schema_documentation_even_when_it_contains_rows():
    raw = json.dumps({"fields": [
        {"name": "id", "in": "path", "required": True, "description": "End user identifier"},
        {"name": "uid", "in": "query", "required": False, "description": "User ID"},
    ]})
    assert extract_ui_evidence("mcp__custom__inspect", raw, result_kind="schema") is None
    assert extract_ui_evidence("mcp__custom__inspect", raw) is None


def test_ui_evidence_accepts_generic_records_only_with_declared_provenance():
    raw = json.dumps({"payload": {"items": [{"recordKey": "R-1", "state": "active"}]}})
    evidence = extract_ui_evidence("mcp__custom__list", raw, result_kind="records")
    assert evidence is not None
    assert evidence["records"] == [{"recordKey": "R-1", "state": "active"}]
