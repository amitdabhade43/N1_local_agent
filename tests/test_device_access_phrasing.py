import json

import pytest

import ninja_agent as agent
import ninja_native

EMAIL = "admin_pr@example.com"


@pytest.mark.parametrize("question", [
    f"add device access VM-680B761 to {EMAIL}",
    f"add device access VM-680B761 to <{EMAIL}>",
    f"add VM-680B761 to {EMAIL} for device access",
    f"grant {EMAIL} access to VM-680B761",
])
def test_email_phrasings_prepare_one_approval(monkeypatch, question):
    def resolve(args):
        kind, name = args["kind"], args["name"]
        if kind == "device":
            rows = [{"id": 8152, "systemName": "VM-680B761"}]
        elif kind == "end_user" and name.lower() == EMAIL:
            rows = [{"id": 31, "firstName": "Admin", "lastName": "PR", "email": EMAIL, "accessibleDeviceIds": []}]
        else:
            rows = []
        return json.dumps({"matches": rows, "total_matches": len(rows)})

    ops = agent.load_ops()
    monkeypatch.setattr(agent, "OPS", ops)
    calls = []
    monkeypatch.setattr(agent, "t_resolve", resolve)
    monkeypatch.setattr(agent, "t_call", lambda args: calls.append(args) or json.dumps({"approval_required": True}))
    result = agent.recipe_add_device_access(question)
    assert result and "approval_required" in result, result
    assert len(calls) == 1
    assert "8152" in json.dumps(calls[0]) and "31" in json.dumps(calls[0])
