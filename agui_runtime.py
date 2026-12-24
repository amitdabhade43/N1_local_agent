"""AG-UI 1.0 event helpers for the existing Native/MCP runtime.

This is a protocol adapter, not an agent framework replacement. It maps the
project's existing progress/activity records to typed AG-UI events.
"""
from __future__ import annotations

from typing import Any


def _sdk():
    try:
        from ag_ui.core import (
            ActivitySnapshotEvent,
            CustomEvent,
            EventType,
            PROTOCOL_VERSION,
            RunErrorEvent,
            RunFinishedEvent,
            RunStartedEvent,
            StepFinishedEvent,
            StepStartedEvent,
            StateSnapshotEvent,
            SubagentErrorEvent,
            SubagentFinishedEvent,
            SubagentStartedEvent,
            TextMessageContentEvent,
            TextMessageEndEvent,
            TextMessageStartEvent,
            ToolCallArgsEvent,
            ToolCallEndEvent,
            ToolCallStartEvent,
            ToolCallResultEvent,
        )
        from ag_ui.encoder import EventEncoder
    except ImportError as exc:
        raise RuntimeError(
            "AG-UI support is not installed. Install the project requirements "
            "including ag-ui-protocol."
        ) from exc
    return locals()


def encode(event: Any) -> str:
    """Encode a typed AG-UI event as a standards-compliant SSE frame."""
    sdk = _sdk()
    return sdk["EventEncoder"]().encode(event)


def event(event_name: str, **fields: Any) -> Any:
    """Create a typed AG-UI event by its protocol discriminator."""
    sdk = _sdk()
    mapping = {
        "RUN_STARTED": sdk["RunStartedEvent"],
        "RUN_FINISHED": sdk["RunFinishedEvent"],
        "RUN_ERROR": sdk["RunErrorEvent"],
        "STEP_STARTED": sdk["StepStartedEvent"],
        "STEP_FINISHED": sdk["StepFinishedEvent"],
        "TEXT_MESSAGE_START": sdk["TextMessageStartEvent"],
        "TEXT_MESSAGE_CONTENT": sdk["TextMessageContentEvent"],
        "TEXT_MESSAGE_END": sdk["TextMessageEndEvent"],
        "TOOL_CALL_START": sdk["ToolCallStartEvent"],
        "TOOL_CALL_ARGS": sdk["ToolCallArgsEvent"],
        "TOOL_CALL_END": sdk["ToolCallEndEvent"],
        "TOOL_CALL_RESULT": sdk["ToolCallResultEvent"],
        "STATE_SNAPSHOT": sdk["StateSnapshotEvent"],
        "SUBAGENT_STARTED": sdk["SubagentStartedEvent"],
        "SUBAGENT_FINISHED": sdk["SubagentFinishedEvent"],
        "SUBAGENT_ERROR": sdk["SubagentErrorEvent"],
    }
    if event_name == "RUN_STARTED":
        fields.setdefault("protocol_version", sdk["PROTOCOL_VERSION"])
    if event_name == "CUSTOM":
        return sdk["CustomEvent"](name=fields.pop("name"), value=fields.pop("value"), **fields)
    if event_name == "ACTIVITY_SNAPSHOT":
        return sdk["ActivitySnapshotEvent"](**fields)
    cls = mapping.get(event_name)
    if cls is None:
        raise ValueError(f"Unsupported AG-UI event: {event_name}")
    return cls(**fields)


def custom(name: str, value: Any) -> Any:
    return event("CUSTOM", name=name, value=value)


def activity(message_id: str, activity_type: str, content: Any) -> Any:
    return event(
        "ACTIVITY_SNAPSHOT",
        message_id=message_id,
        activity_type=activity_type,
        content=content,
        replace=True,
    )
