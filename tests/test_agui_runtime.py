import json

import pytest

pytest.importorskip("ag_ui")

import agui_runtime


def decode_frame(frame):
    line = next(line for line in frame.splitlines() if line.startswith("data: "))
    return json.loads(line[6:])


def test_run_started_event_is_encoded_as_ag_ui_sse():
    event = agui_runtime.event("RUN_STARTED", thread_id="thread-1", run_id="run-1")
    payload = decode_frame(agui_runtime.encode(event))
    assert payload["type"] == "RUN_STARTED"
    assert payload["threadId"] == "thread-1"
    assert payload["runId"] == "run-1"
    assert payload["protocolVersion"] == "1.0"


def test_custom_generative_ui_event_preserves_typed_payload():
    payload = {"schema": "ninjaone.ui.v1", "component": "device_table", "records": []}
    decoded = decode_frame(agui_runtime.encode(agui_runtime.custom("ninja.generative_ui", payload)))
    assert decoded["type"] == "CUSTOM"
    assert decoded["name"] == "ninja.generative_ui"
    assert decoded["value"] == payload


def test_tool_result_and_shared_state_events_use_protocol_models():
    tool = agui_runtime.event(
        "TOOL_CALL_RESULT", message_id="message-1", tool_call_id="tool-1",
        content='{"ok":true}', role="tool",
    )
    state = agui_runtime.event("STATE_SNAPSHOT", snapshot={"status": "running"})
    assert decode_frame(agui_runtime.encode(tool))["toolCallId"] == "tool-1"
    assert decode_frame(agui_runtime.encode(state))["snapshot"] == {"status": "running"}


def test_subagent_lifecycle_events_encode_with_run_identity():
    started = agui_runtime.event("SUBAGENT_STARTED", subagent_run_id="child-1", name="Inventory")
    finished = agui_runtime.event("SUBAGENT_FINISHED", subagent_run_id="child-1", result={"status": "ok"})
    assert decode_frame(agui_runtime.encode(started))["subagentRunId"] == "child-1"
    assert decode_frame(agui_runtime.encode(finished))["result"] == {"status": "ok"}
