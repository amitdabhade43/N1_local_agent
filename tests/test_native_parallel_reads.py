import json
import threading
from types import SimpleNamespace

import ninja_native
from agent_runtime import AgentDefinition, EventBus, SubagentManager, TaskRegistry


def _tool_call(call_id, operation_id):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(
            name="call_api",
            arguments=json.dumps({"operation_id": operation_id}),
        ),
    )


def test_independent_read_only_get_calls_execute_concurrently(monkeypatch):
    monkeypatch.setattr(
        ninja_native.core,
        "OPS",
        {
            "get_devices": {"method": "GET", "read_only": True},
            "get_users": {"method": "GET", "read_only": True},
        },
    )
    barrier = threading.Barrier(2)
    calls = []

    def fake_exec_tool(name, args, allowed=None):
        calls.append(args["operation_id"])
        barrier.wait(timeout=2)
        return json.dumps({"operation": args["operation_id"]})

    monkeypatch.setattr(ninja_native.core, "exec_tool", fake_exec_tool)

    results = ninja_native._execute_parallel_read_batch(
        [_tool_call("call-1", "get_devices"), _tool_call("call-2", "get_users")],
        allowed_tools={"call_api"},
    )

    assert set(results) == {"call-1", "call-2"}
    assert json.loads(results["call-1"][0])["operation"] == "get_devices"
    assert json.loads(results["call-2"][0])["operation"] == "get_users"
    assert set(calls) == {"get_devices", "get_users"}


def test_mutating_or_non_get_calls_fall_back_to_sequential_execution(monkeypatch):
    monkeypatch.setattr(
        ninja_native.core,
        "OPS",
        {
            "get_devices": {"method": "GET", "read_only": True},
            "patch_device": {"method": "PATCH", "read_only": False},
        },
    )
    monkeypatch.setattr(
        ninja_native.core,
        "exec_tool",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not execute in batch")),
    )

    assert ninja_native._execute_parallel_read_batch(
        [_tool_call("call-1", "get_devices"), _tool_call("call-2", "patch_device")],
        allowed_tools={"call_api"},
    ) == {}


def test_duplicate_get_calls_are_not_parallelized(monkeypatch):
    monkeypatch.setattr(
        ninja_native.core,
        "OPS",
        {"get_devices": {"method": "GET", "read_only": True}},
    )
    assert ninja_native._execute_parallel_read_batch(
        [_tool_call("call-1", "get_devices"), _tool_call("call-2", "get_devices")],
        allowed_tools={"call_api"},
    ) == {}



def test_cross_resource_read_batch_runs_real_bounded_specialist_children(monkeypatch):
    tasks = TaskRegistry()
    events = EventBus()
    manager = SubagentManager(tasks=tasks, events=events, max_depth=1, max_children=2)
    root = tasks.create("orchestrator", "cross-resource request")
    tasks.start(root.task_id)
    emitted = []
    events.subscribe(emitted.append)

    inventory = AgentDefinition(
        name="inventory", description="Inventory specialist", instructions="",
        allowed_tools=frozenset({"call_api"}), read_only=True,
    )
    people = AgentDefinition(
        name="people", description="People specialist", instructions="",
        allowed_tools=frozenset({"call_api"}), read_only=True,
    )
    monkeypatch.setattr(ninja_native.core, "NINJA_SUBAGENTS", manager)
    monkeypatch.setattr(
        ninja_native.core, "specialists_for_request",
        lambda question, limit=3: [inventory, people],
    )
    monkeypatch.setattr(ninja_native.core, "OPS", {
        "get_devices": {"method": "GET", "read_only": True, "path": "/v2/devices"},
        "get_end_users": {"method": "GET", "read_only": True, "path": "/v2/user/end-users"},
    })
    calls = []

    def fake_exec_tool(name, args, allowed=None):
        calls.append((args["operation_id"], set(allowed or ())))
        return json.dumps({"rows": [{"operation": args["operation_id"]}]})

    monkeypatch.setattr(ninja_native.core, "exec_tool", fake_exec_tool)

    results = ninja_native._execute_parallel_read_batch(
        [_tool_call("device-call", "get_devices"), _tool_call("people-call", "get_end_users")],
        allowed_tools={"call_api"},
        parent_task_id=root.task_id,
        request_text="show devices assigned to user Rene",
    )

    assert set(results) == {"device-call", "people-call"}
    assert {json.loads(result[0])["rows"][0]["operation"] for result in results.values()} == {
        "get_devices", "get_end_users"
    }
    assert {name for name, _allowed in calls} == {"get_devices", "get_end_users"}
    assert all("call_api" in allowed for _name, allowed in calls)
    assert [event.kind for event in emitted].count("task_started") == 2
    assert [event.kind for event in emitted].count("task_completed") == 2
    assert len(tasks.children_of(root.task_id)) == 2
