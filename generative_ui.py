"""Safe, evidence-backed Generative UI contracts for the NinjaOne agent.

The model may choose a presentation component, but it cannot supply records,
HTML, JavaScript, URLs, or executable frontend code. Rows are extracted only
from successful NinjaOne read-tool responses and sensitive credential fields
are removed before the payload reaches the browser.
"""
from __future__ import annotations

import json
import re
from typing import Any

UI_COMPONENTS = frozenset({
    "device_table",
    "health_dashboard",
    "activity_timeline",
    "patch_status",
    "user_access_matrix",
    "generic_table",
    "device_detail",
    "relationship_graph",
    "investigation_report",
    "operation_result",
})

SENSITIVE_KEYS = frozenset({
    "password", "passwd", "secret", "token", "accesstoken", "refreshtoken",
    "authorization", "clientsecret", "apikey", "privatekey", "credential",
    "credentials", "cookie", "set-cookie",
})

UI_TOOL = {
    "type": "function",
    "function": {
        "name": "render_ninja_ui",
        "description": (
            "Presentation-only tool. After successful read-only NinjaOne API results, "
            "choose an approved UI component to display those results. This tool does "
            "not call NinjaOne or execute changes. The server supplies the actual verified "
            "records; never invent or include record data in the arguments. Do not use "
            "for write requests, approval cards, schema-only results, or when a normal "
            "text answer is clearer."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "component": {"type": "string", "enum": sorted(UI_COMPONENTS)},
                "title": {"type": "string", "maxLength": 120},
                "description": {"type": "string", "maxLength": 240},
                "columns": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
            },
            "required": ["component", "title"],
            "additionalProperties": False,
        },
    },
}


def _is_sensitive(key: Any) -> bool:
    folded = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    return folded in SENSITIVE_KEYS or any(
        marker in folded for marker in ("password", "secret", "token", "credential", "authorization")
    )


def _clean_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, str):
            return value[:500]
        return value
    return None


def _find_rows(value: Any, depth: int = 0) -> list[dict[str, Any]]:
    if depth > 5:
        return []
    if isinstance(value, list):
        rows = [item for item in value if isinstance(item, dict)]
        if rows:
            return rows
        for item in value[:10]:
            found = _find_rows(item, depth + 1)
            if found:
                return found
    if isinstance(value, dict):
        for key in ("rows", "data", "items", "results", "records", "matches",
                    "devices", "activities", "users", "patches"):
            if key in value:
                found = _find_rows(value[key], depth + 1)
                if found:
                    return found
        for key, item in value.items():
            if not _is_sensitive(key) and isinstance(item, (dict, list)):
                found = _find_rows(item, depth + 1)
                if found:
                    return found
    return []


def extract_ui_evidence(tool_name: str, raw_result: str) -> dict[str, Any] | None:
    """Extract bounded display rows from a verified read-tool response."""
    if tool_name not in {"call_api", "resolve_entity"}:
        return None
    try:
        payload = json.loads(raw_result)
    except (TypeError, ValueError):
        return None
    rows = _find_rows(payload)
    cleaned: list[dict[str, Any]] = []
    for row in rows[:50]:
        item: dict[str, Any] = {}
        for key, value in list(row.items())[:40]:
            if _is_sensitive(key):
                continue
            scalar = _clean_scalar(value)
            if scalar is not None:
                item[str(key)[:80]] = scalar
        if item:
            cleaned.append(item)
    if not cleaned:
        return None
    return {"source_tool": tool_name, "records": cleaned}



def choose_ui_presentation(question: str, evidence: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Choose a safe presentation deterministically from the request and verified evidence."""
    if not isinstance(evidence, list) or not evidence:
        return None
    records = [
        row for item in evidence if isinstance(item, dict)
        for row in (item.get("records") if isinstance(item.get("records"), list) else [])
        if isinstance(row, dict)
    ][:50]
    if not records:
        return None

    text = re.sub(r"\s+", " ", str(question or "").casefold())
    keys = {str(key).casefold() for row in records for key in row}
    if any(term in text for term in ("activity", "audit", "history", "deleted", "timeline")):
        component = "activity_timeline"
    elif any(term in text for term in ("patch", "update compliance", "patch status")) or "patchstatus" in keys:
        component = "patch_status"
    elif any(term in text for term in ("health", "online", "offline", "device status")):
        component = "health_dashboard" if keys.intersection({"status", "health", "overallstatus", "devicehealth", "state"}) else "device_table"
    elif "access" in text and any(term in text for term in ("user access", "access matrix", "permissions matrix")):
        component = "user_access_matrix"
    elif any(term in text for term in ("device", "computer", "endpoint", "workstation")) or keys.intersection({"systemname", "dnsname", "devicename"}):
        component = "device_detail" if len(records) == 1 and any(term in text for term in ("detail", "details", "information", "info")) else "device_table"
    elif len(records) == 1 and any(term in text for term in ("detail", "details", "information", "info")):
        component = "device_detail"
    else:
        component = "generic_table"

    title = "NinjaOne results"
    if any(term in text for term in ("device", "computer", "endpoint")):
        title = "Device results"
    elif any(term in text for term in ("user", "person")):
        title = "User results"
    elif any(term in text for term in ("activity", "audit", "history", "deleted")):
        title = "Activity and audit results"
    elif "ticket" in text:
        title = "Ticket results"

    preferred_columns = {
        "device_table": ("id", "deviceId", "systemName", "displayName", "dnsName", "status", "organizationName"),
        "activity_timeline": ("activityTime", "timestamp", "activityType", "type", "message", "userName", "actor"),
        "user_access_matrix": ("id", "name", "email", "accessibleDeviceIds", "assignedDeviceIds"),
        "patch_status": ("id", "systemName", "status", "patchStatus", "missingPatches"),
    }.get(component, ())
    available = {str(key) for row in records for key in row}
    columns = [key for key in preferred_columns if key in available][:8]
    if not columns:
        columns = list(dict.fromkeys(str(key) for row in records for key in row))[:6]
    return {
        "component": component,
        "title": title,
        "description": "Automatically selected from the request and verified NinjaOne data.",
        "columns": columns,
    }

def build_ui_spec(arguments: dict[str, Any], evidence: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Validate model intent and bind it to server-collected verified evidence."""
    component = str(arguments.get("component", "")).strip()
    if component not in UI_COMPONENTS or not evidence:
        return None
    records: list[dict[str, Any]] = []
    sources: list[str] = []
    for item in evidence:
        if not isinstance(item, dict):
            continue
        source = item.get("source_tool")
        if source and source not in sources:
            sources.append(str(source))
        rows = item.get("records")
        if isinstance(rows, list):
            records.extend(row for row in rows if isinstance(row, dict))
    records = records[:50]
    if not records:
        return None
    available = []
    for row in records:
        for key in row:
            if key not in available:
                available.append(key)
    requested = arguments.get("columns")
    columns = [str(key) for key in requested if str(key) in available][:8] if isinstance(requested, list) else []
    if not columns:
        columns = available[:6]
    title = str(arguments.get("title", "NinjaOne results")).strip()[:120] or "NinjaOne results"
    description = str(arguments.get("description", "")).strip()[:240]
    # Metrics are derived from the verified rows, never from model-supplied values.
    status_key = next((key for key in available if key.casefold() in {
        "status", "health", "overallstatus", "devicehealth", "state"
    }), None)
    partial = any(item.get("verification_status") == "partial" for item in evidence if isinstance(item, dict))
    metrics = {"records": len(records)}
    if status_key:
        counts: dict[str, int] = {}
        for row in records:
            value = str(row.get(status_key, "Unknown"))[:60]
            counts[value] = counts.get(value, 0) + 1
        metrics["status_counts"] = counts
    # Minimize browser payloads: only fields explicitly selected by the model
    # and confirmed to exist in server-collected evidence are sent to the client.
    display_records = [{key: row.get(key) for key in columns if key in row} for row in records]
    return {
        "schema": "ninjaone.ui.v1",
        "component": component,
        "title": title,
        "description": description,
        "columns": columns,
        "records": display_records,
        "metrics": metrics,
        "sources": sources,
        "evidence_backed": True,
        "completeness": "partial" if partial else "verified",
    }
