"""One-approval library script runs across many devices, built on the per-device guards."""
import json, secrets, threading, time
import ninja_agent as core
import user_auth

MAX_DEVICES = 25
RUN_AS_LABELS = {
    "system": "System",
    "loggedonuser": "Current Logged on User",
    "sr_local_administrator": "Preferred Windows Local Admin",
    "sr_domain_administrator": "Preferred Windows Domain Admin",
    "sr_mac_script": "System",
    "sr_linux_script": "System",
}
_batches, _lock = {}, threading.Lock()


def _documented_run_as_for_device(device):
    """Return the documented built-in Run As identifiers appropriate for this OS."""
    operating_system = str(device.get("os") or "").upper()
    if "WINDOWS" in operating_system:
        return [
            ("system", "System"),
            ("loggedonuser", "Current Logged on User"),
            ("SR_LOCAL_ADMINISTRATOR", "Preferred Windows Local Admin"),
            ("SR_DOMAIN_ADMINISTRATOR", "Preferred Windows Domain Admin"),
        ]
    if "LINUX" in operating_system:
        return [("SR_LINUX_SCRIPT", "System")]
    if any(value in operating_system for value in ("MAC", "DARWIN", "APPLE")):
        return [("SR_MAC_SCRIPT", "System")]
    return [("system", "System")]


def scripts():
    return [{"id": s.get("id"), "name": s.get("name"), "language": s.get("language"), "os": list(s.get("operatingSystems") or []),
             "variables": [v for v in (s.get("scriptVariables") or []) if isinstance(v, dict)]}
            for s in core._automation_script_rows() if s.get("active") is True]


def _resolve(ref):
    """Accept a device ID or an exact system name."""
    ref = str(ref).strip()
    if ref.isdigit():
        row = core.http_get(f"/v2/device/{ref}", {})
        row = row.get("data", row) if isinstance(row, dict) else {}
        rows = [row] if str(row.get("id")) == ref else []
    else:
        found = json.loads(core.t_resolve({"kind": "device", "name": ref}))
        rows = [r for r in found.get("matches", [])
                if str(r.get("systemName") or r.get("name", "")).casefold() == ref.casefold()]
    if len(rows) != 1:
        raise ValueError(f"'{ref}' matched {len(rows)} devices. Use an exact system name or device ID.")
    return {"id": int(rows[0]["id"]), "name": rows[0].get("systemName") or rows[0].get("name") or ref,
            "os": rows[0].get("nodeClass") or ""}


def devices(refs):
    refs = [r for r in (str(x).strip() for x in refs) if r]
    if not 1 <= len(refs) <= MAX_DEVICES:
        raise ValueError(f"Enter 1 to {MAX_DEVICES} devices.")
    return list({d["id"]: d for d in map(_resolve, refs)}.values())


def options(script_id, refs):
    try:
        script_id = int(script_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("script_id must be a positive NinjaOne library script ID.") from exc
    if script_id <= 0:
        raise ValueError("script_id must be a positive NinjaOne library script ID.")

    # The device scripting-options response already tells us whether this script
    # is compatible. Do not re-fetch the full automation library just to populate
    # this menu; the prepare/approval path independently rechecks active status.
    found = devices(refs)
    blocked, role_map = [], {}
    for device in found:
        data = core._device_script_options(device["id"])
        script_available = any(
            isinstance(x, dict) and x.get("type") == "SCRIPT"
            and str(x.get("id")) == str(script_id)
            for x in data.get("scripts") or []
        )
        if not script_available:
            blocked.append(device["name"])
        creds = data.get("credentials") or {}
        api_options = {
            str(role): str(role)
            for role in creds.get("roles") or []
            if role not in (None, "")
        }
        api_options.update({
            str(item["id"]): str(item.get("name") or item["id"])
            for item in creds.get("credentials") or []
            if isinstance(item, dict) and item.get("id") is not None
        })
        have = dict(api_options)
        documented_options = set()
        if script_available:
            for identifier, label in _documented_run_as_for_device(device):
                existing = next(
                    (key for key in have if key.casefold() == identifier.casefold()),
                    None,
                )
                if existing is not None and existing != identifier:
                    have.pop(existing)
                have[identifier] = label
                documented_options.add(identifier.casefold())
        api_option_ids = {key.casefold() for key in api_options}
        for key, label in have.items():
            display_name = RUN_AS_LABELS.get(key.casefold(), label)
            entry = role_map.setdefault(key, {
                "id": key,
                "name": display_name,
                "available_on": [],
                "reported_by_ninjaone": False,
                "documented_builtin": False,
            })
            entry["reported_by_ninjaone"] |= key.casefold() in api_option_ids
            entry["documented_builtin"] |= key.casefold() in documented_options
            if device["name"] not in entry["available_on"]:
                entry["available_on"].append(device["name"])
    return {"devices": found, "incompatible": blocked,
            "run_as": list(role_map.values())}


def prepare(session_id, script_id, refs, parameters, run_as):
    """All or nothing: if any device fails validation, no approval is left pending."""
    found, ready, errors = devices(refs), [], []
    previous = getattr(core._active_session, "value", None)
    core._active_session.value = session_id
    try:
        for device in found:
            args = {"device_id": device["id"], "script_id": int(script_id), "parameters": parameters}
            if run_as:
                args["run_as"] = run_as
            out = json.loads(core.t_run_library_script(args))
            if out.get("approval_required"):
                ready.append(dict(device, action_id=out["action_id"]))
            else:
                detail = out.get("details")
                errors.append(f"{device['name']}: " + ("; ".join(map(str, detail)) if detail else str(out.get("error"))))
    finally:
        core._active_session.value = previous
    if errors:
        for item in ready:
            core.reject_pending_action(item["action_id"], session_id)
        raise ValueError(" | ".join(errors))
    batch_id = secrets.token_urlsafe(16)
    name = core._script_by_id(script_id).get("name")
    with _lock:
        _batches[batch_id] = {"session_id": session_id, "script": name, "items": ready}
    return {"batch_id": batch_id, "script": name,
            "devices": [{"id": d["id"], "name": d["name"]} for d in ready]}


def decide(batch_id, session_id, approve):
    with _lock:
        batch = _batches.get(batch_id)
        if not batch or batch["session_id"] != session_id:
            raise ValueError("Approval request not found or already used.")
        scope_name = "NINJA_USER_SCOPE" if user_auth.user_api_context.get() else "NINJA_SCOPE"
        scope_value = user_auth._config().get("scope", "") if user_auth.user_api_context.get() else core.SCOPE
        if approve and "management" not in str(scope_value).lower().replace(",", " ").split():
            raise ValueError(f"{scope_name} needs 'management'. The request is still pending.")
        if approve and not user_auth.signed_in():
            raise ValueError("Sign in to NinjaOne, then approve again. The request is still pending.")
        _batches.pop(batch_id)
    results = []
    for item in batch["items"]:
        if approve:
            out = core.execute_pending_action(item["action_id"], session_id)
            results.append({"name": item["name"], "id": item["id"], "ok": bool(out.get("ok")),
                            "error": str(out.get("error") or "")[:160]})
        else:
            core.reject_pending_action(item["action_id"], session_id)
    return {"results": results}


def result(device_id, script_name, since):
    out = json.loads(core.t_verify_library_script_execution(
        {"device_id": device_id, "script_name": script_name}))
    latest = out.get("latest_activity") or {}
    # Never report an older run as the result of this one.
    if float(latest.get("activityTime") or 0) < since - 60:
        return {"result": "WAITING", "output": ""}
    return {"result": latest.get("activityResult") or latest.get("statusCode") or "UNKNOWN",
            "output": str(latest.get("message") or "")[:1000]}
