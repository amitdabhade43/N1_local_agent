"""Native NinjaOne backend for N1_local_agent's FastAPI UI (no MCP server needed).

The Foundry base URL is discovered by app.py and passed into run_native, so this
backend follows dynamic Foundry port changes just like the MCP backend.

Keeps the UI contract of app.py: returns (answer, activity) where activity is a list of
{"kind":"call","tool","arguments"} / {"kind":"result","tool","result"} items.
Reuses the spec index, tools and fast path from ninja_agent.py.
"""
import asyncio, hashlib, json, os, re, time
from dataclasses import replace as dc_replace
from agent_runtime import RuntimeEvent

import requests
import httpx
from fastapi import HTTPException
from openai import OpenAI

import ninja_agent as core
import user_auth
from generative_ui import UI_TOOL, build_ui_spec, extract_ui_evidence

try:
    MAX_STEPS = max(1, min(int(os.getenv("NINJA_AGENT_MAX_STEPS", "20")), 40))
except (TypeError, ValueError):
    MAX_STEPS = 20
_ready, _sessions, _clients = False, {}, {}
_pending_access_clarifications = {}


# Cache clients by endpoint because Foundry can receive a new port after restart.
def _requires_ninjaone_tool(content):
    """Identify requests requiring live NinjaOne evidence rather than model-only prose."""
    text = re.sub(r"\s+", " ", str(content or "").strip().casefold())
    if not text or core.GREET.match(text):
        return False
    if _is_mutation_request(text):
        return True
    words = set(re.findall(r"[a-z0-9]+", text))
    nouns = set(getattr(core, "NOUN_WORDS", set()))
    resource_mentioned = any(
        word in nouns or (word.endswith("s") and word[:-1] in nouns)
        for word in words
    )
    operation_language = bool(re.search(
        r"\b(?:how many|count|list|show|find|search|lookup|look up|get|retrieve|"
        r"details|status|created|creator|assigned|accessible|access|online|offline|"
        r"latest|newest|most recent|compare|investigate|check)\b",
        text,
    ))
    return resource_mentioned or operation_language


def _prefer_generative_ui_request(content):
    """Route read/result intents through verified structured rendering, independent of schema."""
    text = re.sub(r"\s+", " ", str(content or "").strip().casefold())
    if not text or _is_mutation_request(text):
        return False
    # Plain totals can use deterministic recipes. Counts filtered by a
    # state/health qualifier need live records and the structured evidence path.
    count_request = bool(re.search(r"\b(?:count|how many|total|number of)\b", text))
    filtered_count = count_request and bool(re.search(
        r"\b(?:offline|online|active|inactive|disabled|enabled|healthy|unhealthy|"
        r"warning|critical|overdue|unassigned|assigned|accessible|unavailable)\b",
        text,
    ))
    if count_request and not filtered_count and not re.search(
        r"\b(?:list|show|display|details?|history|audit|timeline|report)\b", text
    ):
        return False
    return filtered_count or bool(re.search(
        r"\b(?:list|show|display|get|retrieve|fetch|find|search|inspect|"
        r"details?|history|audit|timeline|status|health|"
        r"compare|summarize|report|latest|newest|most recent)\b",
        text,
    ))


def _native_tool_result_succeeded(tool_name, output):
    """Reject errors and approval envelopes before checking live-record provenance."""
    try:
        envelope = json.loads(str(output or ""))
    except (TypeError, ValueError):
        envelope = None
    if isinstance(envelope, dict) and (
        envelope.get("approval_required") is True
        or envelope.get("error")
        or envelope.get("ok") is False
    ):
        return False
    definition = core.NINJA_TOOL_REGISTRY.get(tool_name)
    if getattr(definition, "result_kind", "unknown") != "records":
        return None
    verification = core.verify_tool_result(tool_name, output)
    status = verification.get("status")
    if status in {"verified", "partial"}:
        return True
    if status in {"failed", "error", "rejected"}:
        return False
    return None


def _ui_evidence_for_tool(tool_name, output):
    """Bind UI evidence to registry-declared result provenance, not tool names."""
    definition = core.NINJA_TOOL_REGISTRY.get(tool_name)
    result_kind = getattr(definition, "result_kind", "unknown")
    return extract_ui_evidence(tool_name, output, result_kind=result_kind)


def _has_verified_read_result(activity):
    """Accept successful live-record results from any registry-declared read tool."""
    for item in activity or []:
        if item.get("kind") != "result" or item.get("success") is not True:
            continue
        definition = core.NINJA_TOOL_REGISTRY.get(item.get("tool", ""))
        if getattr(definition, "result_kind", "unknown") == "records":
            return True
    return False


def _tool_call_fingerprint(tool_name, arguments):
    """Fingerprint the semantic API operation, independent of display aliases."""
    args = arguments if isinstance(arguments, dict) else {}
    identity = tool_name
    normalized_args = dict(args)
    if tool_name == "call_api":
        operation = core.OPS.get(str(args.get("operation_id") or "")) or {}
        if operation:
            identity = (str(operation.get("method", "")).upper(), str(operation.get("path", "")))
            normalized_args.pop("operation_id", None)
    elif tool_name == "resolve_entity":
        normalized_args["kind"] = str(args.get("kind", "")).strip().casefold()
        normalized_args["name"] = str(args.get("name", "")).strip().casefold()
    encoded = json.dumps([identity, normalized_args], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _tool_operation_key(tool_name, arguments):
    """Identify an operation independent of generated labels and pagination arguments."""
    args = arguments if isinstance(arguments, dict) else {}
    if tool_name == "call_api":
        operation = core.OPS.get(str(args.get("operation_id") or "")) or {}
        if operation:
            return (
                "api",
                str(operation.get("method", "")).upper(),
                str(operation.get("path", "")),
            )
    if tool_name == "resolve_entity":
        return (
            tool_name,
            str(args.get("kind", "")).strip().casefold(),
            str(args.get("name", "")).strip().casefold(),
        )
    return (tool_name, json.dumps(args, sort_keys=True, separators=(",", ":"), default=str))


def _resume_access_clarification(session_id, reply):
    """Resume only an exact email choice from this session's pending candidates."""
    pending = _pending_access_clarifications.get(session_id)
    if not pending:
        return None
    if time.time() - float(pending.get("created_at", 0)) > 600:
        _pending_access_clarifications.pop(session_id, None)
        return None
    candidate = str(reply or "").strip().strip("<>").casefold()
    if not re.fullmatch(r"[^<>\s@]+@[^<>\s@]+\.[^<>\s@]+", candidate):
        available = ", ".join(pending.get("candidates", {}))
        return (
            "Identity choice required: reply with one exact email address from the previous "
            f"candidate list: {available}. No change was prepared."
        )
    choices = pending.get("candidates", {})
    selected = next((email for email in choices if email.casefold() == candidate), None)
    if selected is None:
        available = ", ".join(choices)
        return (
            "Identity choice required: "
            f'"{reply.strip()}" does not exactly match any candidate returned by NinjaOne. '
            f"Please choose one of these exact email addresses: {available}. "
            "No change was prepared."
        )
    device = pending.get("device")
    if not device:
        return "The original device identifier could not be recovered safely. Please submit the access request again. No change was prepared."
    _pending_access_clarifications.pop(session_id, None)
    return f"add {device} to <{selected}> for device access"


def _model_completion(client, model_id, messages, require_tool=False, tools=None, usage_callback=None):
    """Call the local OpenAI-compatible model, requiring a function call when supported."""
    kwargs = {
        "model": model_id,
        "messages": messages,
        "tools": tools if tools is not None else core.TOOLS,
        "temperature": 0,
    }
    if require_tool:
        kwargs["tool_choice"] = "required"
    try:
        response = client.chat.completions.create(**kwargs)
        if usage_callback and getattr(response, "usage", None):
            usage = response.usage
            usage_callback({
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "total_tokens": getattr(usage, "total_tokens", None),
            })
        return response.choices[0].message
    except Exception as exc:
        message = str(exc).casefold()
        unsupported = (
            ("tool_choice" in message or "tool choice" in message)
            and any(term in message for term in (
                "unsupported", "unknown", "unrecognized", "not support",
                "invalid parameter", "unexpected", "not allowed",
            ))
        )
        if not (require_tool and unsupported):
            raise
        # Some OpenAI-compatible local runtimes do not implement tool_choice=required.
        # Retry with the explicit tool-call instruction and fail closed if still no tool.
        kwargs.pop("tool_choice", None)
        response = client.chat.completions.create(**kwargs)
        if usage_callback and getattr(response, "usage", None):
            usage = response.usage
            usage_callback({
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "total_tokens": getattr(usage, "total_tokens", None),
            })
        return response.choices[0].message


def _client(base, api_key=None):
    # Cache separately by endpoint and credential identity; never log credentials.
    credential_fingerprint = hashlib.sha256((api_key or os.getenv("FOUNDRY_API_KEY", "local")).encode("utf-8")).hexdigest()[:16]
    key = (base, credential_fingerprint)
    if key not in _clients:
        client_options = {}
        gateway_base = os.getenv("LLM_GATEWAY_BASE_URL", "").strip().rstrip("/")
        gateway_base = gateway_base.removesuffix("/chat/completions").removesuffix("/models").rstrip("/")
        if gateway_base and base.rstrip("/").lower() == gateway_base.lower():
            ca_bundle = os.getenv("LLM_GATEWAY_CA_BUNDLE", "").strip()
            if ca_bundle:
                client_options["http_client"] = httpx.Client(verify=ca_bundle, timeout=120)
        _clients[key] = OpenAI(base_url=base, api_key=api_key or os.getenv("FOUNDRY_API_KEY", "local"),
                               timeout=120, max_retries=0, **client_options)
    return _clients[key]


def _is_mutation_request(content):
    """Conservatively identify user requests that ask the agent to change NinjaOne state."""
    text = re.sub(r"\s+", " ", str(content or "").strip().lower())
    if not text:
        return False
    # "give" is commonly conversational ("give me the list"), not a write
    # intent. Only treat it as a mutation when it explicitly grants access,
    # permissions, or a role. Keep the other action verbs as explicit intents.
    if re.search(r"\bgive\b.{0,60}\b(?:access|permission|permissions|role)\b", text):
        return True
    return bool(re.search(
        r"\b(?:add|assign|grant|remove|revoke|update|change|modify|edit|"
        r"enable|disable|create|delete|reset|rename|move|invite|suspend|unsuspend|"
        r"activate|deactivate|unlink|link)\b",
        text,
    ))

_DELETE_INTENT_RE = re.compile(
    r"\b(?:delete|erase|destroy|purge)\b|\bpermanently\s+remove\b|"
    r"\bremove\s+(?:the\s+)?(?:end[\s-]?user|user|technician|device|organization|contact|record)\b"
    r"(?!\s+(?:from|off|access|role|group|list)\b)",
    re.I,
)


def _is_delete_request(content):
    """Identify explicit destructive user intent; 'remove access' remains a valid non-delete change."""
    return bool(_DELETE_INTENT_RE.search(str(content or "")))


def _is_action_clarification(content):
    """Recognize a useful follow-up asking for required mutation details."""
    text = re.sub(r"\s+", " ", str(content or "").strip().lower())
    asks = re.search(
        r"\b(?:please\s+provide|provide\s+(?:the|your)|tell\s+me|"
        r"what\s+(?:is|are)|which|i\s+need|missing|required)\b",
        text,
    )
    names_field = re.search(
        r"\b(?:first[\s_-]?name|last[\s_-]?name|email(?:\s+address)?|"
        r"organization(?:\s+(?:name|id))?|phone|manager|invitation|portal\s+access)\b",
        text,
    )
    return bool(asks and names_field)


def _text(content):
    if isinstance(content, str):
        return content
    return " ".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")


def _ensure():
    global _ready
    if _ready:
        return
    if not (core.CID and core.CSECRET):
        raise RuntimeError("Set NINJA_CLIENT_ID and NINJA_CLIENT_SECRET (and NINJA_BASE_URL) in .env")
    core.OPS = core.load_ops()
    core.IDX = core.Index(core.OPS)
    _ready = True


def _ensure_script_catalog():
    """Load the local OpenAPI catalog without requiring machine-to-machine credentials."""
    if not core.OPS:
        core.OPS = core.load_ops()
    return core.OPS


_SCRIPT_LIST_REQUEST_RE = re.compile(
    r"\\b(?:list|show|display|get|fetch|retrieve|enumerate)\\b.{0,50}"
    r"\\b(?:automation\\s+|library\\s+)?scripts?\\b"
    r"|\\b(?:automation\\s+|library\\s+)?scripts?\\s+list\\b"
    r"|\\bi\\s+(?:want|need)\\s+(?:the\\s+)?(?:automation\\s+|library\\s+)?scripts?\\b"
    r"|\\bavailable\\s+(?:automation\\s+|library\\s+)?scripts?\\b",
    re.I,
)


def _try_automation_script_list(question):
    """List approved-library metadata with the current browser's technician token."""
    text = re.sub(r"\\s+", " ", str(question or "").strip())
    if not _SCRIPT_LIST_REQUEST_RE.search(text):
        return None
    if re.search(
        r"\\b(?:for|on|to|compatible with|available on)\\b|"
        r"\\b(?:run|execute|launch|invoke)\\b",
        text,
        re.I,
    ):
        return None

    if not user_auth.browser.get() or not user_auth.access_token():
        answer = (
            "To list the NinjaOne script library in chat, first sign in using "
            "the Sign in to NinjaOne button in the Run Script panel. "
            "This lookup uses your technician session; machine-to-machine credentials are not required."
        )
        return answer, [
            {"kind": "policy", "stage": "technician_sign_in_required",
             "message": "Script-library reads require the signed-in browser's technician session."}
        ]

    context_token = user_auth.user_api_context.set(True)
    try:
        _ensure_script_catalog()
        import script_batch
        scripts = script_batch.scripts()
    except Exception as exc:
        answer = (
            "I couldn't retrieve the NinjaOne automation library using the signed-in technician account "
            f"({type(exc).__name__}: {str(exc)[:240]}). Check the technician's script-library permissions and try again."
        )
        return answer, [
            {"kind": "call", "tool": "list_automation_scripts", "arguments": {"active": True}},
            {"kind": "result", "tool": "list_automation_scripts", "result": answer},
        ]
    finally:
        user_auth.user_api_context.reset(context_token)

    rows = []
    for item in scripts[:100]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "Unnamed script")
        script_id = item.get("id", "unknown")
        language = str(item.get("language") or "language not specified")
        operating_systems = item.get("os") or []
        os_label = ", ".join(str(value) for value in operating_systems) or "OS not specified"
        rows.append(f"{len(rows) + 1}. **{name}** — ID {script_id}; {language}; {os_label}")
    total = len(scripts)
    answer = (
        f"Found {total} active NinjaOne automation script(s)."
        + (" Showing the first 100:" if total > 100 else "")
        + ("\\n" + "\\n".join(rows) if rows else "\\nNo active scripts were returned.")
    )
    return answer, [
        {"kind": "call", "tool": "list_automation_scripts", "arguments": {"active": True}},
        {"kind": "result", "tool": "list_automation_scripts", "result": answer[:6000]},
    ]


_AFFIRMATIVE_REPLY_RE = re.compile(r"^(?:yes|yeah|yep|sure|approved|approve|proceed|go ahead|do it|confirm|confirmed)\s*[.!]?$", re.I)


def _pending_for_session(session_id):
    with core._pending_lock:
        return any(item.get("session_id") == session_id for item in core._pending_actions.values())


def _recover_unprepared_mutation(question, history):
    """A conversational yes may resume preparation, but can never approve a write."""
    if not _AFFIRMATIVE_REPLY_RE.fullmatch(str(question or "").strip()):
        return None
    for item in reversed(history or []):
        if item.get("role") != "user":
            continue
        previous = _text(item.get("content", ""))
        if _is_mutation_request(previous):
            return previous
    return None


def _resolve_device_access_clarification(question, history):
    """Resolve a numbered/name/email reply to a prior device-access user clarification."""
    assistant_text = next(
        (_text(item.get("content", "")) for item in reversed(history or [])
         if item.get("role") == "assistant"),
        "",
    )
    # Some stored assistant turns may carry escaped newline sequences rather
    # than actual line breaks. Normalize both forms before parsing numbered choices.
    assistant_text = assistant_text.replace("\\n", "\n")
    request_pattern = (
        r"(?:"
        r"^\s*(?:please\s+)?(?:add|grant|give|provide)\s+(?:the\s+)?"
        r"(?:device\s+)?access\s+[A-Za-z0-9][A-Za-z0-9._-]*\s+to\s+.+?[.!?]*$"
        r"|\b(?:add|grant|give|provide)\s+(?:the\s+)?(?:device\s+)?"
        r"[A-Za-z0-9][A-Za-z0-9._-]*\s+to\s+.+?\s+"
        r"(?:for\s+)?(?:the\s+)?(?:device\s+)?access(?:\s+list)?\s*$"
        r"|^\s*(?:please\s+)?(?:add|grant|give|provide)\s+"
        r"[A-Za-z0-9][A-Za-z0-9._-]*\s+"
        r"(?:system|device|computer|machine|endpoint)\s+access\s+(?:to|for)\s+.+?[.!?]*$"
        r"|^\s*(?:please\s+)?(?:add|grant|give|provide)\s+.+?\s+"
        r"(?:device\s+)?access\s+to\s+[A-Za-z0-9][A-Za-z0-9._-]*\s*[.!?]*$"
        r")"
    )
    original_request = next(
        (_text(item.get("content", "")) for item in reversed(history or [])
         if item.get("role") == "user"
         and re.search(request_pattern, _text(item.get("content", "")), re.I)),
        "",
    )

    if not assistant_text or not original_request:
        return None, None
    if "Which user should receive the device access" not in assistant_text:
        return None, None

    clarification_reply = str(question or "").strip()

    # Recover the requested device from either device-first or person-first wording.
    original_text = original_request.strip()
    request_match = re.search(
        r"^\s*(?:please\s+)?(?:add|grant|give|provide)\s+(?:the\s+)?"
        r"(?:device\s+)?access\s+(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s+to\s+.+?[.!?]*$",
        original_text, re.I,
    )
    if not request_match:
        request_match = re.search(
            r"\b(?:add|grant|give|provide)\s+(?:the\s+)?(?:device\s+)?"
            r"(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s+to\s+.+?\s+"
            r"(?:for\s+)?(?:the\s+)?(?:device\s+)?access(?:\s+list)?\s*$",
            original_text, re.I,
        )
    if not request_match:
        request_match = re.search(
            r"^\s*(?:please\s+)?(?:add|grant|give|provide)\s+"
            r"(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s+"
            r"(?:system|device|computer|machine|endpoint)\s+"
            r"access\s+(?:to|for)\s+.+?[.!?]*$",
            original_text, re.I,
        )
    if not request_match:
        request_match = re.search(
            r"^\s*(?:please\s+)?(?:add|grant|give|provide)\s+.+?\s+"
            r"(?:device\s+)?access\s+to\s+(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s*[.!?]*$",
            original_text, re.I,
        )
    if not request_match:
        return None, None
    device = request_match.group("device")

    candidates = []
    for line in assistant_text.splitlines():
        match = re.match(
            r"^\s*(\d+)\.\s+(.+?)(?:\s+<([^<>]+)>)?"
            r"(?:\s+\((?P<category>end-user|console user|technician|contact)(?: ID \d+)?\))?\s*$",
            line,
        )
        if match:
            candidates.append({
                "number": int(match.group(1)),
                "name": match.group(2).strip(),
                "email": (match.group(3) or "").strip(),
                "category": (match.group("category") or "").strip(),
            })
    if not candidates:
        return None, None

    # "PC Admin <name>" is a request to target a console-user identity, not
    # permission to substitute a same-name end-user record. The documented
    # device-access PATCH is end-user-only, so fail safely when that console
    # candidate is present.
    pc_admin = re.match(
        r"^(?:i\s+want\s+to\s+add\s+(?:it\s+)?(?:in|to)\s+)?"
        r"(?:the\s+)?pc\s+admin\s+(.+?)\s*[.!?]*$",
        clarification_reply,
        re.I,
    )
    if pc_admin:
        requested_name = pc_admin.group(1).strip().casefold()
        console_matches = [
            item for item in candidates
            if item.get("category") == "console user"
            and item["name"].casefold() == requested_name
        ]
        if len(console_matches) == 1:
            item = console_matches[0]
            identity = item["name"] + (f' <{item["email"]}>' if item["email"] else "")
            return None, (
                f'I found a matching console-user record for {identity}, but this candidate list '
                "does not establish that its role is PC Admin. The documented device-access PATCH "
                "supports end-user records only, so I will not substitute the same-name or "
                "same-email end-user record or prepare a change. I can inspect the console-user "
                "details first. No change was prepared."
            )

    # A clarification is not a lock on the conversation. Requests to inspect or
    # search for a person, change the target, or reject the candidate list should
    # return to normal Native routing instead of repeating the old choice prompt.
    if re.search(
        r"\b(?:check|show|find|search|lookup|look\s+up|details|who\s+is|"
        r"tell\s+me\s+about|i\s+want|i'd\s+like|not\s+in\s+the\s+list|"
        r"not\s+in\s+list|not\s+listed|none\s+of\s+these|another\s+user|"
        r"different\s+user|cancel|start\s+over)\b",
        clarification_reply,
        re.I,
    ):
        return None, None

    reply = str(question or "").strip().strip(" .")

    # Do not trap the whole conversation in a candidate-selection loop. Only
    # treat selection-shaped replies as attempts to choose a listed candidate.
    # Questions, greetings, cancellations, acknowledgements and new requests
    # must return to normal routing (including the original request context).
    if (
        not reply.isdigit()
        and re.search(
            r"\b(?:how|what|why|when|where|who|which|"
            r"count|number|many|total|list|search|find|check|show|details|"
            r"cancel|stop|nevermind|never\s+mind|"
            r"hi|hello|hey|thanks|thank\s+you|"
            r"no\s+change|not\s+required|not\s+needed|"
            r"start\s+over|new\s+request)\b",
            reply,
            re.I,
        )
    ):
        return None, None

    selected = []
    if reply.isdigit():
        selected = [item for item in candidates if item["number"] == int(reply)]
    else:
        folded = reply.casefold()
        selected = [
            item for item in candidates
            if folded == item["name"].casefold()
            or (item["email"] and folded == item["email"].casefold())
        ]

    if len(selected) != 1:
        choices = "\n".join(
            f'{item["number"]}. {item["name"]}'
            + (f' <{item["email"]}>' if item["email"] else "")
            + (f' ({item["category"]})' if item["category"] else "")
            for item in candidates
        )
        if selected:
            prompt = "That reply still matches more than one user. Please choose a unique option number or email address."
        else:
            prompt = "I couldn't match that reply to one listed user. Please choose a valid option number, full name, or email address."
        return None, (
            f"{prompt}\nWhich user should receive the device access for \"{device}\"?\n"
            f"{choices}\nNo change has been prepared."
        )

    user = selected[0]
    category = user.get("category")
    if category and category != "end-user":
        identity = user["name"] + (f' <{user["email"]}>' if user["email"] else "")
        return None, (
            f"The selected record {identity} is a {category}, not an end user. "
            "The documented NinjaOne device-access PATCH supports end-user records only. "
            "I will not substitute a same-name or same-email end-user record. "
            "No change was prepared."
        )
    # Older conversation histories may contain end-user candidate lists without
    # an explicit category label. Resume those selections, but let the current
    # recipe re-resolve the exact identity across every people inventory.
    target = user["name"]
    if user["email"]:
        target += f' <{user["email"]}>'
    return f"add {device} to {target} for device access", None


def _try_fast_path(session_id, content):
    """Execute only a deterministic read fast path without resolving an LLM provider."""
    core.set_active_session(session_id)
    try:
        question = _text(content)
        if _is_delete_request(question):
            refusal = (
                "I can't delete NinjaOne records or perform destructive delete actions. "
                "Delete requests are disabled by policy; no NinjaOne API operation was called."
            )
            return refusal, [{"kind": "policy", "stage": "blocked_delete",
                              "message": "Delete requests are blocked; no NinjaOne API operation was called."}]
        script_list_result = _try_automation_script_list(question)
        if script_list_result is not None:
            return script_list_result
        _ensure()
        history = _sessions.get(session_id, [])
        resumed_question, clarification = _resolve_device_access_clarification(
            question, history
        )
        if clarification:
            return clarification, [
                {"kind": "call", "tool": "clarify_device_access_user", "arguments": {"reply": question}},
                {"kind": "result", "tool": "clarify_device_access_user", "result": clarification},
            ]
        if resumed_question:
            question = resumed_question
        # Supported write recipes must run before provider/model discovery. They
        # resolve targets and call the normal spec-validated write preparation
        # path, which creates a real pending action for the UI approval card.
        write_result = core.recipe_add_device_access(question)
        if write_result:
            try:
                prepared = json.loads(write_result)
            except (TypeError, ValueError):
                prepared = {}
            if prepared.get("approval_required"):
                return (
                    f'Approval required: {prepared.get("summary", "Add the requested device access")}. '
                    "Review the exact PATCH in the approval panel and choose Approve and execute. "
                    "No change has been made yet.",
                    [
                        {"kind": "call", "tool": "call_api", "arguments": {
                            "operation_id": prepared.get("operation_id"),
                            "method": prepared.get("method"), "path": prepared.get("path"),
                            "body": prepared.get("body"),
                        }},
                        {"kind": "result", "tool": "call_api", "result": write_result[:2500]},
                        {"kind": "approval_required", "action": prepared},
                    ],
                )
            return write_result, [
                {"kind": "call", "tool": "add_device_access", "arguments": {"question": question}},
                {"kind": "result", "tool": "add_device_access", "result": str(write_result)[:2500]},
            ]
        # Structured result requests should flow through the Native tool loop so
        # verified API records reach the central Generative UI selector. Simple
        # conversational/count shortcuts can still use the deterministic fast path.
        if _prefer_generative_ui_request(question):
            return None
        try:
            answer = core.fast_path(question, history)
        except requests.RequestException:
            # A failed optional read shortcut must not prevent the model/tool route.
            return None
        if not answer:
            return None
        return answer, [
            {"kind": "call", "tool": "fast_path", "arguments": {"question": question}},
            {"kind": "result", "tool": "fast_path", "result": answer[:4000]},
        ]
    finally:
        core.clear_active_session()


def _record_fast_path_turn(session_id, content, result):
    """Persist direct answers so a later turn can clarify or refer to them."""
    if result is None:
        return
    answer, _activity = result
    history = list(_sessions.get(session_id, []))
    history.extend([
        {"role": "user", "content": _text(content)},
        {"role": "assistant", "content": str(answer)},
    ])
    _sessions[session_id] = history[-12:]


_CLARIFICATION_RE = re.compile(
    r"\bplease\s+(?:confirm\s+which|clarify)\b"
    r"|\bwhich\s+(?:user|person|record|device|organization|technician|one)\b"
    r"|\bmultiple\b.{0,160}\b(?:matches|match|records|users|devices)\b",
    re.I | re.S,
)


def _has_pending_clarification(history):
    """Recognize when the last assistant turn explicitly asked the user to disambiguate."""
    for item in reversed(history or []):
        if item.get("role") == "assistant":
            return bool(_CLARIFICATION_RE.search(_text(item.get("content", ""))))
        if item.get("role") == "user":
            break
    return False


_CLARIFICATION_GUIDANCE = (
    "\n\nCONVERSATION CLARIFICATION: Your previous answer asked the user to choose "
    "between matching NinjaOne entities. First determine whether the current message is "
    "actually selecting one of those candidates. A number, exact listed full name, or exact "
    "listed email may select a candidate. If the user names a different person, says the "
    "correct person is not listed, asks to inspect/search for a person, or changes the target, "
    "do NOT repeat the old choice prompt. Search the newly named identity in the appropriate "
    "NinjaOne people inventories and report the exact record type, ID, email and available "
    "details. Keep the original requested device/action in context when relevant, and use a valid candidate selection to finish the original request when the selected record type supports it. If it does not, explain the limitation without preparing a write. Never "
    "substitute an end-user record for a console user or technician merely because names or "
    "emails overlap. The documented device-access PATCH supports end-user records only; "
    "do not prepare a write for another record type. Do not ask the user for operation IDs "
    "or endpoint names; those are internal. If a genuinely ambiguous new lookup remains, ask one concise "
    "question that lets the user disambiguate it."
)


async def try_fast_path(session_id, content):
    """Async preflight used by app.py before potentially slow model discovery."""
    try:
        result = await asyncio.to_thread(_try_fast_path, session_id, content)
        if result is not None:
            await asyncio.to_thread(_record_fast_path_turn, session_id, content, result)
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Native NinjaOne fast path failed: {exc}")


def _execute_parallel_read_batch(tool_calls, allowed_tools, seen_fingerprints=None,
                                parent_task_id=None, request_text=""):
    """Run a batch concurrently only when every call is a distinct documented read-only GET."""
    from concurrent.futures import ThreadPoolExecutor

    if len(tool_calls or []) < 2 or "call_api" not in set(allowed_tools or ()):
        return {}
    prepared = []
    fingerprints = set()
    for tc in tool_calls:
        function = getattr(tc, "function", None)
        name = getattr(function, "name", "")
        if name != "call_api":
            return {}
        try:
            args = json.loads(getattr(function, "arguments", "") or "{}")
        except (TypeError, ValueError):
            return {}
        operation = core.OPS.get(args.get("operation_id", ""))
        if not operation or operation.get("method") != "GET" or not operation.get("read_only"):
            return {}
        fingerprint = hashlib.sha256(json.dumps(
            [name, args], sort_keys=True, default=str
        ).encode("utf-8")).hexdigest()
        if fingerprint in fingerprints or fingerprint in (seen_fingerprints or {}):
            return {}
        fingerprints.add(fingerprint)
        prepared.append((tc, name, args))

    # When the orchestrator has a real parent task and the request spans
    # multiple domains, delegate two independent GETs to bounded read-only
    # specialist workers. This uses the already-generated tool calls: no extra
    # LLM inference is introduced.
    if parent_task_id and len(prepared) == 2:
        try:
            team = [
                agent for agent in core.specialists_for_request(request_text, limit=3)
                if "call_api" in agent.allowed_tools
            ]
            selected = []
            used_names = set()
            for tc, name, args in prepared:
                operation = core.OPS.get(args.get("operation_id", "")) or {}
                path = str(operation.get("path") or "").casefold()
                preferred = (
                    "access" if "access" in path else
                    "people" if any(token in path for token in ("/user", "/users", "technician", "contact")) else
                    "policy" if "polic" in path else
                    "tickets" if any(token in path for token in ("ticket", "board")) else
                    "automation" if any(token in path for token in ("automation", "script")) else
                    "inventory" if any(token in path for token in (
                        "/device", "/organization", "/location", "/group",
                        "software", "patch", "vulnerability", "alert", "activity",
                    )) else
                    None
                )
                agent = next((item for item in team
                              if item.name not in used_names and item.name == preferred), None)
                if agent is None:
                    # Do not label a device lookup as a people specialist (or
                    # vice versa) merely to fill the fan-out slots.
                    selected = []
                    break
                # Scope even normally write-capable roles to a read-only
                # call_api capability for this already-validated GET task.
                safe_agent = dc_replace(
                    agent, read_only=True, allowed_tools=frozenset({"call_api"})
                )
                selected.append((safe_agent, tc, name, args))
                used_names.add(agent.name)
            if len(selected) == 2:
                by_agent = {
                    agent.name: (tc, name, args)
                    for agent, tc, name, args in selected
                }
                jobs = [
                    (agent, f"Execute read-only NinjaOne GET operation {args.get('operation_id', '')} "
                            f"for {operation.get('path', 'the documented endpoint')}")
                    for agent, tc, name, args in selected
                    for operation in [core.OPS.get(args.get("operation_id", "")) or {}]
                ]

                def run_read_only_specialist(agent, _prompt, _context, _approval_gate):
                    _tc, tool_name, tool_args = by_agent[agent.name]
                    return core.exec_tool(tool_name, tool_args, allowed=agent.allowed_tools)

                started = time.perf_counter()
                delegated = core.NINJA_SUBAGENTS.run_many(
                    jobs, run_read_only_specialist,
                    parent_context={"request": str(request_text)[:500],
                                    "tool_names": [name for _tc, name, _args in prepared]},
                    parent_task_id=parent_task_id, depth=0, timeout=60.0,
                )
                elapsed = (time.perf_counter() - started) * 1000
                per_call = elapsed / max(1, len(delegated))
                results = {}
                for (agent, tc, _name, _args), item in zip(selected, delegated):
                    if item.get("status") == "completed":
                        results[tc.id] = (item.get("result"), per_call)
                    else:
                        results[tc.id] = (
                            core.err(item.get("error") or f"{agent.name} specialist failed."),
                            per_call,
                        )
                return results
        except Exception as exc:
            # A failed delegation setup must not silently run a second copy of a
            # request. Return explicit per-call failures for the orchestrator.
            elapsed = 0.0
            return {
                tc.id: (core.err(f"Bounded specialist execution failed: {type(exc).__name__}: {exc}"), elapsed)
                for tc, _name, _args in prepared
            }

    started = time.perf_counter()
    results = {}
    # Keep the initial limit deliberately small for the local Foundry/API host.
    with ThreadPoolExecutor(max_workers=min(2, len(prepared))) as pool:
        futures = {
            tc.id: pool.submit(core.exec_tool, name, args, allowed=allowed_tools)
            for tc, name, args in prepared
        }
        for tc, _name, _args in prepared:
            results[tc.id] = futures[tc.id].result()
    elapsed = time.perf_counter() - started
    per_call = elapsed * 1000 / max(1, len(prepared))
    return {tool_id: (result, per_call) for tool_id, result in results.items()}


def _run_inner(session_id, model_id, content, base, progress=None, api_key=None,
              fast_path_checked=False, parent_task_id=None):
    def emit(message, stage='working'):
        if progress:
            progress({'stage': stage, 'message': message})

    activity = []

    def record_activity(event):
        activity.append(event)
        if progress:
            public_event = {key: value for key, value in event.items() if not key.startswith("_")}
            kind = event.get("kind", "activity")
            tool = event.get("tool") or ""
            labels = {
                "execution_plan": "Execution plan prepared",
                "call": f"Calling {tool}" if tool else "Calling NinjaOne operation",
                "result": f"Received result from {tool}" if tool else "Received operation result",
                "verification": f"Verified result from {tool}" if tool else "Verification completed",
                "metric": f"Timing recorded for {event.get('stage', 'operation')}",
                "approval_required": "Approval request prepared; no change executed",
                "policy": "Policy check",
                "clarification": "Clarification required",
            }
            progress({
                "stage": "activity",
                "message": labels.get(kind, "Execution activity"),
                "activity_event": public_event,
            })

    q = _text(content)
    hist = _sessions.get(session_id, [])[-6:]
    resumed_access = _resume_access_clarification(session_id, q)
    if resumed_access and resumed_access.startswith("Identity choice required:"):
        _sessions[session_id] = (hist + [
            {"role": "user", "content": q},
            {"role": "assistant", "content": resumed_access},
        ])[-12:]
        return resumed_access, [{"kind": "clarification", "stage": "identity_not_matched",
                                 "message": "The supplied email did not exactly match a stored NinjaOne candidate; no write was prepared."}]
    if resumed_access:
        q = resumed_access
    emit("Checking whether this question can be answered directly.", "understanding")
    if _is_delete_request(q):
        refusal = (
            "I can't delete NinjaOne records or perform destructive delete actions. "
            "Delete requests are disabled by policy. I can still help with supported "
            "non-delete changes, such as updating a record or revoking access, when the "
            "API provides a safe operation and you approve the exact request."
        )
        _sessions[session_id] = (hist + [
            {"role": "user", "content": q},
            {"role": "assistant", "content": refusal},
        ])[-12:]
        return refusal, [{"kind": "policy", "stage": "blocked_delete",
                          "message": "Delete requests are blocked; no NinjaOne API operation was called."}]
    if (
        re.search(
            r"\b(?:create|register|invite)\b.{0,50}\bend[\s-]?users?\b|"
            r"\badd\s+(?:a\s+|an\s+|new\s+)?end[\s-]?users?\b",
            q,
            re.I,
        )
        and not re.search(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", q, re.I)
    ):
        clarification = (
            "Absolutely—I can help create the end user in NinjaOne. "
            "Please provide the **first name, last name, and email address** (these are required). "
            "You can also include the organization name or ID, phone number, whether to enable "
            "full portal access, and whether to send an invitation. "
            "I’ll validate the details and show you the exact API request for approval; "
            "nothing will be created until you approve it."
        )
        _sessions[session_id] = (hist + [
            {"role": "user", "content": q},
            {"role": "assistant", "content": clarification},
        ])[-12:]
        return clarification, [{"kind": "clarification", "stage": "missing_required_fields",
                                "message": "Requested first name, last name and email before preparing the create-end-user request."}]
    _ensure()
    # A typed "yes"/"approved" is never an approval action. If the previous
    # mutation turn only produced prose and no pending action exists, resume
    # preparation from that original request so the UI can receive a real card.
    if _AFFIRMATIVE_REPLY_RE.fullmatch(q.strip()):
        if _pending_for_session(session_id):
            return (
                "There is already a pending NinjaOne approval request. Please use its "
                "Approve and execute or Reject button; a chat reply cannot approve it.",
                [],
            )
        recovered = _recover_unprepared_mutation(q, hist)
        if recovered:
            q = recovered
            emit("Resuming the previous change request to create its approval card.", "understanding")
    execution_plan = core.build_execution_plan(q, hist)
    plan_event = {"kind": "execution_plan", "plan": execution_plan}
    record_activity(plan_event)
    emit(
        f'Plan: {execution_plan["intent"]} via {execution_plan["route"]}; '
        f'{len(execution_plan["candidate_operations"])} specification candidate(s) ranked.',
        "planning",
    )
    # Device-access grants are routed deterministically so the model cannot stall
    # while narrating a plan. The recipe only prepares a UI approval request.
    if re.search(r"\b(?:device access|accessible devices?|grant .{1,60} access|add .{1,60} access)\b", q, re.I):
        emit("Resolving the requested person and device against NinjaOne inventory.", "resolution")
    else:
        emit("Checking supported direct workflows.", "routing")
    write_result = core.recipe_add_device_access(q)
    if write_result:
        if "Multiple NinjaOne people records matched" in str(write_result):
            candidates = list(dict.fromkeys(re.findall(
                r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", str(write_result), re.I
            )))
            device_match = re.search(
                r"\bdevice\s+access\s+([A-Za-z0-9][A-Za-z0-9._-]*)", q, re.I
            ) or re.search(
                r"\baccess\s+([A-Za-z0-9][A-Za-z0-9._-]*)\s+to\b", q, re.I
            )
            if candidates and device_match:
                _pending_access_clarifications[session_id] = {
                    "original_request": q,
                    "device": device_match.group(1),
                    "candidates": {email: True for email in candidates},
                    "specialists": ["people", "access", "inventory"],
                    "created_at": time.time(),
                }
                _sessions[session_id] = (hist + [
                    {"role": "user", "content": q},
                    {"role": "assistant", "content": str(write_result)},
                ])[-12:]
        try:
            prepared = json.loads(write_result)
        except (TypeError, ValueError):
            prepared = {}
        if prepared.get("approval_required"):
            emit("Resolved the end user and device; preparing the approval request.", "tool")
            record_activity({"kind": "call", "tool": "call_api", "arguments": {
                "operation_id": prepared.get("operation_id"),
                "method": prepared.get("method"), "path": prepared.get("path"),
                "body": prepared.get("body"),
            }})
            record_activity({"kind": "result", "tool": "call_api", "result": write_result[:2500]})
            record_activity({"kind": "approval_required", "action": prepared})
            emit("The PATCH is prepared and waiting for your approval; it has not been executed.", "approval")
            return (
                f'Approval required: {prepared.get("summary", "Add the requested device access")}. '
                "Review the exact PATCH in the approval panel and choose Approve and execute. "
                "No change has been made yet.",
                activity,
            )
        record_activity({"kind": "call", "tool": "add_device_access", "arguments": {"question": q}})
        record_activity({"kind": "result", "tool": "add_device_access", "result": write_result[:2500]})
        return write_result, activity

    fp = None if fast_path_checked else core.fast_path(q, hist)  # preflight already checked when routed by app.py
    if fp:
        emit("Direct answer prepared; no model or API call was needed.", "complete")
        record_activity({"kind": "call", "tool": "fast_path", "arguments": {"question": q}})
        return fp, activity

    clarification_guidance = _CLARIFICATION_GUIDANCE if _has_pending_clarification(hist) else ""
    if resumed_access:
        clarification_guidance += (
            "\n\nACCESS REQUEST CONTINUATION: This turn resumes an exact candidate selected "
            "from the previous identity clarification. Preserve the original People, Access "
            "and Inventory context; re-verify the exact email, end-user type and device record "
            "before preparing the approval-only change."
        )
    specialist = core.specialist_for_request(q)
    system = (core.SYSTEM + core.specialist_instructions(q) + core.candidates(q)
              + clarification_guidance
              + "\n\nGenerative UI policy: After successful read-only NinjaOne API results, "
                "you may call render_ninja_ui once when a structured component materially improves "
                "the answer. Choose only an approved component. Never include records in its arguments; "
                "the server binds verified API evidence. Never call it for mutations, approval requests, "
                "schema-only results, or without successful live API evidence. It is presentation-only. "
              + ("\n/no_think" if core.NO_THINK else ""))
    msgs = [{"role": "system", "content": system}] + hist + [{"role": "user", "content": content}]
    answer = "I couldn't finish within the step limit. Try a more specific question."
    max_steps = min(MAX_STEPS, max(1, int(specialist.max_iterations)))
    try:
        max_seconds = max(15.0, min(float(os.getenv("NINJA_AGENT_MAX_SECONDS", "180")), 600.0))
    except (TypeError, ValueError):
        max_seconds = 180.0
    run_started = time.monotonic()
    tool_fingerprints = {}
    failed_operations = set()
    called = nudged = False
    repeat_blocked = False
    steps_text = 0
    for step in range(max_steps):
        if time.monotonic() - run_started >= max_seconds:
            answer = "I reached the configured execution time budget before the request was fully verified. The results collected so far are shown in the execution activity; please narrow the request or retry."
            emit("Execution time budget reached; stopping safely.", "timeout")
            break
        emit(f'Analyzing the request (step {step + 1} of {max_steps}).', 'model')
        inference_started = time.perf_counter()
        require_tool = bool(nudged and not called and _requires_ninjaone_tool(q))
        m = _model_completion(
            _client(base, api_key), model_id, msgs, require_tool=require_tool,
            tools=[*core.TOOLS, UI_TOOL],
            usage_callback=lambda usage: record_activity({"kind": "metric", "stage": "llm_usage", **usage}),
        )
        record_activity({"kind": "metric", "stage": "llm_inference",
                         "elapsed_ms": round((time.perf_counter() - inference_started) * 1000, 1)})
        if not m.tool_calls:
            tc = core.text_call(m.content)
            if tc and steps_text < 3:
                steps_text += 1
                called = True
                emit(f'Calling NinjaOne operation: {tc[0]}', 'tool')
                tool_started = time.perf_counter()
                record_activity({"kind": "call", "tool": tc[0], "arguments": tc[1]})
                fingerprint = _tool_call_fingerprint(tc[0], tc[1])
                operation_key = _tool_operation_key(tc[0], tc[1])
                tool_fingerprints[fingerprint] = tool_fingerprints.get(fingerprint, 0) + 1
                if operation_key in failed_operations or tool_fingerprints[fingerprint] > 1:
                    repeat_blocked = True
                    out = core.err("Repeated or previously failed operation blocked by loop protection. Retry in a new request after checking the operation and its arguments.")
                    record_activity({"kind": "policy", "stage": "loop_guard",
                                     "message": f"Blocked repeated/failed operation {tc[0]}."})
                else:
                    out = core.exec_tool(tc[0], tc[1], allowed=specialist.allowed_tools)
                emit(f'Received a response from {tc[0]}.', 'result')
                result_event = {"kind": "result", "tool": tc[0], "result": out[:2500]}
                result_ok = _native_tool_result_succeeded(tc[0], out)
                if result_ok is False:
                    failed_operations.add(operation_key)
                if result_ok is True:
                    ui_evidence = _ui_evidence_for_tool(tc[0], out)
                    if ui_evidence:
                        result_event["_ui_evidence"] = ui_evidence
                if result_ok is not None:
                    result_event["success"] = result_ok
                    result_event["verification"] = core.verify_tool_result(tc[0], out)
                    if isinstance(result_event.get("_ui_evidence"), dict):
                        result_event["_ui_evidence"]["verification_status"] = result_event["verification"].get("status")
                    record_activity({"kind": "verification", "tool": tc[0], **result_event["verification"]})
                record_activity(result_event)
                record_activity({"kind": "metric", "stage": "ninjaone_tool",
                                 "tool": tc[0], "elapsed_ms": round((time.perf_counter() - tool_started) * 1000, 1)})
                try:
                    prepared = json.loads(out)
                    if prepared.get("approval_required"):
                        record_activity({"kind": "approval_required", "action": prepared})
                except (ValueError, AttributeError):
                    pass
                msgs += [{"role": "assistant", "content": m.content},
                         {"role": "user", "content": core.text_call_followup(tc[0], out)}]
                if repeat_blocked:
                    answer = f"Stopped after the model repeated the same operation ({tc[0]}). No further duplicate API calls were made. The last operation result is shown in the execution activity."
                    break
                continue
            txt = core.clean(m.content)
            tool_intent = bool(re.search(
                r"\b(?:i(?:\s+will|\x27ll)|going\s+to)\s+(?:call|use|invoke)\b|\b(?:retrieve|fetch|look\s+up)\s+(?:the\s+)?(?:list|records|data)\b",
                txt,
                re.I,
            ))
            question_words = set(re.findall(r"[a-z]+", q.lower()))
            lookup_intent = not called and any(
                word in core.NOUN_WORDS or (word.endswith("s") and word[:-1] in core.NOUN_WORDS)
                for word in question_words
            )
            # A state-changing request is not complete until the API layer has
            # returned an approval_required action. Never let a prose-only plan
            # masquerade as a prepared write, even after read/resolve tool calls.
            has_approval_action = any(item.get("kind") == "approval_required" for item in activity)
            mutation_without_approval = (
                _is_mutation_request(q)
                and not has_approval_action
                and not _is_action_clarification(txt)
            )
            bad = tool_intent or mutation_without_approval or (
                not called
                and not _is_action_clarification(txt)
                and bool(core.PLAN.search(txt) or core.BADCALL.search(txt) or lookup_intent)
            )
            if bad and not nudged:
                nudged = True
                msgs += [{"role": "assistant", "content": txt}, {"role": "user", "content": core.NUDGE}]
                continue
            answer = core.FALLBACK if bad else (txt or "The model returned no text response.")
            break
        called = True
        msgs.append(m.model_dump(exclude_none=True))
        # The presentation-only tool must not disable the existing bounded
        # parallel GET optimization. Run NinjaOne reads first, then bind UI to them.
        ninja_tool_calls = [tc for tc in m.tool_calls if tc.function.name != "render_ninja_ui"]
        parallel_read_results = _execute_parallel_read_batch(
            ninja_tool_calls, specialist.allowed_tools, tool_fingerprints,
            parent_task_id=parent_task_id, request_text=q,
        )
        if parallel_read_results:
            emit(
                f"Running {len(parallel_read_results)} independent read-only NinjaOne calls concurrently (maximum 2).",
                "tool",
            )
            record_activity({
                "kind": "parallel_batch",
                "mode": "read_only_get",
                "concurrency_limit": 2,
                "tools": [tc.function.name for tc in m.tool_calls],
            })
        ui_rendered = False
        ordered_tool_calls = sorted(
            m.tool_calls, key=lambda tc: 1 if tc.function.name == "render_ninja_ui" else 0
        )
        for tc in ordered_tool_calls:
            tool_name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
                if not isinstance(args, dict):
                    args = {}
            except (TypeError, ValueError):
                args = {}

            if tool_name == "render_ninja_ui":
                evidence = [
                    item["_ui_evidence"] for item in activity
                    if item.get("kind") == "result" and item.get("success") is True
                    and isinstance(item.get("_ui_evidence"), dict)
                ]
                component = None if _is_mutation_request(q) else build_ui_spec(args, evidence)
                if component:
                    record_activity({"kind": "generative_ui", "component": component})
                    tool_output = json.dumps({
                        "ok": True, "component": component["component"],
                        "record_count": component["metrics"]["records"],
                    })
                    evidence_label = "partially verified" if component.get("completeness") == "partial" else "verified"
                    answer = core.clean(m.content) or (
                        f"Displayed {component['metrics']['records']} {evidence_label} NinjaOne records "
                        f"in the {component['component'].replace('_', ' ')} component."
                    )
                    msgs.append({"role": "tool", "tool_call_id": tc.id, "content": tool_output})
                    ui_rendered = True
                    break
                tool_output = json.dumps({
                    "ok": False,
                    "error": "No eligible verified read-only API evidence is available for a UI component. "
                             "Do not invent records; continue with a text answer.",
                })
                msgs.append({"role": "tool", "tool_call_id": tc.id, "content": tool_output})
                continue

            emit(f"Calling NinjaOne operation: {tool_name}", "tool")
            tool_started = time.perf_counter()
            record_activity({"kind": "call", "tool": tool_name, "arguments": args})
            fingerprint = _tool_call_fingerprint(tc.function.name, args)
            operation_key = _tool_operation_key(tc.function.name, args)
            tool_fingerprints[fingerprint] = tool_fingerprints.get(fingerprint, 0) + 1
            if operation_key in failed_operations or tool_fingerprints[fingerprint] > 1:
                repeat_blocked = True
                out = core.err("Repeated or previously failed operation blocked by loop protection. Retry in a new request after checking the operation and its arguments.")
                record_activity({"kind": "policy", "stage": "loop_guard",
                                 "message": f"Blocked repeated/failed operation {tc.function.name}."})
            elif tc.id in parallel_read_results:
                out, parallel_elapsed_ms = parallel_read_results[tc.id]
                tool_started = time.perf_counter() - (parallel_elapsed_ms / 1000)
            else:
                out = core.exec_tool(
                    tc.function.name, args, allowed=specialist.allowed_tools
                )
            emit(f"Received a response from {tc.function.name}.", "result")
            result_event = {"kind": "result", "tool": tc.function.name, "result": out[:2500]}
            result_ok = _native_tool_result_succeeded(tc.function.name, out)
            if result_ok is False:
                failed_operations.add(operation_key)
            if result_ok is True:
                ui_evidence = _ui_evidence_for_tool(tc.function.name, out)
                if ui_evidence:
                    result_event["_ui_evidence"] = ui_evidence
            if result_ok is not None:
                result_event["success"] = result_ok
                result_event["verification"] = core.verify_tool_result(tc.function.name, out)
                if isinstance(result_event.get("_ui_evidence"), dict):
                    result_event["_ui_evidence"]["verification_status"] = result_event["verification"].get("status")
                record_activity({"kind": "verification", "tool": tc.function.name, **result_event["verification"]})
            record_activity(result_event)
            record_activity({"kind": "metric", "stage": "ninjaone_tool",
                             "tool": tc.function.name, "elapsed_ms": round((time.perf_counter() - tool_started) * 1000, 1)})
            try:
                prepared = json.loads(out)
                if prepared.get("approval_required"):
                    record_activity({"kind": "approval_required", "action": prepared})
            except (ValueError, AttributeError):
                pass
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": out})
        if ui_rendered:
            break
        if repeat_blocked:
            answer = f"Stopped after the model repeated the same operation ({tool_name}). No further duplicate API calls were made. The last operation result is shown in the execution activity."
            break
    # Deterministic fallback: every run reaches the result-to-UI decision engine.
    # Rich components are emitted only when verified read-only records exist;
    # approvals, mutations, and ordinary conversational replies keep their own UI.
    has_ui_component = any(item.get("kind") == "generative_ui" for item in activity)
    ui_evidence = [
        item["_ui_evidence"] for item in activity
        if item.get("kind") == "result" and item.get("success") is True
        and isinstance(item.get("_ui_evidence"), dict)
    ]
    has_approval_request = any(item.get("kind") == "approval_required" for item in activity)
    from generative_ui import choose_ui_presentation
    presentation = choose_ui_presentation(q, ui_evidence)
    if (
        presentation
        and not has_ui_component
        and not has_approval_request
        and not _is_mutation_request(q)
    ):
        component = build_ui_spec(presentation, ui_evidence)
        if component:
            record_activity({"kind": "generative_ui", "component": component})
            if not answer or answer.startswith("I couldn't finish within the step limit"):
                answer = f"Displayed {component['metrics']['records']} verified NinjaOne records."
    # Private evidence is used only to bind the generative component. It is not
    # returned in ordinary activity payloads or exposed as a second data channel.
    for item in activity:
        item.pop("_ui_evidence", None)
    approval_events = [item for item in activity if item.get("kind") == "approval_required"]
    verified_read_result = _has_verified_read_result(activity)
    if (
        _requires_ninjaone_tool(q)
        and not _is_mutation_request(q)
        and not verified_read_result
        and not _is_action_clarification(answer)
    ):
        answer = (
            "I could not complete a verified live NinjaOne lookup for this request. "
            "The specification or endpoint discovery alone is not tenant data, so I won't guess. "
            "Please rephrase the target or request the relevant record details."
        )
    if (
        _is_mutation_request(q)
        and not approval_events
        and not _is_action_clarification(answer)
    ):
        answer = (
            "I could not prepare this NinjaOne change yet. No write was executed. "
            "I can help complete it: please provide any missing required details, or "
            "tell me the target record and the exact change you want."
        )
    if approval_events:
        action = approval_events[-1].get("action", {})
        answer = (
            f"Prepared {action.get('method', 'write')} {action.get('path', '')}. "
            "It has NOT been executed. Review the exact request in the approval panel and "
            "choose Approve and execute or Reject."
        )
    _sessions[session_id] = (hist + [{"role": "user", "content": q},
                                     {"role": "assistant", "content": answer}])[-12:]
    return answer, activity

def _run(session_id, model_id, content, base, progress=None, api_key=None, fast_path_checked=False):
    core.set_active_session(session_id)
    task = core.NINJA_TASKS.create(
        "orchestrator", _text(content), metadata={"backend": "native", "model": model_id}
    )
    core.NINJA_TASKS.start(task.task_id)

    def forward_event(event):
        if not progress:
            return
        tracked = core.NINJA_TASKS.get(event.task_id)
        # Forward root events and true child-task events. The AG-UI adapter turns
        # only child task lifecycle events into SUBAGENT_* protocol events.
        if event.task_id == task.task_id or (
            tracked is not None and tracked.parent_task_id == task.task_id
        ):
            progress(event.to_dict())

    unsubscribe = core.NINJA_EVENT_BUS.subscribe(forward_event)

    def publish(payload):
        payload = dict(payload or {})
        stage = str(payload.pop("stage", "working"))
        message = str(payload.pop("message", "Agent update"))
        core.NINJA_EVENT_BUS.publish(RuntimeEvent(
            "progress", task.task_id, stage=stage, message=message, data=payload
        ))

    try:
        publish({"stage": "task_start", "message": "Agent task started"})
        result = _run_inner(
            session_id, model_id, content, base, publish, api_key, fast_path_checked,
            parent_task_id=task.task_id,
        )
        core.NINJA_TASKS.complete(task.task_id, {
            "answer": result[0] if isinstance(result, tuple) else str(result)
        })
        publish({"stage": "task_complete", "message": "Agent task completed"})
        return result
    except Exception as exc:
        core.NINJA_TASKS.fail(task.task_id, str(exc))
        publish({"stage": "task_failed", "message": "Agent task failed safely"})
        raise
    finally:
        unsubscribe()
        core.clear_active_session()


async def run_native(session_id, model_id, content, base_url, progress=None, api_key=None, fast_path_checked=False):
    try:
        return await asyncio.to_thread(_run, session_id, model_id, content, base_url, progress, api_key, fast_path_checked)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Native NinjaOne agent failed: {exc}")


def record_action_result(session_id, result):
    """Keep approved/rejected API outcomes available to the next chat turn."""
    history = _sessions.get(session_id, [])
    history.append({
        "role": "assistant",
        "content": "NinjaOne API approval outcome: " + json.dumps(result, default=str)[:3000],
    })
    _sessions[session_id] = history[-12:]


def clear_session(session_id):
    _sessions.pop(session_id, None)
    _pending_access_clarifications.pop(session_id, None)
    core.clear_pending_session(session_id)
