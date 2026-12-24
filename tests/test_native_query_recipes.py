import json

import ninja_agent
import ninja_native


def test_technician_role_count_counts_unique_members_not_duplicate_role_memberships(monkeypatch):
    operation = {
        "id": "getUserRoles",
        "method": "GET",
        "path": "/v2/user/roles",
    }
    rows = ninja_agent.FetchRows([
        {
            "id": 10,
            "name": "Technician Admin",
            "type": "TECHNICIAN",
            "members": [
                {"id": 1, "name": "Rene Piuk"},
                {"id": 2, "name": "Alex Example"},
            ],
        },
        {
            "id": 11,
            "name": "Technician Support",
            "type": "TECHNICIAN",
            "members": [
                {"id": 2, "name": "Alex Example"},
                {"id": 3, "name": "Sam Example"},
            ],
        },
    ])
    calls = []

    monkeypatch.setattr(
        ninja_agent,
        "op_by_path",
        lambda path: operation if path == "/v2/user/roles" else None,
    )

    def fake_fetch(op, path, query):
        calls.append((op, path, query))
        return rows

    monkeypatch.setattr(ninja_agent, "fetch", fake_fetch)

    answer = ninja_agent.recipe_count_technician_role_users(
        "How many user in technician role?"
    )

    assert "3 distinct user(s)" in answer
    assert "2 technician-type role(s)" in answer
    assert "4 role membership(s)" in answer
    assert calls == [(operation, "/v2/user/roles", {"roleType": "TECHNICIAN"})]


def test_technician_role_count_is_used_by_native_fast_path(monkeypatch):
    expected = "3 distinct user(s) are members of 2 technician-type role(s)."
    called = []

    monkeypatch.setattr(
        ninja_agent,
        "recipe_count_technician_role_users",
        lambda question: called.append(question) or expected,
    )

    answer = ninja_agent.fast_path("How many user in technician role?")

    assert answer == expected
    assert called == ["How many user in technician role?"]


def test_technician_role_count_does_not_claim_complete_total_for_partial_data(monkeypatch):
    operation = {
        "id": "getUserRoles",
        "method": "GET",
        "path": "/v2/user/roles",
    }
    rows = ninja_agent.FetchRows(
        [{"id": 10, "name": "Technician Admin", "members": [{"id": 1}]}],
        complete=False,
        note="Role inventory paging did not complete.",
    )
    monkeypatch.setattr(
        ninja_agent,
        "op_by_path",
        lambda path: operation if path == "/v2/user/roles" else None,
    )
    monkeypatch.setattr(ninja_agent, "fetch", lambda *args, **kwargs: rows)

    answer = ninja_agent.recipe_count_technician_role_users(
        "How many users are in technician roles?"
    )

    assert answer.startswith("At least 1 distinct user")
    assert "complete total is unknown" in answer
    assert "paging did not complete" in answer


def test_person_first_device_access_request_resolves_user_and_device_separately(monkeypatch):
    end_user = {
        "id": 42,
        "firstName": "Rene",
        "lastName": "Piuk",
        "email": "rene.piuk@example.com",
        "userType": "END_USER",
        "organizationId": 6,
        "accessibleDeviceIds": [],
    }
    device = {
        "id": 50,
        "systemName": "VM-6804B761",
        "organizationId": 7,
    }
    calls = []

    def fake_resolve(arguments):
        kind, name = arguments["kind"], arguments["name"]
        calls.append((kind, name))
        if kind == "end_user":
            return json.dumps({"matches": [None, end_user], "total_matches": 1})
        if kind == "user":
            # The same END_USER also appears in /v2/users; this must not
            # be misclassified as a second console-user identity.
            return json.dumps({"matches": [end_user], "total_matches": 1})
        if kind in {"technician", "contact"}:
            return json.dumps({"matches": [], "total_matches": 0})
        if kind == "device":
            return json.dumps({"matches": [None, device], "total_matches": 1})
        return json.dumps({"matches": [], "total_matches": 0})

    monkeypatch.setattr(ninja_agent, "t_resolve", fake_resolve)
    monkeypatch.setattr(ninja_agent, "OPS", {
        "patchEndUserDeviceAccess": {
            "id": "patchEndUserDeviceAccess",
            "method": "PATCH",
            "path": "/v2/user/end-user/{id}/device-access",
        }
    })
    prepared_calls = []

    def fake_t_call(arguments):
        prepared_calls.append(arguments)
        return json.dumps({
            "approval_required": True,
            "operation_id": arguments["operation_id"],
            "method": "PATCH",
            "path": "/v2/user/end-user/42/device-access",
            "body": arguments["body"],
        })

    monkeypatch.setattr(ninja_agent, "t_call", fake_t_call)

    result = json.loads(
        ninja_agent.recipe_add_device_access("Give Rene Piuk access to VM-6804B761")
    )

    assert result["approval_required"] is True
    assert result["body"] == {"addDeviceIds": [50]}
    assert "Rene Piuk" in result["summary"]
    assert "VM-6804B761" in result["summary"]
    # Cross-check name-only targets across all people inventories, while
    # collapsing duplicate full-name records by NinjaOne userType.
    assert calls == [
        ("end_user", "Rene Piuk"),
        ("user", "Rene Piuk"),
        ("technician", "Rene Piuk"),
        ("contact", "Rene Piuk"),
        ("device", "VM-6804B761"),
    ]
    assert len(prepared_calls) == 1


def test_person_first_device_access_request_stops_for_ambiguous_rene(monkeypatch):
    end_user = {
        "id": 42,
        "firstName": "Rene",
        "lastName": "Piuk",
        "email": "rene.piuk@example.com",
        "userType": "END_USER",
        "accessibleDeviceIds": [],
    }
    technician = {
        "id": 31,
        "firstName": "Rene",
        "lastName": "Piuk",
        "email": "pc.admin.rene@example.com",
        "userType": "TECHNICIAN",
    }

    def fake_resolve(arguments):
        kind = arguments["kind"]
        if kind == "end_user":
            return json.dumps({"matches": [end_user], "total_matches": 1})
        if kind == "user":
            return json.dumps({
                "matches": [end_user, technician],
                "total_matches": 2,
            })
        if kind == "technician":
            return json.dumps({"matches": [technician], "total_matches": 1})
        if kind == "contact":
            return json.dumps({"matches": [], "total_matches": 0})
        raise AssertionError("Device lookup must wait until the person is selected.")

    monkeypatch.setattr(ninja_agent, "t_resolve", fake_resolve)
    monkeypatch.setattr(ninja_agent, "t_call", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("No write may be prepared for an ambiguous person.")
    ))

    answer = ninja_agent.recipe_add_device_access("Give Rene Piuk access to VM-6804B761")

    assert "Multiple NinjaOne people records matched" in answer
    assert "Which user should receive the device access" in answer
    assert "No change has been prepared" in answer

def test_person_first_device_access_rejects_non_object_write_validator_response(monkeypatch):
    end_user = {
        "id": 42,
        "firstName": "Rene",
        "lastName": "Piuk",
        "email": "rene.piuk@example.com",
        "accessibleDeviceIds": [],
    }
    device = {"id": 50, "systemName": "VM-6804B761"}

    def fake_resolve(arguments):
        if arguments["kind"] == "end_user":
            return json.dumps({"matches": [end_user]})
        if arguments["kind"] in {"user", "technician", "contact"}:
            return json.dumps({"matches": []})
        if arguments["kind"] == "device":
            return json.dumps({"matches": [device]})
        raise AssertionError(f"Unexpected resolver kind: {arguments['kind']}")

    monkeypatch.setattr(ninja_agent, "t_resolve", fake_resolve)
    monkeypatch.setattr(ninja_agent, "OPS", {
        "patchEndUserDeviceAccess": {
            "id": "patchEndUserDeviceAccess",
            "method": "PATCH",
            "path": "/v2/user/end-user/{id}/device-access",
        }
    })
    monkeypatch.setattr(ninja_agent, "t_call", lambda _arguments: "null")

    answer = ninja_agent.recipe_add_device_access(
        "Give Rene Piuk access to VM-6804B761"
    )

    assert "validator returned a non-object response" in answer
    assert "No change was prepared" in answer


def test_accessible_device_list_phrase_routes_to_verified_native_result_pipeline(monkeypatch):
    monkeypatch.setattr(ninja_native, "_ensure", lambda: None)
    query = "List accessible records for an end user"

    result = ninja_native._try_fast_path("session-generic-result-routing", query)

    # Structured reads bypass the legacy text-only shortcut; the Native tool
    # loop obtains verified records and selects the UI component.
    assert result is None
    assert ninja_native._prefer_generative_ui_request(query)

def test_accessible_device_list_phrase_with_for_uses_the_person_tail(monkeypatch):
    user = {
        "id": 31,
        "firstName": "Rene",
        "lastName": "Piuk",
        "accessibleDeviceIds": [],
        "assignedDeviceIds": [],
        "match": 1.0,
    }
    calls = []

    def fake_resolve(arguments):
        calls.append(arguments)
        return json.dumps({"matches": [user], "total_matches": 1})

    monkeypatch.setattr(ninja_agent, "t_resolve", fake_resolve)
    monkeypatch.setattr(ninja_agent, "op_by_path", lambda _path: None)

    answer = ninja_agent.fast_path("List of accessible devices for Rene")

    assert "NinjaOne device-access details for Rene Piuk" in answer
    assert "Accessible devices (0)" in answer
    assert calls == [{"kind": "end_user", "name": "rene"}]



def test_structured_result_requests_bypass_text_only_fast_path():
    assert ninja_native._prefer_generative_ui_request("List accessible devices of Rene")
    assert ninja_native._prefer_generative_ui_request("Show device deletion audit history")
    assert ninja_native._prefer_generative_ui_request("How many devices are offline?")
    assert not ninja_native._prefer_generative_ui_request("Hello, how are you?")
    assert not ninja_native._prefer_generative_ui_request("Add device 8152 to Rene")


def test_access_clarification_resumes_only_exact_candidate_email():
    session_id = "clarification-exact"
    ninja_native._pending_access_clarifications[session_id] = {
        "device": "VM-68B761",
        "candidates": {"person.one@example.test": True, "person.two@example.test": True},
        "created_at": ninja_native.time.time(),
    }
    resumed = ninja_native._resume_access_clarification(session_id, "PERSON.ONE@example.test")
    assert resumed == "add VM-68B761 to <person.one@example.test> for device access"
    assert session_id not in ninja_native._pending_access_clarifications


def test_access_clarification_rejects_email_not_in_exact_candidate_set():
    session_id = "clarification-mismatch"
    ninja_native._pending_access_clarifications[session_id] = {
        "device": "VM-68B761",
        "candidates": {"admin@example.test": True, "other@example.test": True},
        "created_at": ninja_native.time.time(),
    }
    answer = ninja_native._resume_access_clarification(session_id, "admin2@example.test")
    assert answer.startswith("Identity choice required:")
    assert "admin@example.test" in answer
    assert session_id in ninja_native._pending_access_clarifications


def test_access_clarification_does_not_route_free_text_as_a_new_request():
    session_id = "clarification-free-text"
    ninja_native._pending_access_clarifications[session_id] = {
        "device": "VM-68B761",
        "candidates": {"admin@example.test": True},
        "created_at": ninja_native.time.time(),
    }
    answer = ninja_native._resume_access_clarification(session_id, "Rene please")
    assert answer.startswith("Identity choice required:")


def test_tool_fingerprint_uses_operation_identity_not_operation_alias(monkeypatch):
    monkeypatch.setattr(ninja_agent, "OPS", {
        "listUsers": {"id": "listUsers", "method": "GET", "path": "/v2/users"},
        "getUsers": {"id": "getUsers", "method": "GET", "path": "/v2/users"},
    })
    first = ninja_native._tool_call_fingerprint("call_api", {
        "operation_id": "listUsers", "query": {"pageSize": 100}
    })
    second = ninja_native._tool_call_fingerprint("call_api", {
        "operation_id": "getUsers", "query": {"pageSize": 100}
    })
    assert first == second


def test_tool_fingerprint_preserves_pagination_differences(monkeypatch):
    operation_id = "listUsers"
    monkeypatch.setattr(ninja_agent, "OPS", {operation_id: {"id": operation_id, "method": "GET", "path": "/v2/users"}})
    first = ninja_native._tool_call_fingerprint("call_api", {
        "operation_id": operation_id, "query": {"pageSize": 100, "after": 10}
    })
    second = ninja_native._tool_call_fingerprint("call_api", {
        "operation_id": operation_id, "query": {"pageSize": 100, "after": 20}
    })
    assert first != second


def test_tool_registry_marks_schema_tools_separately_from_live_records():
    assert ninja_agent.NINJA_TOOL_REGISTRY.get("call_api").result_kind == "records"
    assert ninja_agent.NINJA_TOOL_REGISTRY.get("resolve_entity").result_kind == "records"
    assert ninja_agent.NINJA_TOOL_REGISTRY.get("inspect_api").result_kind == "schema"
    assert ninja_agent.NINJA_TOOL_REGISTRY.get("inspect_schema").result_kind == "schema"


def test_access_clarification_expires_instead_of_reusing_stale_candidates():
    session_id = "clarification-expired"
    ninja_native._pending_access_clarifications[session_id] = {
        "device": "VM-68B761",
        "candidates": {"admin@example.test": True},
        "created_at": ninja_native.time.time() - 601,
    }
    assert ninja_native._resume_access_clarification(session_id, "admin@example.test") is None
    assert session_id not in ninja_native._pending_access_clarifications


def test_device_access_first_clarification_resumes_exact_email_candidate():
    history = [
        {"role": "user", "content": "add device access VM-68B761 to Rene"},
        {"role": "assistant", "content": (
            'Multiple NinjaOne people records matched "Rene".\n'
            'Which user should receive the device access for "VM-68B761"?\n'
            '1. Rene Piuk <rene.one@example.com> (end-user ID 8152)\n'
            '2. Rene Piuk <rene.two@example.com> (technician ID 42)\n'
            'No change has been prepared.'
        )},
    ]

    resumed, clarification = ninja_native._resolve_device_access_clarification(
        "rene.one@example.com", history
    )

    assert clarification is None
    assert resumed == "add VM-68B761 to Rene Piuk <rene.one@example.com> for device access"


def test_device_access_first_clarification_rejects_unlisted_email():
    history = [
        {"role": "user", "content": "add device access VM-68B761 to Rene"},
        {"role": "assistant", "content": (
            'Which user should receive the device access for "VM-68B761"?\n'
            '1. Rene Piuk <rene.one@example.com> (end-user ID 8152)\n'
            '2. Rene Piuk <rene.two@example.com> (technician ID 42)\n'
            'No change has been prepared.'
        )},
    ]

    resumed, clarification = ninja_native._resolve_device_access_clarification(
        "rene.typo@example.com", history
    )

    assert resumed is None
    assert clarification is not None
    assert "rene.one@example.com" in clarification
    assert "rene.two@example.com" in clarification
    assert "No change has been prepared" in clarification
