#!/usr/bin/env python3
"""NinjaOne API agent driven by the bundled OpenAPI specification.

GET and spec-confirmed read-only POST queries execute directly. State-changing
POST/PUT/PATCH requests are schema-validated and prepared for explicit UI approval.
DELETE and explicit delete actions are blocked.
The local model selects operations; the OpenAPI catalog validates their contracts.
"""
import ast, difflib, json, math, os, re, sys, time, threading, secrets, tempfile
from collections import Counter
from urllib.parse import quote

import requests
import user_auth
from openai import OpenAI
from agent_runtime import AgentDefinition, AgentRegistry, EventBus, RuntimeEvent, SkillRegistry, SubagentManager, TaskRegistry, ToolDefinition, ToolRegistry
from ninja_openapi import (build_operations, describe_operation, operation_document, validate_payload, is_delete_operation, operation_field_entries, build_field_catalog, compare_spec_documents, schema_field_entries, expand_refs)

SPEC_URL = os.getenv("NINJA_SPEC_URL", "https://app.ninjarmm.com/apidocs/NinjaRMM-API-v2.json")
BASE = os.getenv("NINJA_BASE_URL", "https://eu.ninjarmm.com").rstrip("/")  # use your region host
CID, CSECRET = os.getenv("NINJA_CLIENT_ID", ""), os.getenv("NINJA_CLIENT_SECRET", "")
SCOPE = os.getenv("NINJA_SCOPE", "monitoring")
TOKEN_URL = os.getenv("NINJA_TOKEN_URL", "").strip()
LLM_URL = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:14b")
NO_THINK = os.getenv("NO_THINK", "0") == "1"  # set 1 for Qwen3 to skip thinking (faster)
MAX_STEPS, MAX_ROWS, MAX_CHARS, TTL = 6, 25, 6000, 60
NINJA_SYSTEM_RUN_AS = "system"
NINJA_BUILTIN_RUN_AS = frozenset({
    NINJA_SYSTEM_RUN_AS,
    "loggedonuser",
    "SR_LOCAL_ADMINISTRATOR",
    "SR_DOMAIN_ADMINISTRATOR",
    "SR_MAC_SCRIPT",
    "SR_LINUX_SCRIPT",
})

OPS, IDX, SPEC_DATA, FIELD_INDEX, FIELD_SEARCH_INDEX = {}, None, {}, [], []
SCHEMA_SOURCES, SCHEMA_INDEX, SPEC_SOURCE_REPORT = {}, {}, {}
_tok, _cache = {"v": None, "exp": 0.0}, {}
_pending_actions, _pending_lock = {}, threading.Lock()
_active_session = threading.local()


# ---------------------------------------------------------------- spec index
def deref(spec, x):
    for _ in range(10):
        if not (isinstance(x, dict) and "$ref" in x):
            break
        node = spec
        for k in x["$ref"].lstrip("#/").split("/"):
            node = node.get(k, {}) if isinstance(node, dict) else {}
        x = node
    return x


def _spec_counts(spec):
    paths = spec.get("paths") or {}
    methods = {"get", "post", "put", "patch", "delete"}
    operation_count = sum(
        1 for item in paths.values() if isinstance(item, dict)
        for method, value in item.items()
        if method.lower() in methods and isinstance(value, dict)
    )
    schemas = spec.get("components", {}).get("schemas") or {}
    return {
        "operations": operation_count,
        "paths": len(paths),
        "schemas": len(schemas),
    }


def _validate_spec_document(spec, previous=None):
    if not isinstance(spec, dict) or not str(spec.get("openapi", "")).startswith("3."):
        raise ValueError("Downloaded NinjaOne specification is not a valid OpenAPI 3.x document.")
    counts = _spec_counts(spec)
    if counts["operations"] < 100 or counts["schemas"] < 100:
        raise ValueError(
            "Downloaded NinjaOne specification looks incomplete: "
            f'{counts["operations"]} operations, {counts["schemas"]} schemas.'
        )
    if previous:
        old = _spec_counts(previous)
        if counts["operations"] < old["operations"] or counts["schemas"] < old["schemas"]:
            raise ValueError(
                "Refusing to replace the bundled NinjaOne specification with a smaller catalog. "
                f'Current={old}; downloaded={counts}. Review the upstream change manually.'
            )
    return counts


def _prepare_field_search_index(fields):
    """Pre-tokenize schema metadata once so field lookup stays fast during chat."""
    prepared = []
    for field in fields:
        haystack = " ".join(str(field.get(key, "")) for key in (
            "name", "path", "description", "schema_name", "operation_id",
            "operation_path", "location", "enum", "schema_source",
        ))
        prepared.append((
            field,
            " ".join(toks(haystack)),
            set(toks(haystack)),
            " ".join(toks(field.get("name", ""))),
        ))
    return prepared


def load_ops():
    """Load the bundled OpenAPI document and build the complete safe operation catalog."""
    global SPEC_DATA, FIELD_INDEX, FIELD_SEARCH_INDEX, SCHEMA_SOURCES, SCHEMA_INDEX, SPEC_SOURCE_REPORT
    root = os.path.dirname(os.path.abspath(__file__))
    cache = os.path.join(root, "ninja_spec.json")
    yaml_cache = os.path.join(root, "ninjaOne-API-core-resources.yaml")
    refresh_spec = os.getenv("NINJA_SPEC_REFRESH", "0").strip().lower() in {"1", "true", "yes"}
    previous = None
    if os.path.exists(cache):
        with open(cache, "r", encoding="utf-8") as handle:
            previous = json.load(handle)
    if previous is not None and not refresh_spec:
        spec = previous
        _validate_spec_document(spec)
    else:
        response = requests.get(SPEC_URL, timeout=60)
        response.raise_for_status()
        spec = response.json()
        _validate_spec_document(spec, previous)
        fd, temporary_path = tempfile.mkstemp(
            prefix="ninja_spec.", suffix=".tmp", dir=os.path.dirname(cache)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(spec, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, cache)
        except Exception:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass
            raise
    SPEC_DATA = spec
    operations = build_operations(spec)

    # The JSON document remains authoritative for executable operations and
    # request validation. YAML enriches schema/field discovery only.
    supplemental_specs = []
    yaml_spec = None
    if os.path.isfile(yaml_cache):
        try:
            import yaml
            with open(yaml_cache, "r", encoding="utf-8") as handle:
                yaml_spec = yaml.safe_load(handle)
            if not isinstance(yaml_spec, dict) or not str(yaml_spec.get("openapi", "")).startswith("3."):
                raise ValueError("Supplemental YAML is not a valid OpenAPI 3.x document.")
            supplemental_specs.append(("yaml", yaml_spec))
        except Exception as exc:
            raise RuntimeError(
                f"Could not load supplemental NinjaOne YAML schema catalog ({yaml_cache}): "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    SCHEMA_SOURCES = {"json": spec}
    if yaml_spec is not None:
        SCHEMA_SOURCES["yaml"] = yaml_spec
    SPEC_SOURCE_REPORT = {
        "primary": "ninja_spec.json",
        "supplemental": "ninjaOne-API-core-resources.yaml" if yaml_spec is not None else None,
        "comparison": compare_spec_documents(spec, yaml_spec) if yaml_spec is not None else None,
    }
    SCHEMA_INDEX = {}
    for source_name, document in SCHEMA_SOURCES.items():
        for schema_name, schema in (document.get("components", {}).get("schemas") or {}).items():
            SCHEMA_INDEX[(source_name, schema_name)] = expand_refs(schema, document)

    FIELD_INDEX = build_field_catalog(spec, operations, supplemental_specs=supplemental_specs)
    FIELD_SEARCH_INDEX = _prepare_field_search_index(FIELD_INDEX)
    return operations


SYN = {
    "count": "list", "many": "list", "total": "list", "number": "list",
    "machine": "device", "computer": "device", "endpoint": "device", "laptop": "device",
    "server": "device", "workstation": "device", "asset": "device",
    "client": "organization", "customer": "organization", "org": "organization",
    "company": "organization", "tenant": "organization",
    "tech": "technician", "admin": "technician", "employee": "user",
    "enduser": "end user", "staff": "user", "person": "user",
    "restart": "reboot", "reboot": "restart", "shutdown": "reboot",
    "patching": "patch", "virus": "antivirus", "malware": "antivirus",
    "threat": "antivirus",
    "case": "ticket", "tickets": "ticket", "invoice": "billing",
    "automation": "script", "run": "execute script",
    "powershell": "script", "pwsh": "script", "ps1": "script",
    "bash": "shell script", "sh": "shell script", "library": "automation script",
    "execute": "run", "launch": "run", "invoke": "run",
}


def toks(s):
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    return [t[:-1] if len(t) > 3 and t.endswith("s") else t for t in re.findall(r"[a-z0-9]+", s.lower())]


class Index:
    def __init__(self, ops):
        self.ops = ops
        self.docs = {i: set(toks(operation_document(o))) for i, o in ops.items()}
        df = Counter(t for d in self.docs.values() for t in d)
        n = max(len(self.docs), 1)
        self.idf = {t: math.log(1 + n / c) for t, c in df.items()}

    def search_scored(self, q, k=5):
        """Return ranked (score, operation) pairs for confidence-aware spec routing."""
        qt = set()
        for token in toks(q):
            qt.add(token)
            qt.update(toks(SYN.get(token, "")))
        detail = bool(qt & {"detail", "id", "specific"})
        out = []
        for operation_id, operation in self.ops.items():
            if is_delete_operation(
                operation["method"], operation["path"], operation["id"],
                operation.get("summary", "")
            ):
                continue
            segments = set(toks(operation["path"])) - {"v2", "list"}
            score = sum(self.idf.get(token, 0) for token in qt if token in self.docs[operation_id])
            score += sum(1.5 for token in qt if token in segments)
            score -= 0.15 * operation["path"].count("/") + (
                0.5 if "{" in operation["path"] and not detail else 0
            )
            # Intent-aware boosts resolve common near-duplicate API operations.
            query_text = str(q or "").casefold()
            operation_id = str(operation_id)
            if re.search(r"\b(?:run|execute|launch|invoke)\b.*\b(?:script|automation)\b", query_text):
                score += {
                    "runScriptOnDevice": 6.0,
                    "requestScriptingOptions": 3.5,
                    "getAutomationScripts": 2.5,
                }.get(operation_id, 0.0)
            elif re.search(r"\b(?:find|search|list|show)\b.*\b(?:script|automation)\b", query_text):
                score += 5.0 if operation_id == "getAutomationScripts" else 0.0
            if re.search(r"\b(?:available|compatible|options)\b.*\b(?:script|device)\b", query_text):
                score += 5.0 if operation_id == "requestScriptingOptions" else 0.0
            if score > 0:
                out.append((score, operation))
        out.sort(key=lambda item: (-item[0], item[1].get("id", "")))
        return out[:max(1, int(k))]

    def search(self, q, k=5):
        return [operation for _score, operation in self.search_scored(q, k)]
def describe(o):
    def compact_schema_fields(schema, limit=10):
        if not isinstance(schema, dict):
            return []
        properties = schema.get("properties") or {}
        return [
            f"{name}{'*' if name in (schema.get('required') or []) else ''}"
            + (f": {str(prop.get('description', '')).strip()[:90]}" if prop.get("description") else "")
            for name, prop in list(properties.items())[:limit]
            if isinstance(prop, dict)
        ]

    params = []
    for parameter in o.get("params", []):
        label = f'{parameter["name"]}({parameter["in"]}{",req" if parameter["required"] else ""})'
        schema = parameter.get("schema") or {}
        if schema.get("enum"):
            label += f' enum={schema["enum"][:8]}'
        if parameter.get("description"):
            label += f' - {str(parameter["description"]).strip()[:100]}'
        params.append(label)
    body = o.get("request_body") or {}
    body_hint = ""
    if body:
        schema = body.get("schema") or {}
        required = schema.get("required", []) if isinstance(schema, dict) else []
        body_fields = compact_schema_fields(schema)
        body_hint = (
            f' | body: {body.get("media_type") or "unknown"}'
            f'; required={required}; fields={body_fields}'
        )
    response_fields = []
    for response in (o.get("responses") or {}).values():
        if not isinstance(response, dict):
            continue
        schema = ((response.get("content") or {}).get("application/json") or {}).get("schema") or {}
        response_fields = compact_schema_fields(schema)
        if response_fields:
            break
    response_hint = f' | response fields: {response_fields}' if response_fields else ""
    description = str(o.get("description") or "").strip()
    description_hint = f' | {description[:220]}' if description else ""
    access = "read-only" if o.get("read_only") else "approval-gated write"
    deprecated = " | DEPRECATED" if o.get("deprecated") else ""
    return (
        f'{o["id"]}: {o["method"]} {o["path"]} - {o["summary"]} [{access}{deprecated}]'
        f' | params: {"; ".join(params) or "none"}{body_hint}{response_hint}{description_hint}'
    )


# ---------------------------------------------------------------- HTTP
def token():
    if _tok["v"] and time.time() < _tok["exp"] - 30:
        return _tok["v"]
    token_url = TOKEN_URL or f"{BASE}/oauth/token"
    r = requests.post(token_url, timeout=30, data={
        "grant_type": "client_credentials", "client_id": CID,
        "client_secret": CSECRET, "scope": SCOPE})
    # Keep compatibility with older regional tenants that still expose the
    # legacy token route. The current Public API client-credentials flow uses /oauth/token.
    if r.status_code in {404, 405} and not TOKEN_URL:
        r = requests.post(f"{BASE}/ws/oauth/token", timeout=30, data={
            "grant_type": "client_credentials", "client_id": CID,
            "client_secret": CSECRET, "scope": SCOPE})
    r.raise_for_status()
    j = r.json()
    _tok.update(v=j["access_token"], exp=time.time() + j.get("expires_in", 3600))
    return _tok["v"]


def _serialize_query(query):
    """Serialize JSON tool arguments into HTTP query values consistently."""
    result = {}
    for key, value in (query or {}).items():
        if isinstance(value, bool):
            result[key] = "true" if value else "false"
        elif isinstance(value, list):
            result[key] = [
                ("true" if item else "false") if isinstance(item, bool) else item
                for item in value
            ]
        else:
            result[key] = value
    return result


def http_request(method, path, query=None, body=None, media_type="application/json",
                 extra_headers=None, approved=False, read_only=False):
    """Execute a validated request; state-changing methods require a consumed approval."""
    method = method.upper()
    if method == "DELETE" or re.search(r"(^|[/_-])delete($|[/_-])", path.lower()):
        raise ValueError("Delete execution is disabled by policy.")
    if method not in {"GET", "POST", "PUT", "PATCH"}:
        raise ValueError(f"Unsupported HTTP method: {method}")
    if method in {"POST", "PUT", "PATCH"} and not (approved or read_only):
        raise ValueError("State-changing API requests must pass through explicit user approval.")

    query = query or {}
    script_panel_call = bool(user_auth.user_api_context.get())
    user_call = script_panel_call or bool(user_auth.USER_PATHS.match(path))
    bearer = user_auth.access_token() if user_call else None
    if script_panel_call and not bearer:
        raise ValueError("Sign in to NinjaOne first: the Run Script panel uses your technician session.")
    if user_call and method == "POST" and not bearer:
        raise ValueError("Sign in to NinjaOne first: running scripts needs a technician sign-in.")

    key = (method, path, json.dumps(query, sort_keys=True), json.dumps(body, sort_keys=True, default=str),
           json.dumps(extra_headers or {}, sort_keys=True),
           user_auth.browser.get() if user_call else "")
    hit = _cache.get(key) if method == "GET" else None
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    headers = {"Authorization": "Bearer " + (bearer or token()), "Accept": "application/json"}
    for name, value in (extra_headers or {}).items():
        if name.lower() in {"authorization", "cookie", "host", "content-length"}:
            raise ValueError(f"Header '{name}' cannot be overridden.")
        headers[name] = str(value)
    kwargs = {"params": _serialize_query(query), "timeout": 90, "headers": headers}
    if method != "GET" and body is not None:
        if media_type == "application/json":
            kwargs["json"] = body
            headers["Content-Type"] = "application/json"
        elif media_type == "application/x-www-form-urlencoded":
            kwargs["data"] = body
        else:
            raise ValueError(
                f"Request media type '{media_type}' is not supported by the JSON agent interface. "
                "This operation needs a file or multipart payload."
            )

    for attempt in (0, 1):
        response = requests.request(method, BASE + path, **kwargs)
        if response.status_code == 401 and attempt == 0:
            if bearer:
                fresh = user_auth.access_token(force=True)
                if not fresh:
                    break
            else:
                _tok["v"] = None
                fresh = token()
            kwargs["headers"]["Authorization"] = "Bearer " + fresh
            continue
        break
    response.raise_for_status()
    if not response.content:
        data = {"ok": True, "status_code": response.status_code}
    else:
        try:
            data = response.json()
        except ValueError:
            data = {"status_code": response.status_code, "text": response.text[:4000]}

    if method == "GET":
        _cache[key] = (time.time(), data)
    else:
        _cache.clear()
    return data


def http_get(path, query=None, extra_headers=None):
    return http_request("GET", path, query, extra_headers=extra_headers)



def unwrap(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("results", "data", "items", "content", "records", "tickets", "activities"):
            if isinstance(data.get(k), list):
                return data[k]
        return [data]
    return []


class FetchRows(list):
    def __init__(self, values=(), complete=True, note=""):
        super().__init__(values)
        self.complete = complete
        self.note = note


def _response_list_field(op):
    preferred = ("results", "data", "items", "records", "activities", "tickets")
    for response in (op.get("responses") or {}).values():
        if not isinstance(response, dict):
            continue
        schema = ((response.get("content") or {}).get("application/json") or {}).get("schema") or {}
        properties = schema.get("properties") or {}
        arrays = [name for name, prop in properties.items()
                  if isinstance(prop, dict) and prop.get("type") == "array"]
        for name in preferred:
            if name in arrays:
                return name
        if len(arrays) == 1:
            return arrays[0]
    return None


def _extract_rows(op, response):
    if isinstance(response, list):
        return response
    field = _response_list_field(op)
    if field and isinstance(response, dict) and isinstance(response.get(field), list):
        return response[field]
    return unwrap(response)


def _opaque_cursor_spec(op):
    params = {p["name"]: p for p in op.get("params", [])}
    after = params.get("after") or {}
    after_schema = after.get("schema") or {}
    if after_schema.get("type") != "string" or "nextCursor" not in after.get("description", "") + after_schema.get("description", ""):
        return None
    for response in (op.get("responses") or {}).values():
        if not isinstance(response, dict):
            continue
        schema = ((response.get("content") or {}).get("application/json") or {}).get("schema") or {}
        properties = schema.get("properties") or {}
        page_info = (properties.get("pageInfo") or {}).get("properties") or {}
        if "nextCursor" not in page_info:
            continue
        list_fields = [name for name, prop in properties.items()
                       if isinstance(prop, dict) and prop.get("type") == "array"]
        if list_fields:
            return list_fields[0]
    return None


def _has_unhandled_pagination(op):
    params = {p["name"]: p for p in op.get("params", [])}
    if "pageSize" not in params:
        return False
    cursor_names = {"after", "olderThan", "newerThan", "before"}
    return bool(cursor_names.intersection(params)) and not (
        params.get("after", {}).get("schema", {}).get("type") == "integer"
        and "pageSize" in params
    ) and not _opaque_cursor_spec(op)


def fetch(op, path, query, extra_headers=None):
    """Fetch all pages only when request and response schemas define a safe cursor."""
    params = {p["name"]: p for p in op.get("params", [])}
    after_schema = params.get("after", {}).get("schema", {})
    if "after" in params and "pageSize" in params and after_schema.get("type") == "integer":
        q, rows, last = dict(query), [], None
        q.setdefault("pageSize", 1000)
        for _ in range(200):
            page = _extract_rows(op, http_get(path, dict(q), extra_headers))
            if not page:
                break
            rows += page
            nxt = page[-1].get("id") if isinstance(page[-1], dict) else None
            if nxt is None:
                raise RuntimeError("NinjaOne returned a paginated result without an id cursor; refusing an incomplete total.")
            if nxt == last:
                raise RuntimeError("NinjaOne pagination cursor did not advance; refusing an incomplete total.")
            last, q["after"] = nxt, nxt
        else:
            raise RuntimeError("NinjaOne pagination exceeded 200 pages; refusing to report a possibly incomplete total.")
        return FetchRows(rows)

    list_field = _opaque_cursor_spec(op)
    if list_field:
        q, rows = dict(query), []
        page_schema = params.get("pageSize", {}).get("schema", {})
        q.setdefault("pageSize", page_schema.get("default") or 100)
        cursor = q.get("after")
        for _ in range(200):
            result = http_get(path, dict(q), extra_headers)
            if not isinstance(result, dict) or not isinstance(result.get(list_field), list):
                return FetchRows(unwrap(result), complete=False,
                                 note="The response did not match the documented cursor-paginated schema.")
            page = result[list_field]
            if not page:
                break
            rows.extend(page)
            page_info = result.get("pageInfo") or {}
            next_cursor = page_info.get("nextCursor")
            has_more = page_info.get("hasMore")
            if has_more is False:
                break
            if not next_cursor:
                if has_more is True or len(page) >= int(q["pageSize"]):
                    raise RuntimeError("NinjaOne reported more pages but did not provide nextCursor.")
                break
            if next_cursor == cursor:
                raise RuntimeError("NinjaOne opaque pagination cursor did not advance.")
            cursor = next_cursor
            q["after"] = cursor
        else:
            raise RuntimeError("NinjaOne cursor pagination exceeded 200 pages; refusing an incomplete total.")
        return FetchRows(rows)

    rows = _extract_rows(op, http_get(path, query, extra_headers))
    if _has_unhandled_pagination(op):
        return FetchRows(
            rows,
            complete=False,
            note="This endpoint exposes paging parameters, but the published response schema does not define a safe automatic cursor. The result is the returned page only.",
        )
    return FetchRows(rows)



def op_by_path(path):
    return next((o for o in OPS.values() if o["method"] == "GET" and o["path"] == path), None)


# ---------------------------------------------------------------- shaping
_SENSITIVE_FIELD_RE = re.compile(
    r"(?:password|passwd|secret|token|credential|private.?key|authorization|api.?key|access.?key)",
    re.I,
)


def slim(value, field_name=""):
    """Preserve every documented response field while redacting credential-like values."""
    if _SENSITIVE_FIELD_RE.search(str(field_name or "")):
        return "[redacted]"
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if _SENSITIVE_FIELD_RE.search(str(key)):
                result[key] = "[redacted]"
                continue
            if isinstance(item, list):
                result[key + "_count"] = len(item)
                result[key] = [slim(child, key) for child in item]
            else:
                if isinstance(item, dict) and item.get("name") not in (None, ""):
                    result[key + "_name"] = str(item["name"])
                result[key] = slim(item, key)
        return result
    if isinstance(value, list):
        return [slim(item, field_name) for item in value]
    return value


def _partial_note(rows):
    """Return a user-facing warning when an API result is not known to be complete."""
    if getattr(rows, "complete", True) is False:
        detail = getattr(rows, "note", "") or "The API returned only a partial result."
        return f" Partial data only: {detail}"
    return ""


def _field_value(record, field_path):
    """Read a top-level or dotted nested field path without guessing aliases."""
    value = record
    for part in str(field_path).split("."):
        if isinstance(value, list) and part == "[]":
            continue
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list):
            try:
                value = value[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return value


def shape(rows, where=None, contains=None, group_by=None, fields=None, count_only=False, limit=MAX_ROWS):
    if where:
        rows = [r for r in rows if isinstance(r, dict) and
                all(str(_field_value(r, k)).lower() == str(v).lower() for k, v in where.items())]
    if contains:
        c = str(contains).lower()
        rows = [r for r in rows if c in json.dumps(r).lower()]
    out = {"total": len(rows)}
    if count_only:
        return out
    if group_by:
        def g(r):
            v = _field_value(r, group_by) if isinstance(r, dict) else None
            return str(v.get("name") if isinstance(v, dict) else v)
        out["groups"] = dict(Counter(g(r) for r in rows).most_common(30))
        return out
    limit = min(int(limit or MAX_ROWS), 100)
    out["rows"] = [
        ({field: _field_value(r, field) for field in fields} if fields and isinstance(r, dict) else slim(r))
        for r in rows[:limit]
    ]
    if len(rows) > limit:
        out["truncated"] = f"showing {limit} of {len(rows)}; narrow with where/contains/fields"
    return out


# ---------------------------------------------------------------- tools
def err(msg):
    return json.dumps({"error": msg})


def t_search(a):
    query = str(a.get("query", "")).strip()
    if not query:
        return err("Provide a NinjaOne API capability or resource to search.")
    hits = IDX.search(query, max(1, min(12, int(a.get("limit", 8)))))
    return "\n".join(describe(o) for o in hits) or err("No matching API operation. Try the resource name, action, or common synonym.")


def _automation_operation(operation_id):
    operation = OPS.get(operation_id)
    if not operation:
        return None
    return operation


def _automation_script_rows():
    operation = _automation_operation("getAutomationScripts")
    if not operation or operation.get("method") != "GET":
        raise RuntimeError("The official OpenAPI catalog does not contain the automation script catalog GET operation.")
    # Script eligibility is security-sensitive: bypass the short GET cache.
    _cache.clear()
    return fetch(operation, operation["path"], {})


def _device_script_options(device_id, language=None):
    operation = _automation_operation("requestScriptingOptions")
    if not operation or operation.get("method") != "GET":
        raise RuntimeError("The official OpenAPI catalog does not contain device scripting options.")
    path = operation["path"].replace("{id}", quote(str(device_id), safe=""))
    # Do not apply the optional language filter here. We need the complete device
    # response, especially credentials.roles, independently of script language.
    _cache.clear()
    result = http_get(path, {})
    if isinstance(result, dict) and isinstance(result.get("data"), dict):
        result = result["data"]
    if not isinstance(result, dict):
        raise RuntimeError("NinjaOne returned an unexpected device scripting-options response.")
    return result


def _script_by_id(script_id):
    matches = [
        row for row in _automation_script_rows()
        if isinstance(row, dict) and str(row.get("id")) == str(script_id)
    ]
    if len(matches) != 1:
        raise ValueError("The script ID must match exactly one entry in the NinjaOne automation library.")
    script = matches[0]
    if script.get("active") is not True:
        raise ValueError("Only active scripts from the NinjaOne automation library can be executed.")
    return script


def _validate_library_script_parameters(script, parameters, options, run_as):
    if not isinstance(parameters, dict):
        return None, ["Parameters must be supplied as a name/value object; arbitrary script text is not accepted."]
    declared = {str(name).casefold(): str(name) for name in (script.get("scriptParameters") or [])}
    variables = script.get("scriptVariables") or []
    for variable in variables:
        if not isinstance(variable, dict):
            continue
        for key in (variable.get("id"), variable.get("name")):
            if key:
                declared.setdefault(str(key).casefold(), str(key))
    supplied = {}
    errors = []
    for key, value in parameters.items():
        canonical = declared.get(str(key).casefold())
        if not canonical:
            errors.append(f"Unknown script parameter '{key}'. Only parameters declared by the library script are accepted.")
            continue
        if isinstance(value, (dict, list)) or value is None:
            errors.append(f"Parameter '{key}' must have a scalar value.")
            continue
        rendered = str(value)
        if not re.fullmatch(r"[A-Za-z0-9._:/@+-]*", rendered):
            errors.append(
                f"Parameter '{key}' contains characters that cannot be safely encoded in NinjaOne's documented name=value parameter format. "
                "Use a single-token value; values with spaces or shell metacharacters are not supported."
            )
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", canonical):
            errors.append(f"Library parameter name '{canonical}' cannot be safely encoded.")
            continue
        supplied[canonical] = rendered

    for variable in variables:
        if not isinstance(variable, dict) or variable.get("required") is not True:
            continue
        if variable.get("defaultValue") not in (None, ""):
            continue
        names = [str(x) for x in (variable.get("id"), variable.get("name")) if x]
        if names and not any(name in supplied for name in names):
            errors.append(f"Required script variable '{names[0]}' has no supplied value or default.")

    parameter_string = " ".join(f"{key}={value}" for key, value in supplied.items())

    if run_as:
        credentials = options.get("credentials") or {}
        allowed_run_as = {str(value) for value in (credentials.get("roles") or [])}
        allowed_run_as.update(NINJA_BUILTIN_RUN_AS)
        allowed_run_as.update(
            str(item.get("id")) for item in (credentials.get("credentials") or [])
            if isinstance(item, dict) and item.get("id") is not None
        )
        if str(run_as) not in allowed_run_as:
            errors.append("run_as must exactly match a role or credential identifier returned by this device's scripting options.")
    return parameter_string, errors


def _automation_metadata_matches(value, expected):
    """Match a filter against scalar, list, or named metadata without inventing categories."""
    if expected in (None, ""):
        return True
    wanted = str(expected).strip().casefold()
    if isinstance(value, dict):
        candidates = [value.get(key) for key in ("name", "value", "displayName", "id") if value.get(key) is not None]
    elif isinstance(value, (list, tuple, set)):
        candidates = list(value)
    else:
        candidates = [value]
    return any(wanted == str(candidate).strip().casefold() for candidate in candidates if candidate is not None)


def t_list_automation_scripts(a):
    try:
        operation = _automation_operation("getAutomationScripts")
        if not operation:
            return err("The automation script catalog is unavailable in the loaded OpenAPI specification.")

        # Fetch the catalog once and filter against fields actually returned by NinjaOne.
        # The AutomationScript response has no category field.
        rows = _automation_script_rows()
        catalog_complete = getattr(rows, "complete", True)
        catalog_note = getattr(rows, "note", "")
        needle = str(a.get("query", "")).strip().casefold()
        if needle:
            rows = [
                row for row in rows if isinstance(row, dict) and needle in " ".join(
                    str(row.get(key, "")) for key in (
                        "name", "description", "language", "architecture", "operatingSystems",
                    )
                ).casefold()
            ]
        if a.get("language"):
            rows = [row for row in rows if isinstance(row, dict) and _automation_metadata_matches(row.get("language"), a["language"])]
        if a.get("operating_system"):
            rows = [row for row in rows if isinstance(row, dict) and _automation_metadata_matches(row.get("operatingSystems"), a["operating_system"])]
        if a.get("architecture"):
            rows = [row for row in rows if isinstance(row, dict) and _automation_metadata_matches(row.get("architecture"), a["architecture"])]
        if a.get("active") is not None:
            rows = [row for row in rows if isinstance(row, dict) and row.get("active") is a["active"]]

        output = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = {key: row.get(key) for key in (
                "id", "name", "categoryName", "category", "categories", "categoryId",
                "description", "active", "language", "architecture",
                "operatingSystems", "scriptParameters", "createdOn",
            ) if key in row}
            item["scriptVariables"] = [
                {key: variable.get(key) for key in (
                    "id", "name", "description", "type", "source", "required", "valueList",
                ) if key in variable}
                for variable in (row.get("scriptVariables") or []) if isinstance(variable, dict)
            ]
            output.append(item)

        limit = max(1, min(100, int(a.get("limit", 100))))
        return json.dumps({
            "total": len(output),
            "returned": min(len(output), limit),
            "scripts": output[:limit],
            "truncated": len(output) > limit,
            "catalog_complete": catalog_complete,
            "catalog_note": catalog_note or None,
            "note": (
                "Library discovery only. Results use NinjaOne response metadata "
                "(ID, name, description, active status, language, architecture, operating systems, "
                "parameters, variables, and createdOn). The API response does not define script categories. "
                "This tool never retrieves script source or executes a script."
            ),
        }, default=str)
    except Exception as exc:
        return err(f"Could not list NinjaOne automation scripts: {type(exc).__name__}: {exc}")


def t_device_scripting_options(a):
    try:
        device_id = int(a.get("device_id"))
        if device_id <= 0:
            return err("device_id must be a positive NinjaOne device ID.")
        options = _device_script_options(device_id, a.get("language"))
        scripts = options.get("scripts") or []
        credentials = options.get("credentials") or {}
        return json.dumps({
            "device_id": device_id,
            "scripts": [
                {key: item.get(key) for key in (
                    "type", "id", "uid", "name", "language", "description",
                    "architecture",
                ) if key in item}
                for item in scripts if isinstance(item, dict)
            ],
            "credential_roles": credentials.get("roles") or [],
            "credential_options": [
                {key: item.get(key) for key in ("id", "name", "type") if key in item}
                for item in (credentials.get("credentials") or []) if isinstance(item, dict)
            ],
            "note": "Device compatibility discovery only. No script is executed.",
        }, default=str)
    except (TypeError, ValueError) as exc:
        return err(f"Invalid device ID or scripting option: {exc}")
    except Exception as exc:
        return err(f"Could not retrieve device scripting options: {type(exc).__name__}: {exc}")


def t_run_library_script(a):
    """Prepare an approval-gated run of an active script already in the NinjaOne library."""
    try:
        unexpected = set(a) - {"device_id", "script_id", "parameters", "run_as"}
        if unexpected:
            return err("Unsupported script execution arguments: " + ", ".join(sorted(unexpected)))
        device_id = int(a.get("device_id"))
        script_id = int(a.get("script_id"))
        if device_id <= 0 or script_id <= 0:
            return err("device_id and script_id must be positive NinjaOne IDs.")
        script = _script_by_id(script_id)
        if not script.get("active"):
            return err("The selected library script is inactive. Only active library scripts can be prepared for execution.")
        options = _device_script_options(device_id, script.get("language"))
        compatible = [
            item for item in (options.get("scripts") or [])
            if isinstance(item, dict)
            and item.get("type") == "SCRIPT"
            and str(item.get("id")) == str(script_id)
        ]
        if len(compatible) != 1:
            return err("This active library script is not available for the selected device. Check device OS, architecture, and language compatibility.")
        parameters = a.get("parameters") or {}
        parameter_string, errors = _validate_library_script_parameters(
            script, parameters, options, a.get("run_as")
        )
        if errors:
            return json.dumps({"error": "Library script validation failed", "details": errors})
        operation = _automation_operation("runScriptOnDevice")
        if not operation or operation.get("method") != "POST":
            return err("The official OpenAPI catalog does not contain the script execution operation.")
        body = {"type": "SCRIPT", "id": script_id, "parameters": parameter_string}
        if a.get("run_as"):
            body["runAs"] = str(a["run_as"])
        validation = _argument_errors(operation, {"path_params": {"id": device_id}, "body": body})
        if validation:
            return json.dumps({"error": "NinjaOne script request validation failed", "details": validation})
        path = operation["path"].replace("{id}", quote(str(device_id), safe=""))
        approval_operation = dict(operation)
        approval_operation["summary"] = f"Run approved library script '{script.get('name') or script_id}' on device {device_id}"
        prepared = json.loads(_prepare_mutation(approval_operation, path, {}, body, {}))
        if prepared.get("approval_required"):
            with _pending_lock:
                pending = _pending_actions.get(prepared["action_id"])
                if pending:
                    pending["script_name"] = str(script.get("name") or script_id)
                    pending["device_id"] = device_id
        return json.dumps(prepared, default=str)
    except (TypeError, ValueError) as exc:
        return err(f"Library script request rejected: {exc}")
    except Exception as exc:
        return err(f"Could not prepare library script execution: {type(exc).__name__}: {exc}")


def t_verify_library_script_execution(a):
    """Inspect recent device scripting activities; never equate submission with completion."""
    try:
        device_id = int(a.get("device_id"))
        if device_id <= 0:
            return err("device_id must be a positive NinjaOne device ID.")
        script_name = str(a.get("script_name", "")).strip()
        if not script_name:
            return err("Provide the exact script name from the NinjaOne library.")
        operation = _automation_operation("getDeviceActivities")
        if not operation or operation.get("method") != "GET":
            return err("The OpenAPI catalog does not contain device activity history.")
        path = operation["path"].replace("{id}", quote(str(device_id), safe=""))
        query = {"activityType": "SCRIPTING", "pageSize": 200}
        if a.get("since"):
            query["startTime"] = str(a["since"])
        _cache.clear()
        result = http_get(path, query)
        if isinstance(result, dict) and isinstance(result.get("data"), dict):
            result = result["data"]
        activities = result.get("activities", []) if isinstance(result, dict) else (
            result if isinstance(result, list) else []
        )
        needle = script_name.casefold()
        matches = []
        for activity in activities:
            if not isinstance(activity, dict):
                continue
            name_fields = [
                str(activity.get(key, "")).casefold()
                for key in ("sourceName", "subject")
            ]
            searchable = " ".join(name_fields + [
                str(activity.get("message", "")).casefold(),
                str(activity.get("type", "")).casefold(),
            ])
            if needle in searchable:
                activity["_script_name_exact_match"] = needle in name_fields
                matches.append(activity)
        matches.sort(
            key=lambda item: (
                bool(item.get("_script_name_exact_match")),
                float(item.get("activityTime") or 0),
            ),
            reverse=True,
        )
        if not matches:
            return json.dumps({
                "device_id": device_id,
                "script_name": script_name,
                "verification": "not_found_in_recent_activity_window",
                "verified": False,
                "activities_checked": len(activities),
                "note": "No matching SCRIPTING activity was found in the returned activity window. This does not prove the script did not run; widen the time range or inspect NinjaOne directly.",
            })
        latest = matches[0]
        activity_result = str(latest.get("activityResult") or "").upper()
        status_code = str(latest.get("statusCode") or "").upper()
        if activity_result == "SUCCESS":
            verification = "completed_successfully"
            verified = True
        elif activity_result == "FAILURE":
            verification = "completed_with_failure"
            verified = True
        elif activity_result == "UNCOMPLETED":
            verification = "incomplete"
            verified = True
        elif status_code in {"START_REQUESTED", "STARTED", "IN_PROCESS", "QUEUED", "TRIGGERED"}:
            verification = "in_progress"
            verified = False
        else:
            verification = "activity_found_result_unknown"
            verified = False
        fields = (
            "id", "activityTime", "deviceId", "activityType", "statusCode",
            "activityResult", "sourceName", "subject", "message", "seriesUid",
        )
        return json.dumps({
            "device_id": device_id,
            "script_name": script_name,
            "verification": verification,
            "verified": verified,
            # Flat row so the result card can show the outcome and output.
            "records": [{
                "deviceId": device_id,
                "result": latest.get("activityResult") or latest.get("statusCode") or "UNKNOWN",
                "output": latest.get("message") or "",
                "script": script_name,
                "reportedAt": latest.get("activityTime"),
            }],
            "latest_activity": {key: latest.get(key) for key in fields if key in latest},
            "matching_activity_count": len(matches),
            "exact_script_name_match": bool(latest.get("_script_name_exact_match")),
            "note": "Verification is based on NinjaOne device activity fields. A missing match is inconclusive; a SUCCESS/FAILURE activity result is the strongest available completion evidence.",
        }, default=str)
    except (TypeError, ValueError) as exc:
        return err(f"Invalid script verification request: {exc}")
    except Exception as exc:
        return err(f"Could not verify script execution: {type(exc).__name__}: {exc}")


def t_search_fields(a):
    """Search every field in component schemas and operation request/response contracts."""
    query = str(a.get("query", "")).strip()
    if not query:
        return err("Provide a field name, description, or concept to search.")
    limit = max(1, min(50, int(a.get("limit", 20))))
    schema_filter = str(a.get("schema_name", "")).strip().casefold()
    operation_filter = str(a.get("operation_id", "")).strip().casefold()
    source_filter = str(a.get("schema_source", "")).strip().casefold()
    qnorm = " ".join(toks(query))
    qtokens = set(toks(query))
    ranked = []
    for field, normalized, field_tokens, name_norm in FIELD_SEARCH_INDEX:
        if schema_filter and schema_filter not in str(field.get("schema_name", "")).casefold():
            continue
        if operation_filter and operation_filter not in str(field.get("operation_id", "")).casefold():
            continue
        if source_filter and source_filter != str(field.get("schema_source", "json" if field.get("source") == "component_schema" else "")).casefold():
            continue
        overlap = len(qtokens.intersection(field_tokens))
        score = overlap / max(len(qtokens), 1)
        if qnorm == name_norm:
            score += 5
        elif qnorm and qnorm in normalized:
            score += 2.5
        elif name_norm and (name_norm in qnorm or qnorm in name_norm):
            score += 1.5
        if name_norm:
            score += 0.8 * difflib.SequenceMatcher(None, qnorm, name_norm).ratio()
        if score > 0.25:
            ranked.append((score, field))
    ranked.sort(key=lambda item: (-item[0], item[1].get("name", ""), item[1].get("path", "")))
    comparison = SPEC_SOURCE_REPORT.get("comparison") or {}
    comparison_summary = {
        "primary_version": comparison.get("primary_version"),
        "supplemental_version": comparison.get("supplemental_version"),
        "primary_operations": comparison.get("primary_operations", 0),
        "supplemental_operations": comparison.get("supplemental_operations", 0),
        "matching_operation_ids": comparison.get("matching_operation_ids", 0),
        "operation_route_conflicts": comparison.get("operation_route_conflicts", [])[:25],
        "supplemental_only_schemas": comparison.get("supplemental_only_schemas", [])[:25],
        "primary_only_schemas": comparison.get("primary_only_schemas", [])[:25],
        "schema_definition_conflicts": comparison.get("schema_definition_conflicts", [])[:25],
    } if comparison else None
    return json.dumps({
        "query": query,
        "total_matches": len(ranked),
        "matches": [{**field, "match_score": round(score, 3)} for score, field in ranked[:limit]],
        "schema_sources": {
            "primary": SPEC_SOURCE_REPORT.get("primary"),
            "supplemental": SPEC_SOURCE_REPORT.get("supplemental"),
            "comparison": comparison_summary,
        },
        "note": "These are documented schema definitions, not live record values. JSON is authoritative for executable API contracts; YAML is supplemental schema discovery. Use inspect_schema for a complete component schema, inspect_api for an operation contract, and call_api for live NinjaOne values.",
    }, default=str)


def t_inspect_schema(a):
    """Inspect a complete component schema from the primary or supplemental catalog."""
    name = str(a.get("schema_name", "")).strip()
    source = str(a.get("schema_source", "")).strip().casefold()
    if not name:
        return err("Provide schema_name. Use search_fields to discover schema names.")
    matches = [
        (src, schema) for (src, schema_name), schema in SCHEMA_INDEX.items()
        if schema_name.casefold() == name.casefold() and (not source or src == source)
    ]
    if not matches:
        return err(f"Schema '{name}' was not found in the requested specification source.")
    if len(matches) > 1 and not source:
        return json.dumps({
            "schema_name": name,
            "available_sources": [src for src, _ in matches],
            "note": "This schema exists in multiple specifications. Call inspect_schema with schema_source='json' or 'yaml' to inspect a specific definition.",
        })
    selected_source, schema = matches[0]
    fields = schema_field_entries(schema, name)
    offset = max(0, int(a.get("offset", 0)))
    limit = max(1, min(100, int(a.get("limit", 80))))
    page = fields[offset:offset + limit]
    next_offset = offset + len(page)
    return json.dumps({
        "schema_name": name,
        "schema_source": selected_source,
        "schema_definition": schema,
        "schema_fields_total": len(fields),
        "schema_fields_offset": offset,
        "schema_fields": page,
        "schema_fields_next_offset": next_offset if next_offset < len(fields) else None,
        "schema_fields_complete": next_offset >= len(fields),
        "note": "Schema definitions describe documented fields and constraints, not live tenant values.",
    }, default=str)


def _compact_schema(schema, depth=0):
    if not isinstance(schema, dict):
        return schema
    allowed = ("type", "format", "description", "title", "required", "enum",
               "minimum", "maximum", "minLength", "maxLength", "minItems",
               "maxItems", "nullable", "additionalProperties")
    compact = {key: schema[key] for key in allowed if key in schema}
    if depth >= 4:
        if schema.get("properties") or schema.get("items"):
            compact["nested_schema_truncated"] = True
        return compact
    properties = schema.get("properties")
    if isinstance(properties, dict):
        compact["properties"] = {
            name: _compact_schema(value, depth + 1)
            for name, value in list(properties.items())[:35]
        }
        if len(properties) > 35:
            compact["properties_truncated"] = len(properties) - 35
    if isinstance(schema.get("items"), dict):
        compact["items"] = _compact_schema(schema["items"], depth + 1)
    return compact


def t_inspect(a):
    operation = OPS.get(a.get("operation_id", ""))
    if not operation:
        return err("Unknown operation_id. Use search_api first.")
    details = describe_operation(operation, include_schema=False)
    fields = operation_field_entries(operation)
    field_filter = str(a.get("field_filter", "")).strip().casefold()
    if field_filter:
        fields = [
            field for field in fields
            if field_filter in " ".join(str(field.get(key, "")) for key in (
                "name", "path", "description", "source", "location", "enum",
            )).casefold()
        ]
    offset = max(0, int(a.get("offset", 0)))
    limit = max(1, min(100, int(a.get("limit", 80))))
    details["schema_fields_total"] = len(fields)
    details["schema_fields_offset"] = offset
    details["schema_fields"] = fields[offset:offset + limit]
    next_offset = offset + len(details["schema_fields"])
    details["schema_fields_next_offset"] = next_offset if next_offset < len(fields) else None
    details["schema_fields_complete"] = next_offset >= len(fields)
    details["schema_fields_note"] = (
        "All field definitions include request parameters, request-body properties, and response properties. "
        "If schema_fields_next_offset is not null, call inspect_api again with that offset to retrieve the next page."
    )
    return json.dumps(details, default=str)


def _argument_errors(op, args):
    errors = []
    path_params = args.get("path_params") or {}
    query = args.get("query") or {}
    headers = args.get("headers") or {}
    declared = op.get("params", [])
    path_defs = {p["name"]: p for p in declared if p.get("in") == "path"}
    query_defs = {p["name"]: p for p in declared if p.get("in") == "query"}
    header_defs = {p["name"].lower(): p for p in declared if p.get("in") == "header"}

    missing_path = [name for name, p in path_defs.items() if p.get("required") and name not in path_params]
    if missing_path:
        errors.append("Missing path parameters: " + ", ".join(missing_path))
    unknown_path = sorted(set(path_params) - set(path_defs))
    if unknown_path:
        errors.append("Unknown path parameters: " + ", ".join(unknown_path))

    missing_query = [name for name, p in query_defs.items() if p.get("required") and name not in query]
    if missing_query:
        errors.append("Missing required query parameters: " + ", ".join(missing_query))
    missing_headers = [name for name, p in header_defs.items() if p.get("required") and name.lower() not in {h.lower() for h in headers}]
    if missing_headers:
        errors.append("Missing required headers: " + ", ".join(missing_headers))
    unknown_query = sorted(set(query) - set(query_defs))
    if unknown_query:
        errors.append("Unknown query parameters: " + ", ".join(unknown_query))

    for name, value in headers.items():
        definition = header_defs.get(name.lower())
        if not definition:
            errors.append(f"Header '{name}' is not declared by the OpenAPI operation.")
        else:
            errors.extend(
                f"headers.{name}: {e}"
                for e in validate_payload(definition.get("schema") or {}, value, SPEC_DATA)
            )
        if name.lower() in {"authorization", "cookie", "host", "content-length"}:
            errors.append(f"Header '{name}' cannot be overridden by the agent.")

    for name, value in path_params.items():
        schema = path_defs.get(name, {}).get("schema") or {}
        errors.extend(f"path_params.{name}: {e}" for e in validate_payload(schema, value, SPEC_DATA))
    for name, value in query.items():
        schema = query_defs.get(name, {}).get("schema") or {}
        errors.extend(f"query.{name}: {e}" for e in validate_payload(schema, value, SPEC_DATA))

    request_body = op.get("request_body")
    body = args.get("body")
    if request_body and request_body.get("required") and body is None:
        errors.append("This operation requires a request body.")
    if body is not None:
        if not request_body:
            errors.append("This operation does not define a request body.")
        else:
            errors.extend(validate_payload(request_body.get("schema"), body, SPEC_DATA))
    return errors


def set_active_session(session_id):
    _active_session.value = session_id


def clear_active_session():
    _active_session.value = None


def _prepare_mutation(op, path, query, body, headers=None):
    session_id = getattr(_active_session, "value", None)
    if not session_id:
        return err("Mutation blocked: no active chat session is associated with this request.")
    request_body = op.get("request_body") or {}
    media_type = request_body.get("media_type") or "application/json"
    if media_type not in {"application/json", "application/x-www-form-urlencoded"}:
        return err(
            f"Mutation not prepared: {media_type} payloads require a file/multipart workflow "
            "that is not yet available in the chat UI."
        )
    action_id = secrets.token_urlsafe(24)
    action = {
        "action_id": action_id,
        "session_id": session_id,
        "operation_id": op["id"],
        "method": op["method"],
        "path": path,
        "query": query,
        "body": body,
        "headers": headers or {},
        "media_type": media_type,
        "summary": op.get("summary", ""),
        "expires_at": time.time() + 600,
    }
    with _pending_lock:
        expired = [key for key, value in _pending_actions.items() if time.time() > value.get("expires_at", 0)]
        for key in expired:
            _pending_actions.pop(key, None)
        if len(_pending_actions) >= 50:
            return err("Too many pending approval requests. Approve, reject or clear an existing request first.")
        _pending_actions[action_id] = action
    return json.dumps({
        "approval_required": True,
        "action_id": action_id,
        "method": action["method"],
        "path": action["path"],
        "summary": action["summary"],
        "query": query,
        "headers": headers or {},
        "body": body,
        "media_type": media_type,
        "expires_in_seconds": 600,
        "note": "The request has NOT been executed. The user must approve it in the chat UI."
    }, default=str)


def execute_pending_action(action_id, session_id):
    with _pending_lock:
        action = _pending_actions.get(action_id)
        if not action:
            return {"ok": False, "error": "Approval request not found or already used."}
        if action["session_id"] != session_id:
            return {"ok": False, "error": "Approval request belongs to a different chat session."}
        if time.time() > action["expires_at"]:
            _pending_actions.pop(action_id, None)
            return {"ok": False, "error": "Approval request expired. Ask the agent to prepare it again."}
        # Check scope BEFORE consuming: a configuration problem must not destroy the
        # prepared action; the user can fix .env and approve the same card again.
        panel_scope = bool(user_auth.user_api_context.get())
        scope_value = user_auth._config().get("scope", "") if panel_scope else SCOPE
        scope_name = "NINJA_USER_SCOPE" if panel_scope else "NINJA_SCOPE"
        scopes = set(re.split(r"[\s,]+", str(scope_value).strip().lower()))
        if "management" not in scopes:
            return {
                "ok": False,
                "error": (
                    f"The configured {scope_name} does not include 'management'. "
                    f"Enable the Management scope for this NinjaOne OAuth app and add "
                    f"'management' to {scope_name} in .env before approving write operations. "
                    "The prepared action stays pending until it expires."
                ),
            }
        # Consume before execution: repeated clicks cannot submit the write twice.
        _pending_actions.pop(action_id, None)

    try:
        if action.get("operation_id") == "runScriptOnDevice":
            body = action.get("body") or {}
            match = re.fullmatch(r"/v2/device/(\d+)/script/run", str(action.get("path", "")))
            if (
                not match or body.get("type") != "SCRIPT"
                or not isinstance(body.get("id"), int)
                or set(body) - {"type", "id", "parameters", "runAs"}
            ):
                return {"ok": False, "error": "Blocked script execution: approval payload is not a library-script request."}
            script = _script_by_id(body["id"])
            options = _device_script_options(int(match.group(1)), script.get("language"))
            compatible = [
                item for item in (options.get("scripts") or [])
                if isinstance(item, dict) and item.get("type") == "SCRIPT"
                and str(item.get("id")) == str(body["id"])
            ]
            if len(compatible) != 1:
                return {"ok": False, "error": "Blocked script execution: the approved library script is no longer available for this device."}
            supplied_parameters = {}
            raw_parameters = str(body.get("parameters") or "")
            if raw_parameters:
                parsed_parameters = {}
                for token_value in raw_parameters.split():
                    if "=" not in token_value:
                        return {"ok": False, "error": "Blocked script execution: malformed library parameter encoding."}
                    key, value = token_value.split("=", 1)
                    if key in parsed_parameters:
                        return {"ok": False, "error": "Blocked script execution: duplicate library parameter."}
                    parsed_parameters[key] = value
                expected_parameters, parameter_errors = _validate_library_script_parameters(
                    script, parsed_parameters, options, None
                )
                if parameter_errors or expected_parameters != raw_parameters:
                    return {"ok": False, "error": "Blocked script execution: " + "; ".join(parameter_errors or ["parameter encoding changed after approval"])}
            elif any(
                isinstance(variable, dict) and variable.get("required") is True
                and variable.get("defaultValue") in (None, "")
                for variable in (script.get("scriptVariables") or [])
            ):
                return {"ok": False, "error": "Blocked script execution: a required script variable is missing."}
            if body.get("runAs"):
                credentials = options.get("credentials") or {}
                allowed_run_as = {str(value) for value in (credentials.get("roles") or [])}
                allowed_run_as.update(NINJA_BUILTIN_RUN_AS)
                allowed_run_as.update(
                    str(item.get("id")) for item in (credentials.get("credentials") or [])
                    if isinstance(item, dict) and item.get("id") is not None
                )
                if str(body["runAs"]) not in allowed_run_as:
                    return {"ok": False, "error": "Blocked script execution: the approved run-as value is no longer available for this device."}
        result = http_request(
            action["method"], action["path"], action["query"], action["body"],
            action["media_type"], action.get("headers"), approved=True
        )
        response = {
            "ok": True,
            "operation_id": action["operation_id"],
            "method": action["method"],
            "path": action["path"],
            "result": result,
        }
        if action.get("operation_id") == "runScriptOnDevice":
            response["execution_status"] = "submitted"
            response["script_name"] = action.get("script_name")
            response["device_id"] = action.get("device_id")
            response["submitted_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            response["message"] = "NinjaOne accepted the script-run request. This confirms submission, not successful script completion; use verify_library_script_execution with this script name, device ID, and submitted_at timestamp."
        return response
    except requests.HTTPError as exc:
        response = exc.response
        return {"ok": False, "error": f"NinjaOne HTTP {response.status_code}: {response.text[:3000]}"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def reject_pending_action(action_id, session_id):
    with _pending_lock:
        action = _pending_actions.get(action_id)
        if not action or action.get("session_id") != session_id:
            return False
        _pending_actions.pop(action_id, None)
        return True


def clear_pending_session(session_id):
    with _pending_lock:
        stale = [key for key, value in _pending_actions.items() if value.get("session_id") == session_id]
        for key in stale:
            _pending_actions.pop(key, None)


def _has_cursor_post_schema(op):
    body_schema = ((op.get("request_body") or {}).get("schema") or {})
    body_props = body_schema.get("properties") or {}
    if "lastCursorId" not in body_props:
        return False
    for response in (op.get("responses") or {}).values():
        if not isinstance(response, dict):
            continue
        schema = ((response.get("content") or {}).get("application/json") or {}).get("schema") or {}
        props = schema.get("properties") or {}
        metadata_props = (props.get("metadata") or {}).get("properties") or {}
        if "data" in props and "lastCursorId" in metadata_props:
            return True
    return False


def fetch_cursor_post(op, path, query, body, headers):
    """Follow an OpenAPI-described lastCursorId in request and response schemas."""
    request_body = dict(body or {})
    page_size = int(request_body.get("pageSize") or 100)
    request_body["pageSize"] = page_size
    cursor = request_body.get("lastCursorId")
    rows = []
    for _ in range(200):
        result = http_request(
            op["method"], path, query, dict(request_body),
            (op.get("request_body") or {}).get("media_type") or "application/json",
            headers, read_only=True,
        )
        if not isinstance(result, dict) or not isinstance(result.get("data"), list):
            return FetchRows(
                unwrap(result), complete=False,
                note="The response did not match the documented ticket cursor schema."
            )
        page = result["data"]
        if not page:
            break
        rows.extend(page)
        next_cursor = (result.get("metadata") or {}).get("lastCursorId")
        if next_cursor is None:
            if len(page) < page_size:
                break
            raise RuntimeError("NinjaOne ticket pagination returned a full page without lastCursorId.")
        if next_cursor == cursor:
            if len(page) < page_size:
                break
            raise RuntimeError("NinjaOne ticket pagination cursor did not advance.")
        cursor = next_cursor
        request_body["lastCursorId"] = cursor
    else:
        raise RuntimeError("NinjaOne ticket pagination exceeded 200 pages; refusing an incomplete total.")
    return rows


def t_call(a):
    op = OPS.get(a.get("operation_id", ""))
    if op and op.get("id") == "runScriptOnDevice":
        return err("Direct script-run API calls are blocked. Use run_library_script, which verifies an active NinjaOne library script and device compatibility before preparing approval.")
    if not op:
        sug = "; ".join(o["id"] for o in IDX.search(a.get("operation_id", ""), 5))
        return err(f"Unknown operation_id. Likely matches: {sug or 'none'}. Use search_api.")
    if is_delete_operation(op["method"], op["path"], op["id"], op.get("summary", "")):
        return err("Delete operations are disabled by policy and cannot be prepared or executed.")
    if not op.get("read_only"):
        media_type = (op.get("request_body") or {}).get("media_type")
        if media_type and media_type not in {"application/json", "application/x-www-form-urlencoded"}:
            return err(
                f"This operation requires {media_type}; file/multipart transport is not yet enabled. "
                "No request was sent."
            )

    errors = _argument_errors(op, a)
    if errors:
        return json.dumps({"error": "Request validation failed", "details": errors})

    path = op["path"]
    path_params = a.get("path_params") or {}
    for name in re.findall(r"\{([^}]+)\}", path):
        if name not in path_params:
            return err(f"Missing path_params.{name}")
        path = path.replace("{" + name + "}", quote(str(path_params[name]), safe=""))

    query = a.get("query") or {}
    headers = a.get("headers") or {}
    if op.get("read_only"):
        if op["method"] == "GET":
            rows = fetch(op, path, query, headers)
        else:
            if _has_cursor_post_schema(op):
                rows = fetch_cursor_post(op, path, query, a.get("body"), headers)
            else:
                media_type = (op.get("request_body") or {}).get("media_type") or "application/json"
                raw_result = http_request(
                    op["method"], path, query, a.get("body"), media_type, headers, read_only=True
                )
                rows = unwrap(raw_result)
        result = shape(rows, a.get("where"), a.get("contains"), a.get("group_by"),
                       a.get("fields"), bool(a.get("count_only")), a.get("limit"))
        if getattr(rows, "complete", True) is False:
            result["partial"] = True
            result["count_scope"] = "current page only"
            result["pagination_note"] = getattr(rows, "note", "The API returned one page only.")
        encoded = json.dumps(result, default=str)
        if len(encoded) > MAX_CHARS and isinstance(result.get("rows"), list):
            result["rows"] = result["rows"][:10]
            result["truncated"] = "Output shortened for model context; use fields or narrower filters for more detail."
            encoded = json.dumps(result, default=str)
        return encoded

    return _prepare_mutation(op, path, query, a.get("body"), a.get("headers"))


ENT = {
    "organization": "/v2/organizations",
    "device": "/v2/devices",
    "end_user": "/v2/user/end-users",
    "technician": "/v2/users",
    "user": "/v2/users",
    "policy": "/v2/policies",
    "location": "/v2/locations",
    "group": "/v2/groups",
    "device_role": "/v2/roles",
    "user_role": "/v2/user/roles",
    "contact": "/v2/contacts",
    "script": "/v2/automation/scripts",
    "alert": "/v2/alerts",
    "software_product": "/v2/software-products",
    "ticket_board": "/v2/ticketing/trigger/boards",
}


def _normalize_person_text(value):
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _person_name_match(name, row):
    """Return an exact name-match score; similar spellings are not confirmed matches."""
    query = _normalize_person_text(name)
    if not query or not isinstance(row, dict):
        return 0.0
    first = _normalize_person_text(row.get("firstName") or row.get("first_name"))
    last = _normalize_person_text(row.get("lastName") or row.get("last_name"))
    full = " ".join(part for part in (first, last) if part)
    display = _normalize_person_text(row.get("name") or row.get("displayName"))
    email = _normalize_person_text(row.get("email") or row.get("emailAddress"))
    if query == email:
        return 1.0
    if full and query == full:
        return 1.0
    if display and query == display:
        return 1.0
    # A single name must match a complete first-name or last-name token.
    if len(query.split()) == 1:
        tokens = set((first + " " + last + " " + display).split())
        return 1.0 if query in tokens else 0.0
    # Permit exact contiguous full-name matches, not approximate edit-distance matches.
    for candidate in (full, display):
        if candidate and (candidate.startswith(query + " ") or candidate.endswith(" " + query)):
            return 1.0
    return 0.0


def t_resolve(a):
    path = ENT.get(a.get("kind"))
    op = op_by_path(path) if path else None
    if not op:
        return err(f"kind must be one of {list(ENT)}")
    name = str(a.get("name", "")).strip()
    kind = a.get("kind")
    query = {}
    if kind == "user":
        query["includeRoles"] = True
    elif kind == "technician" and path == "/v2/users":
        query.update({"userType": "TECHNICIAN", "includeRoles": True})
    rows = fetch(op, path, query)
    scored = []
    people_kind = kind in {"user", "end_user", "technician", "contact"}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if people_kind:
            score = _person_name_match(name, row)
        else:
            labels = [
                str(row.get(key, ""))
                for key in (
                    "name", "systemName", "dnsName", "displayName", "email", "title",
                    "subject", "hostname", "serialNumber", "productName", "conditionName",
                    "deviceName", "number", "uid",
                )
            ]
            labels.append(f'{row.get("firstName", "")} {row.get("lastName", "")}'.strip())
            score = max(
                (difflib.SequenceMatcher(None, name.casefold(), label.casefold()).ratio()
                 + (0.4 if name.casefold() in label.casefold() else 0)
                 for label in labels if label),
                default=0,
            )
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda item: -item[0])
    matched = [(score, row) for score, row in scored if score >= 1.0] if people_kind else [
        (score, row) for score, row in scored if score > 0.45
    ]
    top = [dict(slim(row), match=round(score, 2)) for score, row in matched[:100 if people_kind else 10]]
    result = {
        "matches": top,
        "total_matches": len(matched),
        "note": "People matches require exact full-name or complete first/last-name token matches; similar spellings are not counted."
                if people_kind else "total_matches counts matching records in the retrieved result; matches contains at most 10 examples",
    }
    if getattr(rows, "complete", True) is False:
        result["partial"] = True
        result["pagination_note"] = getattr(rows, "note", "The API returned one page only.")
    return json.dumps(result, default=str)


DISPATCH = {
    "search_api": t_search,
    "search_fields": t_search_fields,
    "inspect_schema": t_inspect_schema,
    "inspect_api": t_inspect,
    "call_api": t_call,
    "resolve_entity": t_resolve,
    "list_automation_scripts": t_list_automation_scripts,
    "get_device_scripting_options": t_device_scripting_options,
    "run_library_script": t_run_library_script,
    "verify_library_script_execution": t_verify_library_script_execution,
}

TOOLS = [
    {"type": "function", "function": {
        "name": "search_api",
        "description": "Search the NinjaOne OpenAPI catalog for supported GET, POST, PUT and PATCH operations. DELETE and explicit delete operations are excluded.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 12}
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "search_fields",
        "description": "Search every NinjaOne OpenAPI component schema and every operation's path/query/header parameters, request-body properties and response properties. Returns exact field names, paths, types, required flags, descriptions, enums and read/write metadata. This returns schema definitions, not live values.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "schema_name": {"type": "string"},
            "operation_id": {"type": "string"},
            "schema_source": {"type": "string", "enum": ["json", "yaml"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50}
        }, "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "inspect_schema",
        "description": "Inspect a complete NinjaOne component schema, including nested properties, array item fields, types, enums and constraints. Supports the primary JSON specification and supplemental YAML specification. Use search_fields first to find the schema name; specify schema_source when a schema exists in both.",
        "parameters": {"type": "object", "properties": {
            "schema_name": {"type": "string"},
            "schema_source": {"type": "string", "enum": ["json", "yaml"]},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}
        }, "required": ["schema_name"]}}},
    {"type": "function", "function": {
        "name": "inspect_api",
        "description": "Inspect an exact operation_id from search_api. Returns all documented operation parameters and a paginated, lossless field catalog for request and response schemas. Use offset/limit to retrieve subsequent field pages. Call before writes or when arguments are unclear.",
        "parameters": {"type": "object", "properties": {
            "operation_id": {"type": "string"},
            "field_filter": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}
        }, "required": ["operation_id"]}}},
    {"type": "function", "function": {
        "name": "resolve_entity",
        "description": "Resolve names for common NinjaOne entities (organization, device, user, technician, policy, location, role, contact, script, alert and more) to matching records and IDs. Use before entity-specific operations and before preparing writes.",
        "parameters": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["organization", "device", "end_user", "technician", "user", "policy", "location", "group", "device_role", "user_role", "contact", "script", "alert", "software_product", "ticket_board"]},
            "name": {"type": "string"}
        }, "required": ["kind", "name"]}}},
    {"type": "function", "function": {
        "name": "list_automation_scripts",
        "description": "List and filter the NinjaOne automation library using fields present in its API response: name, description, active status, language, architecture, operating-system support, and declared parameters. No category field is assumed. Returns up to 100 metadata records by default (enough to return the full 81-script catalog when available); never returns script source and never executes anything.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Case-insensitive text search across name, description, language, architecture, and operating-system metadata."},
            "language": {"type": "string"},
            "operating_system": {"type": "string", "description": "Exact supported operating-system value from operatingSystems."},
            "architecture": {"type": "string", "description": "Exact supported architecture value from architecture."},
            "active": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100}
        }}}},
    {"type": "function", "function": {
        "name": "get_device_scripting_options",
        "description": "List scripts and built-in actions actually available for a specific NinjaOne device, including compatibility metadata and permitted run-as credentials. Read-only discovery; does not execute scripts.",
        "parameters": {"type": "object", "properties": {
            "device_id": {"type": "integer", "minimum": 1},
            "language": {"type": "string"}
        }, "required": ["device_id"]}}},
    {"type": "function", "function": {
        "name": "run_library_script",
        "description": "Prepare an approval-gated run of an ACTIVE custom script already present in the NinjaOne automation library. Requires exact device_id and script_id; verifies the script is available on that device. Accepts only declared name/value parameters and an optional run_as returned by device scripting options. Never accepts PowerShell, shell, source code, commands, or arbitrary script text. The user must approve the prepared request before execution.",
        "parameters": {"type": "object", "properties": {
            "device_id": {"type": "integer", "minimum": 1},
            "script_id": {"type": "integer", "minimum": 1},
            "parameters": {"type": "object", "additionalProperties": {"type": ["string", "number", "integer", "boolean"]}},
            "run_as": {"type": "string"}
        }, "required": ["device_id", "script_id"]}}},
    {"type": "function", "function": {
        "name": "verify_library_script_execution",
        "description": "Check recent NinjaOne SCRIPTING activities for a specific device and exact approved library script name. Reports SUCCESS, FAILURE, IN_PROGRESS, or inconclusive evidence; does not run or retry scripts.",
        "parameters": {"type": "object", "properties": {
            "device_id": {"type": "integer", "minimum": 1},
            "script_name": {"type": "string"},
            "since": {"type": "string"}
        }, "required": ["device_id", "script_name"]}}},
    {"type": "function", "function": {
        "name": "call_api",
        "description": "Execute validated GET and explicitly read-only POST queries immediately. For state-changing POST, PUT or PATCH this ONLY prepares a request for explicit user approval in the chat UI; it never executes the mutation. DELETE and explicit delete actions are blocked. Use inspect_api first for write schemas.",
        "parameters": {"type": "object", "properties": {
            "operation_id": {"type": "string"},
            "path_params": {"type": "object", "additionalProperties": True},
            "query": {"type": "object", "additionalProperties": True},
            "headers": {"type": "object", "additionalProperties": True},
            "body": {},
            "count_only": {"type": "boolean"},
            "group_by": {"type": "string"},
            "where": {"type": "object"},
            "contains": {"type": "string"},
            "fields": {"type": "array", "items": {"type": "string"}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100}
        }, "required": ["operation_id"]}}},
]


# A single registry owns tool schemas and dispatch metadata. Transport-specific
# validation remains in the Native/MCP adapters; NinjaOne policy stays shared.
NINJA_TOOL_REGISTRY = ToolRegistry()
_TOOL_SCHEMAS = {
    item["function"]["name"]: item["function"]
    for item in TOOLS
    if isinstance(item, dict) and isinstance(item.get("function"), dict)
}
for _tool_name, _handler in DISPATCH.items():
    _tool_schema = _TOOL_SCHEMAS.get(_tool_name, {})
    NINJA_TOOL_REGISTRY.register(ToolDefinition(
        name=_tool_name,
        description=_tool_schema.get("description", _tool_name),
        handler=_handler,
        input_schema=_tool_schema.get("parameters", {}),
        read_only=_tool_name not in {"call_api", "run_library_script"},
        concurrent_safe=_tool_name in {"search_api", "search_fields", "inspect_schema", "inspect_api", "resolve_entity", "list_automation_scripts", "get_device_scripting_options", "verify_library_script_execution"},
        category="ninjaone",
        result_kind=("records" if _tool_name in {"call_api", "resolve_entity", "list_automation_scripts", "get_device_scripting_options", "verify_library_script_execution"} else "schema"),
    ))

NINJA_AGENTS = AgentRegistry(default_agent="general")
_AUTOMATION_ONLY_TOOLS = frozenset({
    "list_automation_scripts", "get_device_scripting_options",
    "run_library_script", "verify_library_script_execution",
})
_COMMON_NINJA_TOOLS = frozenset(DISPATCH) - _AUTOMATION_ONLY_TOOLS
_AUTOMATION_TOOLS = _COMMON_NINJA_TOOLS | _AUTOMATION_ONLY_TOOLS
NINJA_AGENTS.register(AgentDefinition(
    name="inventory", description="Device, organization and inventory specialist",
    instructions="Focus on inventory scope, complete pagination, organization boundaries, device identity and current live fields.",
    keywords=("device", "devices", "computer", "endpoint", "machine", "organization", "organizations", "inventory", "asset"),
    allowed_tools=_COMMON_NINJA_TOOLS, max_iterations=40, read_only=True,
))
NINJA_AGENTS.register(AgentDefinition(
    name="people", description="People, technician and account specialist",
    instructions="Resolve people across all relevant NinjaOne identity categories. Distinguish end users, console users, technicians and contacts; never merge different entity types by numeric ID.",
    keywords=("user", "users", "person", "people", "technician", "technicians", "contact", "contacts", "email", "account"),
    allowed_tools=_COMMON_NINJA_TOOLS, max_iterations=40, read_only=True,
))
NINJA_AGENTS.register(AgentDefinition(
    name="access", description="Device access and permissions specialist",
    instructions="Distinguish accessible devices from assigned devices and role membership. Resolve every target unambiguously. Prepare changes only through the shared approval-gated API path.",
    keywords=("access", "accessible", "assigned", "permission", "permissions", "grant", "revoke", "device-access"),
    allowed_tools=_COMMON_NINJA_TOOLS, max_iterations=40, read_only=False,
))
NINJA_AGENTS.register(AgentDefinition(
    name="policy", description="Policy and configuration specialist",
    instructions="Use exact policy and configuration schemas. Treat every state-changing operation as approval-required.",
    keywords=("policy", "policies", "configuration", "settings", "maintenance"),
    allowed_tools=_COMMON_NINJA_TOOLS, max_iterations=40, read_only=False,
))
NINJA_AGENTS.register(AgentDefinition(
    name="tickets", description="Ticket and service-desk specialist",
    instructions="Use ticket-board and ticket schemas, follow documented cursors, and distinguish ticket counts from page sizes.",
    keywords=("ticket", "tickets", "board", "boards", "service desk", "case", "cases"),
    allowed_tools=_COMMON_NINJA_TOOLS, max_iterations=40, read_only=True,
))
NINJA_AGENTS.register(AgentDefinition(
    name="automation", description="Scripts and automation specialist",
    instructions=(
        "Use only scripts already present and active in the NinjaOne automation library. "
        "The AutomationScript API response has no category field; never invent, infer, or filter by categories. "
        "Discover scripts with list_automation_scripts using name/description, language, operating_system, "
        "architecture, or active filters. Its default limit is 100, so inspect the returned total and "
        "truncated flag rather than assuming a 10- or 30-record page is the full catalog. "
        "Then verify device compatibility with "
        "get_device_scripting_options. Prepare execution only with run_library_script and the "
        "shared explicit approval workflow. Never generate, accept, or execute arbitrary "
        "PowerShell, shell, batch, JavaScript, or other source code. Never use generic call_api "
        "for runScriptOnDevice. Supply only declared script parameters; do not invent values. "
        "A successful run request means submitted, not completed; use "
        "verify_library_script_execution and require a documented SUCCESS/FAILURE activity result "
        "before reporting completion."
    ),
    keywords=("script", "scripts", "automation", "execute", "run script", "job", "jobs", "powershell", "shell"),
    allowed_tools=_AUTOMATION_TOOLS, max_iterations=24, read_only=False,
))
NINJA_AGENTS.register(AgentDefinition(
    name="general", description="General NinjaOne API specialist",
    instructions="Use the shared OpenAPI operation and field catalogs; do not assume a resource-specific recipe exists.",
    keywords=(), allowed_tools=_COMMON_NINJA_TOOLS, max_iterations=40, read_only=True,
))
NINJA_TASKS = TaskRegistry(history_limit=250)
NINJA_EVENT_BUS = EventBus()
def _subagent_timeout():
    try:
        return max(1.0, float(os.getenv("NINJA_AGENT_MAX_SECONDS", "180")))
    except ValueError:
        return 180.0


NINJA_SUBAGENTS = SubagentManager(
    tasks=NINJA_TASKS, events=NINJA_EVENT_BUS, max_depth=1, max_children=4,
    default_timeout=_subagent_timeout(),
)
NINJA_SKILLS = SkillRegistry()
NINJA_SKILLS.load_directory(os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills"))


def specialists_for_request(question, limit=3):
    """Return a bounded specialist team for requests spanning multiple NinjaOne domains."""
    return NINJA_AGENTS.route_many(question, limit=limit)


def specialist_for_request(question):
    """Return the highest-ranked specialist for compatibility with single-lane callers."""
    return specialists_for_request(question, limit=1)[0]


def specialist_instructions(question):
    """Combine relevant specialist guidance without spawning parallel local-model calls."""
    agents = specialists_for_request(question, limit=3)
    sections = []
    for agent in agents:
        skill_context = NINJA_SKILLS.for_agent(agent.name, max_chars=3000)
        section = f"### {agent.name}: {agent.description}\n{agent.instructions}"
        if skill_context:
            section += f"\n\n{skill_context}"
        sections.append(section)
    names = ", ".join(agent.name for agent in agents)
    return (
        f"\n\nActive specialist: {agents[0].name}. "
        f"Active specialist team: {names}. "
        "Use one coordinated investigation; do not duplicate API calls or infer missing evidence.\n"
        + "\n\n".join(sections)
    )


SYSTEM = """You are a reliable NinjaOne API agent. Use the bundled official NinjaOne OpenAPI specification as the source of truth.

For NinjaOne data questions, call tools; never invent records, totals, fields, permissions or endpoint behavior. For greetings and unrelated questions, answer briefly.

Execution strategy:
- Prefer deterministic fast paths for simple counts, IDs, exact lookups, small lists and straightforward filters when they can fully answer the request. Do not invoke the model unnecessarily.
- Use model reasoning and the OpenAPI catalog for fuzzy wording, misspellings, multi-condition requests, cross-resource questions and investigations.
- Plan only genuinely multi-step tasks; do not narrate internal reasoning or produce a plan for simple lookups.
- Verify the actual API result, requested filters, pagination completeness and output fields before answering.
- Retry only transient read failures when safe. Never automatically repeat a potentially successful write after a timeout; verify its outcome first.
- Keep simple answers concise and tailor longer results to the requested format.

API workflow:
- search_api searches the complete supported API catalog, including GET, POST, PUT and PATCH. Use natural-language intent and resource synonyms.
- The field index covers all primary JSON component schemas, supplemental YAML component schemas, plus primary operation path/query/header parameters, request bodies and responses. Use search_fields for an exact field name or concept before guessing a field. It returns schema name, field path, source, type, required status, description, enum, nullable/readOnly/writeOnly and other constraints where documented.
- JSON is authoritative for executable endpoint selection, request parameters, request-body validation and live calls. YAML is supplemental for schema discovery only; never execute an endpoint or construct a request solely from a YAML-only operation.
- Use inspect_schema to retrieve the complete nested component schema (including array item fields) after search_fields identifies the schema. If the schema exists in both sources, specify schema_source to inspect each version and compare them.
- inspect_api returns a paginated lossless field catalog for the selected operation. If schema_fields_next_offset is non-null, retrieve additional pages as needed. Do not assume omitted fields do not exist; search_fields can find fields across the entire specification.
- Schema definitions describe possible fields and constraints, not actual tenant values. Use call_api to retrieve live values and report only values present in the response. Do not confuse absent, null, false, empty, and zero values.
- resolve_entity resolves names for organizations, devices, users, technicians, policies, locations, groups, roles, contacts, scripts, alerts, software products and ticket boards. Resolve names to IDs before calling entity-specific endpoints.
- inspect_api retrieves the exact request schema, required parameters, enums and body fields. Use it whenever a write body or parameter is unclear.
- call_api executes GET operations and POST operations that the OpenAPI catalog explicitly identifies as read-only queries. It prepares state-changing POST, PUT and PATCH operations for user approval; a prepared request has NOT been executed.
- Never claim a mutation succeeded until the UI approval action returns a successful NinjaOne response.
- DELETE operations and any operation explicitly named/described as delete are unavailable. Never attempt to bypass this restriction using POST, PATCH or another method.
- Never call a write operation merely to explore its schema. Use inspect_api first.
- For mutations, resolve target entities and IDs first, validate the exact intended change, then prepare the smallest request body. The user must approve the exact method, path, query and body in the UI.
- If a request is missing required fields or violates an enum/type, correct it using inspect_api. Do not guess.
- State-changing operations are supported when the OpenAPI catalog documents a non-delete POST, PUT or PATCH operation. Do not treat writes as unavailable: validate them and prepare an approval card; never execute before explicit UI approval.
- For "create end user" requests, use POST /v2/user/end-users (createEndUser). The required body fields are firstName, lastName and email. Optional body fields are phone, organizationId, fullPortalAccess and managerUid. The optional sendInvitation boolean is a query parameter, not a body field. If any required value is missing, ask the user for the missing information in plain language and wait; do not return a generic write-failure message or guess values. If an organization is supplied by name, resolve it to one unambiguous organization ID before preparing the request. Once required details are available, inspect the operation schema, validate the body, and prepare the POST for approval.
- For explicit delete/erase/purge/destroy requests, refuse clearly and do not search for or substitute a non-DELETE endpoint. This applies to every resource. Requests to revoke access or remove a role/member are not automatically deletes; use only a documented non-delete operation and require approval.
- Pagination is automatic only when the OpenAPI request/response schemas establish the cursor contract: integer ID cursors, documented opaque nextCursor/pageInfo cursors, or the read-only ticket-board lastCursorId body cursor. Do not treat activity timestamps as cursors.
- If an endpoint exposes pageSize/cursor parameters but the spec does not define a safe continuation contract, label the result as the current page only and never report it as a complete tenant-wide count.
- Multipart/file-upload operations are visible in the OpenAPI catalog but are not executable through the current chat transport. Do not fabricate an upload or claim it succeeded; explain the limitation.
- Monitoring scope is read-only. Write operations require the NinjaOne OAuth Management scope and the user’s approval. If the API returns 401/403, explain the actual permission/scope failure.
- Access semantics from the published API spec: resolve end users through GET /v2/user/end-users because it exposes accessibleDeviceIds and assignedDeviceIds. Report accessibleDeviceIds as device access and assignedDeviceIds separately; never treat assignment as equivalent to access. GET /v2/users?includeRoles=true exposes deviceIds, assignedDeviceIds and role names but not accessibleDeviceIds.
- The documented PATCH /v2/user/end-user/{id}/device-access operation adds or removes up to 100 accessible device IDs for an END USER only. For an explicit add request, first resolve the end user, read their current accessibleDeviceIds, resolve/check every requested device, remove IDs already present from the add list, then inspect patchEndUserDeviceAccess and prepare only the remaining IDs using addDeviceIds. If all requested IDs are already accessible, report that no change is needed. If more than 100 new IDs are requested, split into batches of at most 100 and require separate approval for each batch. Never claim access was added until approval succeeds and the API response confirms it. This operation does not grant access to technicians or change assignedDeviceIds.
- Technician records expose assignedDeviceIds and role names. GET /v2/user/roles exposes role members, but this published spec has no GET operation to read a role's organizationPermissions (only a PATCH setter). Never infer a technician's organization-access count from role names; state this API limitation clearly.
- If a person-access question does not distinguish assigned devices from accessible devices, ask one short clarification.
- If a person name resolves ambiguously, show the matching records and ask one concise clarification.
- Report counts only when based on the complete API result or an authoritative total count. State when results are partial or truncated.

Final answers should be concise, factual, and clearly distinguish completed reads, prepared actions awaiting approval, and completed writes.
- Tailor the answer to the user's requested output. If they ask for a list, provide a readable numbered or bulleted list; if they ask for a comparison, use a compact table; if they ask for selected fields, show only those fields; if they ask for a count, give the count first and explain its scope.
- Use Markdown formatting where it improves readability. Do not dump raw JSON unless the user explicitly asks for raw JSON or the data is best represented that way.
- For long inventories, group related results and clearly state the total, displayed count, and whether the result is complete or truncated. Never silently omit records.
- Preserve exact API values and identifiers; do not invent summaries or fields not present in the returned data.

Descriptive summary behavior:
- If the user asks for a summary, overview, analysis, explanation, or report, provide a useful synthesis rather than merely repeating raw API rows.
- Start with a short direct conclusion that answers the question. Then add the most relevant supporting findings, counts, and context from the returned records.
- Organize multi-record results into meaningful groups when the returned fields support grouping (for example, organization, status, role, or device type). Do not infer a group when the field is absent.
- Explain notable patterns only when they are directly demonstrated by the data. Separate observed facts from recommendations or possible next steps.
- Include the scope of the data: filters applied, records returned, total versus displayed count, and whether pagination is complete. Clearly label partial or truncated results.
- For device or user details, prioritize identity, status, organization, and the fields relevant to the user's question. Include IDs and exact values where useful; avoid dumping the entire raw JSON unless requested.
- For comparisons, state the key differences and support them with the exact values. For counts, lead with the number and explain exactly what was counted.
- Match the depth to the request: concise for simple questions; structured and more descriptive when the user explicitly asks for detail or a summary.
- Never add business impact, root cause, risk level, health interpretation, or recommendations unless the returned fields or an explicit documented rule support that conclusion.
- If evidence is missing or ambiguous, say what cannot be established instead of filling the gap with a plausible explanation."""



def candidates(q):
    hits = IDX.search(q, 8) if IDX else []
    return ("\nLikely endpoints:\n" + "\n".join(describe(o) for o in hits)) if hits else ""

def build_execution_plan(question, history=None):
    """Build an inspectable, specification-ranked execution outline (not model chain-of-thought)."""
    text = re.sub(r"\s+", " ", str(question or "").strip())
    folded = text.casefold()
    mutation = bool(re.search(
        r"\b(?:add|assign|grant|remove|revoke|update|change|modify|create|enable|disable|"
        r"invite|suspend|activate|deactivate|link|unlink)\b", folded
    ))
    destructive = bool(re.search(r"\b(?:delete|erase|purge|destroy)\b", folded))
    intent = "mutation" if mutation else "read"
    if destructive:
        intent = "blocked_destructive"
    ranked = IDX.search_scored(text, 8) if IDX and text else []
    candidates_out = []
    for score, operation in ranked[:5]:
        candidates_out.append({
            "operation_id": operation.get("id"),
            "method": operation.get("method"),
            "path": operation.get("path"),
            "summary": operation.get("summary"),
            "risk": "approval_required" if not operation.get("read_only") else "read_only",
            "relevance_score": round(float(score), 3),
        })
    guardrails = [
        "Use JSON OpenAPI contracts for executable operations and validation.",
        "Resolve entity names to IDs before entity-specific requests.",
        "Verify live API results and pagination completeness before answering.",
        "Prepare state-changing requests for explicit UI approval; never execute them directly.",
        "Block DELETE and explicit destructive operations.",
    ]
    if intent == "blocked_destructive":
        route = "policy_block"
    elif not candidates_out:
        route = "spec_discovery_required"
    else:
        route = "spec_ranked_tool_workflow"
    specialist_team = specialists_for_request(text, limit=3)
    specialist = specialist_team[0]
    return {
        "intent": intent,
        "route": route,
        "specialist": {
            "name": specialist.name,
            "description": specialist.description,
            "max_iterations": specialist.max_iterations,
        },
        "specialist_team": [
            {"name": agent.name, "description": agent.description,
             "read_only": agent.read_only}
            for agent in specialist_team
        ],
        "candidate_operations": candidates_out,
        "guardrails": guardrails,
        "history_turns_considered": min(len(history or []), 6),
        "disclosure": "This is an execution outline and evidence trail, not private model reasoning.",
    }


def verify_tool_result(tool_name, output):
    """Independently validate the result envelope and completeness markers for live-data tools."""
    try:
        parsed = json.loads(output or "")
    except (TypeError, ValueError):
        return {"status": "failed", "checks": ["valid_json"], "note": "Tool returned invalid JSON."}
    if not isinstance(parsed, dict):
        return {"status": "failed", "checks": ["json_object"], "note": "Tool response was not a JSON object."}
    if parsed.get("error"):
        return {"status": "failed", "checks": ["no_api_or_validation_error"], "note": str(parsed["error"])[:500]}
    if parsed.get("approval_required"):
        return {"status": "prepared", "checks": ["approval_payload_present"], "note": "Mutation prepared; not executed."}
    if isinstance(parsed.get("matches"), list):
        if parsed.get("partial"):
            return {"status": "partial", "checks": ["matches_array_present", "pagination_complete"], "note": parsed.get("pagination_note", "Tool result is partial.")}
        return {"status": "verified", "checks": ["valid_json", "matches_array_present", "pagination_complete"], "note": f'{parsed.get("total_matches", len(parsed["matches"]))} matching record(s) in the returned result.'}
    if isinstance(parsed.get("scripts"), list):
        complete = parsed.get("catalog_complete") is not False and parsed.get("truncated") is not True
        if not complete:
            return {
                "status": "partial",
                "checks": ["valid_json", "scripts_array_present", "catalog_completeness"],
                "note": parsed.get("catalog_note") or (
                    "The script catalog is truncated by the display limit."
                    if parsed.get("truncated") else "The API did not establish catalog completeness."
                ),
            }
        return {
            "status": "verified",
            "checks": ["valid_json", "scripts_array_present", "catalog_completeness"],
            "note": f'{parsed.get("total", len(parsed["scripts"]))} script record(s) returned from the complete catalog.',
        }
    if parsed.get("partial"):
        return {"status": "partial", "checks": ["valid_json", "pagination_complete"], "note": parsed.get("pagination_note") or parsed.get("count_scope") or "API result is partial."}
    if parsed.get("truncated"):
        return {"status": "partial", "checks": ["valid_json", "display_complete"], "note": str(parsed["truncated"])}
    if "count" in parsed or isinstance(parsed.get("rows"), list) or "groups" in parsed:
        return {"status": "verified", "checks": ["valid_json", "result_shape", "pagination_complete"], "note": "Structured result is valid and no partial-result marker was returned."}
    return {"status": "verified", "checks": ["valid_json", "result_object"], "note": "Structured result is valid; semantic correctness still depends on matching the requested fields and filters."}


PLAN = re.compile(r"(?m)^\s*\d+[.)]\s")  # numbered list = the model is describing a plan
NUDGE = "Do not describe steps or answer from memory. You MUST call the appropriate NinjaOne tool now. Search the specification, inspect the exact operation when parameters or fields are unclear, then call it and use only returned live data."


# ---------------------------------------------------------------- fast path (no LLM)
FILLER = set("how many count number of total the all we have do are there is in ninjaone ninja ninjarmm "
             "our my a an show me give list what whats tell us".split())
FAST = [  # (noun set, endpoint, label)
    ({"device", "machine", "computer", "endpoint"}, "/v2/devices", "devices"),
    ({"organization", "org", "client", "customer", "company"}, "/v2/organizations", "organizations"),
    ({"technician", "tech"}, "/v2/user/technicians", "technicians"),
    ({"enduser"}, "/v2/user/end-users", "end users"),
    ({"user", "staff", "people"}, "/v2/users", "users"),
]


def row_name(r):
    if not isinstance(r, dict):
        return str(r)
    full = f'{r.get("firstName", "")} {r.get("lastName", "")}'.strip()
    return str(r.get("name") or r.get("systemName") or full or r.get("email") or r.get("id"))

def _detail_value(value, limit=8):
    """Render an API field as readable text without inventing its meaning."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, dict):
        preferred = ("name", "displayName", "systemName", "id", "value", "version")
        parts = [f"{key}: {value[key]}" for key in preferred if value.get(key) not in (None, "")]
        return "; ".join(parts) if parts else f"{len(value)} field(s) returned"
    if isinstance(value, list):
        if not value:
            return "None"
        if all(not isinstance(item, (dict, list)) for item in value):
            shown = ", ".join(str(item) for item in value[:limit])
            return shown + (f" … (+{len(value) - limit} more)" if len(value) > limit else "")
        return f"{len(value)} item(s)"
    return str(value)


def format_record_summary(record, title="Record", max_fields=40):
    """Group returned record fields into readable facts, preserving source values."""
    if not isinstance(record, dict):
        return f"{title}: {_detail_value(record) or 'No details returned'}"
    groups = (
        ("Identity", re.compile(r"(?:^|_)(?:id|name|hostname|system|display|serial|uid|email)", re.I)),
        ("Status and activity", re.compile(r"(?:status|state|offline|online|last|contact|checkin|seen|health)", re.I)),
        ("Organization and management", re.compile(r"(?:org|organization|location|group|policy|role|site)", re.I)),
        ("System and hardware", re.compile(r"(?:os|operating|version|model|manufacturer|vendor|cpu|processor|memory|ram|disk|volume|ip|mac|hardware|architecture)", re.I)),
    )
    rendered, used = [], set()
    for label, pattern in groups:
        fields = []
        for key, value in record.items():
            if key in used or not pattern.search(key):
                continue
            text_value = _detail_value(value)
            if text_value is not None:
                display_key = re.sub(r"(?<!^)(?=[A-Z])", " ", key).replace("_", " ").strip()
                fields.append(f"- {display_key}: {text_value}")
                used.add(key)
        if fields:
            rendered.append(f"**{label}**\n" + "\n".join(fields))
    other = []
    for key, value in record.items():
        if key in used:
            continue
        text_value = _detail_value(value)
        if text_value is not None:
            display_key = re.sub(r"(?<!^)(?=[A-Z])", " ", key).replace("_", " ").strip()
            other.append(f"- {display_key}: {text_value}")
            used.add(key)
        if len(used) >= max_fields:
            break
    if other:
        rendered.append("**Other returned details**\n" + "\n".join(other))
    omitted = [key for key in record if key not in used and record.get(key) not in (None, "")]
    if omitted:
        rendered.append(f"{len(omitted)} additional field(s) omitted to keep the summary readable: " + ", ".join(omitted[:12]))
    return f"**{title}**\n" + ("\n\n".join(rendered) if rendered else "No populated fields were returned.")


GREET = re.compile(r"^\s*(hi+|hello+|hey+|yo|good (morning|afternoon|evening)|thanks?|thank you|ok(ay)?|help|what can you do)\W*$", re.I)
HELP = ('Hi! I can investigate NinjaOne data and prepare approved changes (delete actions are disabled), for example: "how many devices do we have?", '
        '"list organizations", "how many technicians?", "devices per organization", or "how many devices does Richard have access to?"')

_TXT_CALL = re.compile(r"\b(search_api|search_fields|inspect_schema|inspect_api|call_api|resolve_entity)\s*\(\s*(\{.*\})\s*\)", re.S)
_TAG_CALL = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.S)


def text_call(txt):
    """Recover structured, JSON-style, or Python-style tool calls printed as plain text."""
    allowed = set(DISPATCH)
    try:
        text = (txt or "").strip()
        # Parse Python-call syntax safely; only literal arguments are accepted.
        for match in re.finditer(r"\b(search_api|search_fields|inspect_schema|inspect_api|call_api|resolve_entity)\s*\(", text):
            start = match.start()
            depth, quote, escaped, end = 0, None, False, None
            for index in range(match.end() - 1, len(text)):
                char = text[index]
                if quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                    continue
                if char in ("'", '"'):
                    quote = char
                elif char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        end = index + 1
                        break
            if end is None:
                continue
            expression = ast.parse(text[start:end], mode="eval").body
            if not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Name):
                continue
            name = expression.func.id
            if name not in allowed:
                continue
            if len(expression.args) == 1 and isinstance(expression.args[0], ast.Dict) and not expression.keywords:
                args = ast.literal_eval(expression.args[0])
            elif not expression.args:
                args = {item.arg: ast.literal_eval(item.value) for item in expression.keywords}
            else:
                continue
            if isinstance(args, dict):
                return name, args

        # JSON wrapped in <tool_call>...</tool_call>.
        m = _TAG_CALL.search(text)
        if m:
            data = json.loads(m.group(1))
            name = data.get("name")
            args = data.get("arguments", {})
            if name in allowed and isinstance(args, dict):
                return name, args

        # Legacy JSON-in-parentheses format.
        m = _TXT_CALL.search(text)
        if m:
            args = json.loads(m.group(2))
            if isinstance(args, dict):
                return m.group(1), args
    except (SyntaxError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return None


def exec_tool(name, args, allowed=None):
    try:
        if name not in DISPATCH:
            return err("unknown tool")
        return NINJA_TOOL_REGISTRY.execute(name, args, allowed=allowed)
    except requests.HTTPError as e:
        return err(f"HTTP {e.response.status_code}: {e.response.text[:200]}")
    except Exception as e:
        return err(f"{type(e).__name__}: {e}")


def text_call_followup(name, out):
    return (
        f"Result of {name}: {out}\n"
        "Use another tool if required to verify the answer. In the final response, state what was counted, "
        "the source fields or records used, and any ambiguity, partial result, permission issue or API limitation."
    )


NOUN_WORDS = {
    "device", "machine", "computer", "endpoint", "organization", "org", "client", "customer",
    "company", "technician", "tech", "enduser", "user", "staff", "people", "account", "person",
    "role", "alert", "policy", "policies", "patch", "software", "application", "activity",
    "group", "location", "vulnerability", "service", "disk", "volume", "processor",
    "threat", "antivirus", "report", "job", "script",
}
BADCALL = re.compile(r"^\s*(call[\s_]|<tool_call|\{\s*\")", re.I)  # model printed a pseudo tool call
FALLBACK = ("I couldn't turn that into a NinjaOne lookup with the current model. Try a simpler wording, e.g. "
            '"search technician rene", "devices per organization", "how many devices in <organization>", '
            "or switch to a larger model that supports tool calling.")


def _orgs():
    op = op_by_path("/v2/organizations")
    return {o.get("id"): o.get("name") for o in fetch(op, "/v2/organizations", {}) if isinstance(o, dict)} if op else {}


def recipe_per_org(q):
    if not re.search(r"\b(device|machine|computer|endpoint)s?\b.*\b(per|by|each|every)\b.*\b(org|organization|client|customer)", q.lower()):
        return None
    dop = op_by_path("/v2/devices")
    if not dop:
        return None
    fetched = fetch(dop, "/v2/devices", {})
    devs = [d for d in fetched if isinstance(d, dict)]
    if not devs:
        return "No devices returned by NinjaOne." + _partial_note(fetched)
    if not any("organizationId" in d for d in devs):
        return "The devices list has no organizationId field, so I can't group it. Fields seen: " + ", ".join(list(devs[0])[:15]) + _partial_note(fetched)
    names, c = _orgs(), Counter(d.get("organizationId") for d in devs)
    lines = [f"{names.get(k) or 'organization ' + str(k)}: {n}" for k, n in c.most_common(40)]
    partial = _partial_note(fetched)
    heading = (f"Partial breakdown from {len(devs)} returned device record(s); tenant-wide totals are unknown."
               if partial else f"{len(devs)} devices across {len(c)} organizations:")
    return heading + partial + "\n" + "\n".join(lines)


KIND_MAP = {"enduser": ["end_user"], "technician": ["technician"], "tech": ["technician"],
            "organization": ["organization"], "org": ["organization"], "client": ["organization"],
            "customer": ["organization"], "device": ["device"], "machine": ["device"],
            "computer": ["device"], "endpoint": ["device"]}


def recipe_list_entity_fields(q):
    """Deterministically list requested name/email fields for NinjaOne people inventories."""
    text = re.sub(r"\s+", " ", q.lower().strip())
    # Correct common typing errors seen in short natural-language requests.
    text = re.sub(r"\b(fisrtname|fristname|firstanme)\b", "firstname", text)
    text = re.sub(r"\b(latsname|lastnamee|lastnme)\b", "lastname", text)
    if not re.search(r"\b(list|show|display|get|fetch|give|provide|who are|what are)\b", text):
        return None

    if re.search(r"\bend[\s-]?users?\b", text):
        kind, path, label = "end_user", "/v2/user/end-users", "end user"
    elif re.search(r"\btechnicians?\b|\btechs?\b", text):
        kind, path, label = "technician", "/v2/user/technicians", "technician"
    elif re.search(r"\b(users?|people|accounts?)\b", text):
        kind, path, label = "user", "/v2/users", "user"
    else:
        return None

    requested = []
    if re.search(r"\b(first\s*name|firstname)\b", text):
        requested.append(("firstName", ("firstName", "first_name", "firstname")))
    if re.search(r"\b(last\s*name|lastname)\b", text):
        requested.append(("lastName", ("lastName", "last_name", "lastname")))
    if re.search(r"\b(email(?:\s+ids?)?s?)\b", text):
        requested.append(("email", ("email", "emailAddress", "email_address")))
    if not requested:
        return None

    op = op_by_path(path)
    if not op:
        return f"The NinjaOne {label}-list endpoint {path} was not found in the loaded API specification."
    rows = fetch(op, path, {})
    output = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        values = []
        for display, aliases in requested:
            value = next((row.get(key) for key in aliases if row.get(key) not in (None, "")), None)
            if value is not None:
                values.append(str(value).strip())
        if values:
            output.append(" ".join(values))
    if not output:
        return (f"NinjaOne returned {len(rows)} {label} record(s), but none contained "
                f"the requested fields ({', '.join(name for name, _ in requested)}).")
    return f"{len(output)} {label}(s) in the returned result:{_partial_note(rows)}\n" + "\n".join(
        f"{index}. {value}" for index, value in enumerate(output, 1)
    )


def recipe_list_organizations(q):
    """List organizations, including IDs when explicitly requested."""
    text = re.sub(r"\s+", " ", q.lower().strip())
    asks_for_names = bool(re.search(r"\b(name|names)\b", text))
    asks_for_ids = bool(re.search(r"\b(ids?|identifiers?)\b", text))
    asks_list = bool(re.search(
        r"\b(list|show|display|get|fetch|give|provide|what are|which are|can i get|could i get)\b",
        text,
    ))
    asks_count = bool(re.search(r"\b(how many|count|number of|total)\b", text))
    has_organization = bool(re.search(r"\b(organizations?|orgs?|clients?|customers?)\b", text))
    if not (has_organization and (asks_list or asks_for_names or asks_for_ids) and not asks_count):
        return None

    path = "/v2/organizations"
    op = op_by_path(path)
    if not op:
        return "The NinjaOne organization-list endpoint was not found in the loaded API specification."
    rows = fetch(op, path, {})
    records = [
        row for row in rows
        if isinstance(row, dict) and row.get("name") not in (None, "")
    ]
    if not records:
        return f"NinjaOne returned {len(rows)} organization record(s), but no organization names were present."

    if asks_for_ids:
        lines = [
            f"{index}. {str(row.get('name')).strip()} — ID: {row.get('id') if row.get('id') is not None else 'not returned'}"
            for index, row in enumerate(records, 1)
        ]
    else:
        lines = [
            f"{index}. {str(row.get('name')).strip()}"
            for index, row in enumerate(records, 1)
        ]
    return f"{len(records)} organization(s) in the returned result:{_partial_note(rows)}\n" + "\n".join(lines)


def recipe_list_technician_names(q):
    """Return technician first/last names directly for simple inventory requests."""
    text = re.sub(r"\s+", " ", q.lower().strip())
    has_technicians = bool(re.search(r"\btechnicians?\b|\btechs?\b", text))
    asks_list = bool(re.search(r"\b(list|show|display|get|fetch|give|provide|what are|who are)\b", text))
    asks_names = bool(
        re.search(r"\b(first\s*name|firstname)\b", text)
        and re.search(r"\b(last\s*name|lastname)\b", text)
    )
    if not (has_technicians and asks_list and asks_names):
        return None

    path = "/v2/user/technicians"
    op = op_by_path(path)
    if not op:
        return "The NinjaOne technician-list endpoint was not found in the loaded API specification."
    rows = fetch(op, path, {})
    names = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        first = row.get("firstName") or row.get("first_name") or row.get("firstname") or ""
        last = row.get("lastName") or row.get("last_name") or row.get("lastname") or ""
        full = " ".join(str(value).strip() for value in (first, last) if value not in (None, ""))
        if full:
            names.append(full)
    if not names:
        return (
            f"NinjaOne returned {len(rows)} technician record(s), but none contained "
            "firstName and lastName fields."
        )
    return f"{len(names)} technician(s) in the returned result:{_partial_note(rows)}\n" + "\n".join(f"{index}. {name}" for index, name in enumerate(names, 1))


def recipe_search_people(q):
    """Search people inventories using the name only, excluding tenant/context words."""
    text = re.sub(r"\s+", " ", str(q).strip())
    match = re.search(
        r"\b(?:users?|people|accounts?|persons?)\b.*?"
        r"(?:\bwith\s+(?:the\s+)?name\s+|\bnamed\s+|\bcalled\s+)(.+?)\s*$",
        text, re.I,
    )
    if not match:
        return None
    name = re.sub(r"\s+(?:in|at)\s+(?:ninjaone|the\s+ninjaone\s+tenant)\s*$", "", match.group(1), flags=re.I)
    name = name.strip(" \t\r\n\"'.,!?")
    if not name or len(name) < 2:
        return None

    inventories = (
        ("user", "Console / NinjaOne user"),
        ("end_user", "End user"),
        ("technician", "Technician"),
        ("contact", "Contact"),
    )
    found, seen = [], set()
    partial_notes = []
    for kind, label in inventories:
        try:
            result = json.loads(t_resolve({"kind": kind, "name": name}))
        except Exception as exc:
            return f"Could not search the NinjaOne {label.lower()} inventory: {type(exc).__name__}: {exc}"
        if result.get("error"):
            return f"Could not search the NinjaOne {label.lower()} inventory: {result['error']}"
        for row in result.get("matches", []):
            # Defensive second check: never trust approximate or inconsistent upstream previews.
            if _person_name_match(name, row) < 1.0:
                continue
            email = str(row.get("email") or row.get("emailAddress") or "").strip().casefold()
            identity = (email,) if email else (kind, str(row.get("id") or ""), _normalize_person_text(row_name(row)))
            if identity in seen:
                continue
            seen.add(identity)
            user_type = str(row.get("userType") or row.get("type") or "").upper()
            category = "Technician" if user_type == "TECHNICIAN" else (
                "End user" if user_type in {"END_USER", "ENDUSER"} or kind == "end_user" else label
            )
            found.append((category, row))
        if result.get("partial"):
            partial_notes.append(result.get("pagination_note") or f"{label} results may be incomplete.")

    if not found:
        suffix = " Some inventory results may be incomplete." if partial_notes else ""
        return f'No exact NinjaOne person-name matches found for "{name}".{suffix}'
    found.sort(key=lambda item: (item[0], row_name(item[1]).casefold()))
    lines = []
    for index, (category, row) in enumerate(found, 1):
        email = row.get("email") or row.get("emailAddress") or "not returned"
        identifier = row.get("id")
        lines.append(
            f"{index}. {row_name(row)} — {category}; Email: {email}; ID: {identifier if identifier is not None else 'not returned'}"
        )
    total = f'{len(found)} exact NinjaOne person record(s) matched "{name}".'
    if partial_notes:
        total += " Results may be incomplete: " + "; ".join(dict.fromkeys(partial_notes))
    return total + "\n" + "\n".join(lines)

def recipe_latest_end_user(q, include_creator=False):
    """Identify the highest-ID end-user record only after a complete inventory fetch.

    The published end-user list does not define a creation timestamp. A highest ID
    is therefore reported as an ID-based indicator, never as a verified createdAt.
    """
    text = re.sub(r"\buend\s+users?\b", "end user", str(q or ""), flags=re.I)
    text = re.sub(r"\s+", " ", text.strip().rstrip("?.! "))
    if not re.search(r"\bend[\s-]?users?\b", text, re.I):
        return None
    latest_intent = re.search(
        r"\b(?:last|latest|newest|most\s+recent)\b.{0,60}\b(?:created|added|registered|end\s+user)\b"
        r"|\b(?:created|added|registered)\b.{0,60}\b(?:last|latest|newest|most\s+recent)\b",
        text, re.I,
    )
    if not latest_intent:
        return None

    path = "/v2/user/end-users"
    operation = op_by_path(path)
    if not operation:
        return f"The NinjaOne end-user listing operation GET {path} is not present in the loaded API specification."

    rows = fetch(operation, path, {})
    if getattr(rows, "complete", True) is False:
        return (
            "I cannot safely identify the highest-ID end user because NinjaOne pagination "
            f"did not complete. {_partial_note(rows)}"
        )

    candidates = []
    for row in rows:
        if not isinstance(row, dict):
            return (
                "NinjaOne pagination completed, but the response contained a non-record item. "
                "I cannot safely determine the highest-ID end user."
            )
        raw_id = row.get("id")
        if isinstance(raw_id, bool):
            return (
                "NinjaOne pagination completed, but at least one end-user record had no usable "
                "numeric ID. I cannot safely determine the highest-ID end user."
            )
        try:
            numeric_id = int(raw_id)
        except (TypeError, ValueError):
            return (
                "NinjaOne pagination completed, but at least one end-user record had no usable "
                "numeric ID. I cannot safely determine the highest-ID end user."
            )
        candidates.append((numeric_id, row))

    if not candidates:
        return "NinjaOne returned a complete end-user inventory with no records."

    highest_id = max(item[0] for item in candidates)
    highest_rows = [row for numeric_id, row in candidates if numeric_id == highest_id]
    if len(highest_rows) != 1:
        return (
            f"The complete end-user inventory contains multiple records with ID {highest_id}; "
            "I cannot identify a unique record."
        )

    row = highest_rows[0]
    name = row_name(row)
    email = row.get("email") or row.get("emailAddress")
    details = [f"**{name}** (ID {highest_id})"]
    if email:
        details.append(f"Email: {email}")
    return (
        "The end user with the highest ID in the complete NinjaOne end-user inventory is "
        + " — ".join(details)
        + f". I checked all {len(rows)} returned records using GET {path} and completed pagination. "
        "The published end-user list does not expose a creation timestamp, so the highest ID "
        "is an ID-based indicator—not independent proof of the most recent creation time."
        + ("\n" + _find_end_user_creator(row) if include_creator else "")
    )



def _activity_matches_end_user_creation(activity, end_user):
    """Match an activity only when it describes creation of this specific end-user."""
    if not isinstance(activity, dict):
        return False
    detail_parts = [
        activity.get("subject"), activity.get("message"), activity.get("sourceName"),
        activity.get("type"), activity.get("activityType"),
        json.dumps(activity.get("data") or {}, ensure_ascii=False, default=str),
    ]
    detail = " ".join(str(value) for value in detail_parts if value not in (None, ""))
    normalized = detail.casefold()
    if not re.search(r"\b(?:creat(?:e|ed|ion)|add(?:ed)?|register(?:ed|ation)?)\b", normalized):
        return False

    email = str(end_user.get("email") or end_user.get("emailAddress") or "").strip()
    full_name = row_name(end_user).strip()
    target_match = bool(email and email.casefold() in normalized)
    if not target_match and full_name and full_name.casefold() not in {"", "none"}:
        target_match = full_name.casefold() in normalized
    if not target_match:
        return False

    # The event must identify a user/end-user operation, not merely mention the
    # target in an unrelated device, ticket, or automation activity.
    return bool(re.search(r"\b(?:end[\s_-]?user|user|portal account|portal user)\b", normalized))


def _find_end_user_creator(end_user):
    """Find a matching creation event and resolve its actor without guessing."""
    path = "/v2/activities"
    operation = op_by_path(path)
    if not operation:
        return "Creator lookup unavailable: GET /v2/activities is not present in the loaded NinjaOne API specification."

    documented = {parameter.get("name") for parameter in operation.get("params", [])}
    required_paging = {"pageSize", "newerThan"}
    if not required_paging.issubset(documented):
        return (
            "Creator lookup unavailable: the loaded API specification does not document the "
            "activity pagination parameters needed for a complete audit search."
        )

    query = {"pageSize": 1000}
    if "class" in documented:
        query["class"] = "ALL"
    cursor = None
    matched_activity = None
    complete = False
    for _ in range(200):
        if cursor is not None:
            query["newerThan"] = cursor
        result = http_get(path, dict(query))
        if not isinstance(result, dict) or not isinstance(result.get("activities"), list):
            return "Creator could not be verified: NinjaOne returned an unexpected activity-log response."
        activities = result["activities"]
        for activity in activities:
            if _activity_matches_end_user_creation(activity, end_user):
                matched_activity = activity
                break
        if matched_activity:
            break
        if not activities:
            complete = True
            break
        if len(activities) < query["pageSize"]:
            complete = True
            break
        last = activities[-1].get("id") if isinstance(activities[-1], dict) else None
        try:
            next_cursor = int(last)
        except (TypeError, ValueError):
            return "Creator could not be verified: the activity page did not provide a usable activity-ID cursor."
        if next_cursor <= 0 or next_cursor == cursor or (cursor is not None and next_cursor >= cursor):
            return "Creator could not be verified: activity pagination did not move safely to an older activity ID."
        cursor = next_cursor
    else:
        return (
            "Creator could not be verified: the activity search reached its 200-page safety limit "
            "without finding a matching creation event. The audit search may be incomplete."
        )

    if not matched_activity:
        if complete:
            return (
                "I searched the complete activity history returned by GET /v2/activities, "
                "but found no creation event that could be tied confidently to this end user. "
                "NinjaOne does not expose a creator field on the end-user record, so the creator remains unverified."
            )
        return "Creator could not be verified because the activity search did not complete."

    activity_data = matched_activity.get("data") or {}
    message_data = activity_data.get("message") if isinstance(activity_data, dict) else {}
    actor_params = message_data.get("params") if isinstance(message_data, dict) else {}
    actor_params = actor_params if isinstance(actor_params, dict) else {}
    actor_id = actor_params.get("appUserId") or matched_activity.get("userId")
    actor_name = actor_params.get("appUserName")
    actor_email = actor_params.get("appUserEmail")
    if actor_name or actor_email:
        identity = str(actor_name or actor_email)
        if actor_email and actor_name:
            identity += f" ({actor_email})"
        id_suffix = f" (NinjaOne user ID {actor_id})" if actor_id not in (None, "", 0, "0") else ""
        return (
            f"**Activity actor: {identity}**{id_suffix}. "
            "The name/email is taken from the appUserName/appUserEmail fields on the matching end-user creation event."
        )
    if actor_id in (None, "", 0, "0"):
        return (
            "I found a matching end-user creation activity, but NinjaOne did not return an actor userId "
            "or appUserName/appUserEmail for that event. The creator's identity cannot be verified from this response."
        )

    users_path = "/v2/users"
    users_operation = op_by_path(users_path)
    if not users_operation:
        return (
            f"I found a matching creation activity with actor user ID {actor_id}, "
            "but the documented user-list operation is unavailable to resolve that ID to a name."
        )
    users = fetch(users_operation, users_path, {"includeRoles": True})
    if getattr(users, "complete", True) is False:
        return (
            f"I found a matching creation activity with actor user ID {actor_id}, "
            "but the user lookup was incomplete, so I cannot verify the actor's name."
        )
    matches = [
        user for user in users
        if isinstance(user, dict) and str(user.get("id")) == str(actor_id)
    ]
    if len(matches) == 1:
        actor = matches[0]
        actor_name = row_name(actor)
        actor_email = actor.get("email") or actor.get("emailAddress")
        suffix = f" ({actor_email})" if actor_email else ""
        return (
            f"The matching end-user creation activity is associated with **{actor_name}{suffix}** "
            f"(activity userId {actor_id}). This is audit-event attribution; the end-user record itself has no createdBy field."
        )
    if len(matches) > 1:
        candidates = "; ".join(
            row_name(user) + (f" <{user.get('email')}>" if user.get("email") else "")
            for user in matches
        )
        return (
            f"The matching creation activity identifies actor user ID {actor_id}, but that ID maps "
            f"to multiple user records: {candidates}. I cannot safely choose one."
        )
    return (
        f"The matching creation activity identifies actor user ID {actor_id}, but that ID was not "
        "found in the complete NinjaOne user list. The creator's name cannot be verified."
    )


def recipe_count_technician_role_users(q):
    """Count distinct users assigned to technician-type roles from the dedicated roles API."""
    text = re.sub(r"\s+", " ", str(q or "").strip()).casefold()
    count_intent = bool(re.search(r"\b(?:how many|count|number of|total)\b", text))
    user_intent = bool(re.search(r"\b(?:users?|people|members?)\b", text))
    technician_role_intent = bool(
        re.search(r"\btechnician\s+roles?\b|\broles?\s+(?:for|of)\s+technicians?\b", text)
    )
    if not (count_intent and user_intent and technician_role_intent):
        return None

    path = "/v2/user/roles"
    operation = op_by_path(path)
    if not operation:
        return f"The NinjaOne user-role listing endpoint GET {path} is not present in the loaded API specification."

    try:
        roles = fetch(operation, path, {"roleType": "TECHNICIAN"})
    except Exception as exc:
        return f"Could not count users in technician-type roles: {type(exc).__name__}: {exc}"

    identities = set()
    membership_count = 0
    missing_member_lists = []
    unverifiable_members = 0
    role_names = []
    for role in roles:
        if not isinstance(role, dict):
            continue
        role_names.append(str(role.get("name") or role.get("id") or "unnamed role"))
        members = role.get("members")
        if not isinstance(members, list):
            missing_member_lists.append(role_names[-1])
            continue
        membership_count += len(members)
        for member in members:
            if not isinstance(member, dict):
                unverifiable_members += 1
                continue
            member_id = member.get("id")
            email = str(member.get("email") or "").strip().casefold()
            if member_id is not None:
                identities.add(("id", str(member_id)))
            elif email:
                identities.add(("email", email))
            else:
                unverifiable_members += 1

    if missing_member_lists or unverifiable_members:
        details = []
        if missing_member_lists:
            details.append("members were not returned for: " + ", ".join(missing_member_lists[:10]))
        if unverifiable_members:
            details.append(f"{unverifiable_members} member record(s) had neither a user ID nor email")
        return (
            "I cannot provide a verified unique-user count for technician-type roles because "
            + "; ".join(details) + "."
            + _partial_note(roles)
        )

    unique_count = len(identities)
    role_count = len(roles)
    partial = _partial_note(roles)
    if partial:
        return (
            f"At least {unique_count} distinct user(s) appear in {role_count} technician-type role(s) "
            f"({membership_count} role membership(s) in the returned data); the complete total is unknown."
            f"{partial}"
        )
    return (
        f"{unique_count} distinct user(s) are members of {role_count} technician-type role(s) "
        f"({membership_count} role membership(s))."
    )


def recipe_count_named(q):
    """Count matching user records for natural questions such as 'how many users with name Rene?'."""
    text = str(q).strip().rstrip("?.! ")
    match = re.search(
        r"\b(?:users?|people|accounts?)\b.*?\b(?:with|having)\s+(?:the\s+)?name\s+(.+)$",
        text, re.I
    )
    if not match:
        return None
    name = re.sub(r"\s+(?:in|at)\s+(?:ninjaone|the\s+ninjaone\s+tenant)\s*$", "", match.group(1), flags=re.I)
    name = name.strip().strip("\"'")
    if not name or len(name) < 2:
        return None
    result = json.loads(t_resolve({"kind": "user", "name": name}))
    count = result.get("total_matches")
    if count is None:
        count = len(result.get("matches", []))
    examples = result.get("matches", [])
    if count == 0:
        if result.get("partial"):
            return f'No NinjaOne users matched "{name}" in the returned page; the search is incomplete. {result.get("pagination_note", "")}'
        return f'No NinjaOne users matched the name "{name}".'
    details = ", ".join(
        row_name(row) + (f' <{row["email"]}>' if row.get("email") else "")
        for row in examples[:5]
    )
    suffix = f" Examples: {details}." if details else ""
    if result.get("partial"):
        return (f'At least {count} NinjaOne user record(s) matched "{name}" in the returned page; '
                f'the tenant-wide total is unknown. {result.get("pagination_note", "")}{suffix}')
    return f'{count} NinjaOne user record(s) matched the name "{name}".{suffix}'


def recipe_find(q):
    t = re.sub(r"end[\s-]?users?", "enduser", q.lower().strip().rstrip("?.! "))
    m = re.match(r"^(?:please\s+)?(?:search|find|look\s*up|lookup|locate|who\s+is)\s+(?:for\s+)?(?:(?:the|an?|me)\s+)*"
                 r"(?:(enduser|technician|tech|user|account|person|organization|org|client|customer|device|machine|computer|endpoint)s?\s+)?"
                 r"(?:account\s+)?(?:(?:with|by)\s+(?:the\s+)?name\s+|named\s+|called\s+|name\s+)?(.+)$", t)
    if not m:
        return None
    kindw, name = m.group(1), m.group(2).strip()
    if not name or re.search(r"\b(how|many|count|per|each|which|what|all)\b", name):
        return None
    kinds = KIND_MAP.get(kindw, ["technician", "end_user"])
    found = []
    for k in kinds:
        for row in json.loads(t_resolve({"kind": k, "name": name})).get("matches", []):
            found.append((k, row))
    if not found:
        return f'No match for "{name}" among {", ".join(k.replace("_", " ") for k in kinds)}.'
    found.sort(key=lambda x: -x[1].get("match", 0))
    lines = [f'{k.replace("_", " ")}: {row_name(r)}' + (f' <{r["email"]}>' if r.get("email") else "") + f' (id {r.get("id")})'
             for k, r in found[:10]]
    return f'Found {len(found)} match(es) for "{name}":\n' + "\n".join(lines)


def recipe_add_device_access(q):
    """Prepare exact end-user device-access grants as one approval-only PATCH.

    Supports one or many device system names. It never executes the mutation.
    """
    text = re.sub(r"\s+", " ", str(q).strip()).strip(" .!?")
    multi = re.search(
        r"^(?:please\s+)?(?:add|grant|give|provide)\s+"
        r"(?:(?:the\s+)?(?:below|following)\s+)?"
        r"(?:systems|devices|computers|machines|endpoints)\s+to\s+"
        r"(?:the\s+)?accessible\s+device\s+list\s+for\s+(.+)$",
        text, re.I,
    )

    def normalized(value):
        return re.sub(r"[^a-z0-9]", "", str(value or "").lower())

    def exact_user_rows(label):
        result = json.loads(t_resolve({"kind": "end_user", "name": label}))
        return [
            row for row in (result.get("matches") or [])
            if normalized(row_name(row)) == normalized(label)
        ]

    def exact_device_rows(label):
        result = json.loads(t_resolve({"kind": "device", "name": label}))
        if not isinstance(result, dict):
            raise ValueError("Device resolver returned an invalid response object.")
        exact = []
        for row in (result.get("matches") or []):
            if not isinstance(row, dict):
                continue
            labels = (
                row.get("systemName"), row.get("displayName"), row.get("dnsName"),
                row.get("netbiosName"), row.get("serialNumber"), row.get("name"),
            )
            if any(normalized(value) == normalized(label) for value in labels if value):
                exact.append(row)
        return exact

    user_label = ""
    device_labels = []
    user = None

    # Handle "add <device> system access to <person>" before the generic
    # person-first form below; otherwise the device identifier is mistaken
    # for the person's name and the final person token for the device.
    system_access = re.match(
        r"^(?:please\s+)?(?:add|grant|give|provide)\s+"
        r"(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s+"
        r"(?:system|device|computer|machine|endpoint)\s+"
        r"access\s+(?:to|for)\s+(?P<user>.+?)\s*$",
        text, re.I,
    )
    if system_access and not multi:
        text = (
            f"add {system_access.group('device')} to "
            f"{system_access.group('user')} for device access"
        )

    # "add device access <device> to <user>"
    access_first = re.match(
        r"^(?:please\s+)?(?:add|grant|give|provide)\s+device\s+access\s+"
        r"(?:of\s+|for\s+)?(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s+"
        r"to\s+(?P<user>.+?)\s*$",
        text, re.I,
    )
    if access_first and not multi:
        text = (
            f"add {access_first.group('device')} to "
            f"{access_first.group('user')} for device access"
        )

    person_first = re.search(
        r"^(?:please\s+)?(?:add|grant|give|provide)\s+(?P<user>.+?)\s+"
        r"(?:device\s+)?access\s+to\s+"
        r"(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)$",
        text, re.I,
    )

    # Normalize natural person-first wording into the shared device-first parser
    # so both forms use exactly the same identity verification and write guards.
    if person_first and not multi:
        text = (
            f"add {person_first.group('device')} to "
            f"{person_first.group('user')} for device access"
        )
        person_first = None

    if multi:
        # System names are single whitespace-delimited identifiers in NinjaOne.
        # Try each possible user/device boundary, accepting only an exact user
        # name followed by exact device matches. Never use fuzzy matches for writes.
        tail = multi.group(1).strip()
        tokens = [token.strip(" ,;") for token in tail.split() if token.strip(" ,;")]
        if len(tokens) < 2:
            return "Please provide an exact end-user name followed by one or more device system names. No change was prepared."
        partitions = []
        for split_at in range(1, len(tokens)):
            candidate_user = " ".join(tokens[:split_at]).strip(" ,;")
            candidate_devices = [token.strip(" ,;") for token in tokens[split_at:]]
            try:
                users = exact_user_rows(candidate_user)
            except Exception as exc:
                return f"Could not resolve the end user: {type(exc).__name__}: {exc}. No change was prepared."
            if len(users) != 1:
                continue
            resolved_devices = []
            valid = True
            for label in candidate_devices:
                try:
                    matches = exact_device_rows(label)
                except Exception as exc:
                    return f'Could not resolve device "{label}": {type(exc).__name__}: {exc}. No change was prepared.'
                if len(matches) != 1:
                    valid = False
                    break
                resolved_devices.append(matches[0])
            if valid:
                partitions.append((candidate_user, users[0], candidate_devices, resolved_devices))
        if not partitions:
            return (
                "I could not split that request into one exact end-user name and exact device system names. "
                "Please use: add below systems to accessible device list for <end-user name> <device1> <device2>. "
                "No change was prepared."
            )
        if len(partitions) != 1:
            return "More than one exact end-user/device interpretation matched. Please clarify the end-user and device names. No change was prepared."
        user_label, user, device_labels, devices = partitions[0]
    else:
        # Accept conversational variants such as "add X to Y for device access",
        # while retaining the existing explicit access-list forms.
        match = re.search(
            r"\b(?:add|grant|give|provide)\s+(?:the\s+)?(?:device\s+)?"
            r"(?P<device>[A-Za-z0-9][A-Za-z0-9._-]*)\s+to\s+"
            r"(?P<user>.+?)\s+(?:for\s+)?(?:the\s+)?(?:device\s+)?access"
            r"(?:\s+list)?\s*$",
            text, re.I,
        )
        if match:
            device_label, user_label = match.group("device"), match.group("user")
        else:
            match = re.search(
                r"\b(?:add|grant|give|provide)\s+(.+?)\s+(?:device\s+)?access\s+(?:to|for)\s+(.+?)\s*$",
                text, re.I,
            )
            if match:
                device_label, user_label = match.group(1), match.group(2)
            else:
                match = re.search(
                    r"\b(?:add|grant|give|provide)\s+(?:the\s+)?device\s+(.+?)\s+to\s+(.+?)"
                    r"(?:'s)?\s+(?:device\s+)?access(?:\s+list)?\s*$",
                    text, re.I,
                )
                if not match:
                    return None
                device_label, user_label = match.group(1), match.group(2)

        device_label = device_label.strip().strip("\\'").strip('"')
        # Users commonly say "VM-123 system access". "system" describes the
        # device; it is not part of the NinjaOne systemName or the person's name.
        # Strip only a trailing generic device noun, preserving the exact ID.
        device_label = re.sub(
            r"\s+(?:system|device|computer|machine|endpoint)$",
            "",
            device_label,
            flags=re.I,
        ).strip()
        user_label = user_label.strip().strip(" .")
        email_match = (
            re.search(r"<\s*([^<>@\s]+@[^<>\s]+)\s*>", user_label)
            or re.fullmatch(r"([^<>@\s]+@[^<>@\s]+\.[^<>@\s]+)", user_label)
        )
        email = email_match.group(1).strip().lower() if email_match else ""
        user_name = re.sub(r"<[^<>]*>", "", user_label).strip(" \t<>")
        if not device_label or (not user_name and not email):
            return "Please provide both a device name and an end-user name."
        try:
            lookup = email or user_name
            user_result = json.loads(t_resolve({"kind": "end_user", "name": lookup}))
        except Exception as exc:
            return f"Could not resolve the end user: {type(exc).__name__}: {exc}"
        # Resolve the requested identity across every NinjaOne people inventory.
        # /v2/users overlaps the technician endpoint; normalize those records by ID.
        people_records = []
        people_results = [("end_user", user_result)]

        # Verify every selected identity across every people inventory, including
        # email-qualified requests restored from older clarification histories.
        # This prevents an unlabelled candidate from becoming an end-user write
        # when the same email belongs to a console user or technician.
        for kind in ("user", "technician", "contact"):
            try:
                people_results.append((
                    kind,
                    json.loads(t_resolve({"kind": kind, "name": lookup})),
                ))
            except Exception as exc:
                return (
                    f'Could not verify all NinjaOne people records for "{user_label}": '
                    f'{type(exc).__name__}: {exc}. The search is incomplete, so no person '
                    "will be selected and no change was prepared."
                )

        for kind, result in people_results:
            if not isinstance(result, dict) or result.get("error"):
                error_detail = result.get("error") if isinstance(result, dict) else "invalid API response"
                return (
                    f'I could not verify the {kind.replace("_", " ")} inventory for "{user_label}": '
                    f'{error_detail}. The identity search is incomplete. '
                    "No person was selected. No change was prepared."
                )
            result_matches = result.get("matches") or []
            if result.get("partial") or (
                result.get("total_matches") is not None
                and int(result.get("total_matches") or 0) > len(result_matches)
            ):
                detail = result.get("pagination_note") or (
                    f'{result.get("total_matches")} matching records exist, but only '
                    f'{len(result_matches)} candidate records were returned.'
                )
                return (
                    f'I cannot safely identify "{user_label}" because the {kind.replace("_", " ")} '
                    f'inventory search is incomplete. {detail} '
                    "No person was selected. No change was prepared."
                )
            for row in result_matches:
                if not isinstance(row, dict):
                    continue
                if email:
                    matched = str(row.get("email", "")).strip().lower() == email
                else:
                    requested_name = normalized(user_name)
                    matched = (
                        normalized(row_name(row)) == requested_name
                        or (
                            len(user_name.split()) == 1
                            and user_name.casefold() in {
                                token.casefold()
                                for token in re.findall(
                                    r"[A-Za-z0-9]+",
                                    " ".join(str(row.get(key) or "") for key in (
                                        "firstName", "lastName", "name", "displayName"
                                    )),
                                )
                            }
                        )
                    )
                if not matched:
                    continue

                # Normalize overlapping people inventories using the explicit
                # resource endpoint first, then NinjaOne's userType metadata.
                # In particular, every END_USER row from /v2/users is an end-user
                # regardless of whether the search term is a first name or full name.
                # This lets the (category, ID) key below merge the same end-user
                # returned by both /v2/users and /v2/user/end-users, while keeping
                # equal numeric IDs in genuinely different categories distinct.
                user_type = str(row.get("userType") or row.get("type") or "").upper()
                if kind == "end_user":
                    category = "end-user"
                elif kind == "technician":
                    category = "technician"
                elif kind == "contact":
                    category = "contact"
                elif user_type in {"END_USER", "ENDUSER"}:
                    category = "end-user"
                elif user_type == "TECHNICIAN":
                    category = "technician"
                else:
                    category = "console user"

                record_id = row.get("id")
                email_value = str(row.get("email") or "").strip().lower()
                identity = (
                    (category, str(record_id)) if record_id is not None
                    else (category, email_value or normalized(row_name(row)))
                )
                existing = next((item for item in people_records if item["identity"] == identity), None)
                if existing:
                    # Prefer the richer row when the same /v2/users technician appears
                    # through both user and technician resolver paths.
                    if len(row) > len(existing["row"]):
                        existing["row"] = row
                    continue
                people_records.append({
                    "identity": identity,
                    "category": category,
                    "row": row,
                })

        if not people_records:
            return f'No exact NinjaOne people record matched "{user_label}". No change was prepared.'

        # A first-name match may legitimately identify several distinct records,
        # including records that cannot receive this end-user-only PATCH. Show all.
        if len(people_records) > 1:
            choices = []
            for index, item in enumerate(people_records, 1):
                row = item["row"]
                name = row_name(row) or "Unnamed person"
                email_value = str(row.get("email") or "").strip()
                record_id = row.get("id")
                details = name
                if email_value:
                    details += f" <{email_value}>"
                if record_id is not None:
                    details += f' ({item["category"]} ID {record_id})'
                else:
                    details += f' ({item["category"]})'
                choices.append(f"{index}. {details}")
            return (
                f'Multiple NinjaOne people records matched "{user_label}". '
                f'Which user should receive the device access for "{device_label}"?\n'
                + "\n".join(choices)
                + "\nReply with the option number, full name, or email address. "
                "Only an end-user record supports this device-access operation. "
                "No change has been prepared; I will prepare the approval only after you choose one."
            )

        selected = people_records[0]
        if selected["category"] != "end-user":
            row = selected["row"]
            return (
                f'Matched {row_name(row)} as a NinjaOne {selected["category"]} record, '
                "not an end-user record. The documented direct device-access PATCH supports "
                "end-user records only. No change was prepared."
            )
        user = selected["row"]
        try:
            devices = exact_device_rows(device_label)
        except Exception as exc:
            return f"Could not resolve the device: {type(exc).__name__}: {exc}"
        if not devices:
            return f'No exact device match for "{device_label}". No change was prepared.'
        if len(devices) != 1:
            return f'Multiple exact device records matched "{device_label}". Please clarify before changing access.'
        device_labels = [device_label]

    if not isinstance(user, dict):
        return "The end-user identity was not resolved to one verified record. No change was prepared."

    user_id = user.get("id")
    if not isinstance(user_id, int) and not str(user_id or "").isdigit():
        return "The matched end-user record has no numeric NinjaOne ID. No change was prepared."
    user_id = int(user_id)

    if len(devices) > 100:
        return f"{len(devices)} devices were requested, but NinjaOne allows at most 100 device IDs per PATCH. No change was prepared."

    # The collection endpoint may omit fields that the single-record endpoint
    # documents. Always hydrate the selected end user by ID before relying on
    # accessibleDeviceIds for a state-changing request.
    accessible_ids = user.get("accessibleDeviceIds")
    if not isinstance(accessible_ids, list):
        detail_op = op_by_path("/v2/user/end-user/{id}")
        if not detail_op:
            return (
                "The API catalog does not contain the documented end-user details GET. "
                "I cannot verify existing device access; no change was prepared."
            )
        try:
            detail_rows = fetch(
                detail_op,
                f"/v2/user/end-user/{user_id}",
                {},
            )
        except Exception as exc:
            return (
                "Could not retrieve the selected end-user details to verify existing device access: "
                f"{type(exc).__name__}: {exc}. No change was prepared."
            )
        detail_matches = [
            row for row in detail_rows
            if isinstance(row, dict) and str(row.get("id")) == str(user_id)
        ]
        if len(detail_matches) != 1:
            return (
                "The end-user details lookup did not return exactly one record for "
                f"ID {user_id}. I cannot verify existing device access; no change was prepared."
            )
        user = detail_matches[0]
        accessible_ids = user.get("accessibleDeviceIds")
    if not isinstance(accessible_ids, list):
        return (
            "The end-user details response did not contain accessibleDeviceIds. "
            "I cannot safely check for duplicate access; no change was prepared."
        )
    existing_ids = {int(value) for value in accessible_ids if str(value).isdigit()}

    unique_devices = {}
    for label, device in zip(device_labels, devices):
        device_id = device.get("id")
        if not isinstance(device_id, int) and not str(device_id or "").isdigit():
            return f'The matched device "{label}" has no numeric NinjaOne ID. No change was prepared.'
        unique_devices[int(device_id)] = (label, device)

    already_accessible = [
        (label, device) for device_id, (label, device) in unique_devices.items()
        if device_id in existing_ids
    ]
    new_devices = [
        (device_id, label, device)
        for device_id, (label, device) in unique_devices.items()
        if device_id not in existing_ids
    ]
    if not new_devices:
        names = ", ".join(row_name(device) for _label, device in already_accessible)
        return f'{row_name(user)} already has access to all requested device(s): {names}. No change is needed.'

    op = next((
        operation for operation in OPS.values()
        if isinstance(operation, dict)
        and operation.get("method") == "PATCH"
        and operation.get("path") == "/v2/user/end-user/{id}/device-access"
    ), None)
    if not op:
        return "The bundled NinjaOne API catalog does not contain the documented end-user device-access PATCH. No change was prepared."

    path_params = {
        name: user_id for name in re.findall(r"\{([^}]+)\}", op["path"])
    }
    add_ids = [device_id for device_id, _label, _device in new_devices]
    prepared_raw = t_call({
        "operation_id": op["id"],
        "path_params": path_params,
        "body": {"addDeviceIds": add_ids},
    })
    try:
        prepared = json.loads(prepared_raw)
    except (TypeError, ValueError):
        return f"Could not prepare the access change: {prepared_raw}"
    if not isinstance(prepared, dict):
        return "Could not prepare the access change because the API validator returned a non-object response. No change was prepared."
    if not prepared.get("approval_required"):
        return f"Could not prepare the access change: {prepared_raw}"

    user_org = user.get("organizationId")
    device_orgs = sorted({
        str(device.get("organizationId"))
        for _device_id, _label, device in new_devices
        if device.get("organizationId") is not None
    })
    target_text = ", ".join(
        f'{row_name(device)} (ID {device_id}, org {device.get("organizationId", "unknown")})'
        for device_id, _label, device in new_devices
    )
    org_note = ""
    if user_org is not None and any(str(user_org) != org for org in device_orgs):
        org_note = f" Note: end user is in organization {user_org}, while one or more target devices are in organization(s) {', '.join(device_orgs)}; verify this cross-organization access is intended before approving."
    already_note = (
        " Already accessible and omitted: " +
        ", ".join(row_name(device) for _label, device in already_accessible) + "."
        if already_accessible else ""
    )
    prepared["summary"] = (
        f'Add device access for {row_name(user)} ({user.get("email", "no email")}) '
        f'to {len(add_ids)} device(s): {target_text}.{already_note}{org_note}'
    )
    return json.dumps(prepared, default=str)

def recipe_person_device_access(q):
    """Resolve a named end user and report the complete accessible/assigned device lists."""
    text = re.sub(r"\s+", " ", q.lower().strip().rstrip("?.! "))
    if not re.search(r"\b(access|accessible|accessibility|assigned|assignment|device access)\b", text):
        return None
    # A request such as "list of accessible devices of Rene" contains
    # more than one "of". Searching from the left captures "accessible devices
    # of Rene" first and incorrectly rejects the whole request. Prefer the last
    # valid person phrase, while still supporting "access for user Rene".
    # Use a zero-width lookahead so overlapping "of/for" phrases are
    # considered independently (the preceding description can contain "of").
    name_pattern = (
        r"(?=\b(?:of|for|does|has)\s+(?:the\s+)?"
        r"(?:user\s+|technician\s+|person\s+)?"
        r"([a-z][a-z .'-]{2,})$)"
    )
    rejected_name_terms = re.compile(
        r"\b(?:devices?|access|assigned|accessible|give|show|list)\b"
    )
    match = next(
        (
            candidate
            for candidate in reversed(list(re.finditer(name_pattern, text)))
            if not rejected_name_terms.search(candidate.group(1))
        ),
        None,
    )
    if not match:
        return None
    name = re.sub(r"\s+", " ", match.group(1)).strip(" .'-")
    if not name:
        return None

    # Only the end-user endpoint exposes accessibleDeviceIds in the published spec.
    resolved = json.loads(t_resolve({"kind": "end_user", "name": name}))
    matches = resolved.get("matches") or []
    if not matches:
        other = json.loads(t_resolve({"kind": "user", "name": name}))
        other_matches = other.get("matches") or []
        if other_matches and other_matches[0].get("match", 0) >= 0.65:
            candidate = other_matches[0]
            return (
                f'Matched {row_name(candidate)} as a NinjaOne {candidate.get("userType", "user")} record, '
                "but no matching end-user record was found. The published API exposes the direct "
                "accessible-device list and device-access update endpoint for end users only. "
                "For this record, I can report assignedDeviceIds/deviceIds where present, but cannot "
                "claim those fields represent end-user access or add direct device access."
            )
        return f'No NinjaOne end user matched "{name}".'
    if len(matches) > 1 and matches[1].get("match", 0) >= matches[0].get("match", 0) - 0.08:
        choices = ", ".join(row_name(row) + (f' <{row["email"]}>' if row.get("email") else "")
                            for row in matches[:5])
        return f'Multiple NinjaOne users (end-user records) closely match "{name}": {choices}. Please confirm which user.'
    user = matches[0]
    if user.get("match", 0) < 0.65:
        return f'No sufficiently close NinjaOne end-user match for "{name}". Closest result: {row_name(user)}.'

    def ids_for(*keys):
        for key in keys:
            value = user.get(key)
            if isinstance(value, list):
                return list(dict.fromkeys(value))
        return []

    accessible = ids_for("accessibleDeviceIds")
    assigned = ids_for("assignedDeviceIds")
    device_ids = ids_for("deviceIds")
    who = row_name(user)
    email = f' <{user["email"]}>' if user.get("email") else ""

    # Count-only questions use the authoritative ID arrays directly. Do not
    # fetch the device inventory or render a device list for these requests.
    count_only = bool(re.search(r"\b(count|how many|total|number of)\b", text))
    if count_only:
        return (
            f"NinjaOne device-access count for {who}{email}:\n"
            f"Accessible devices: {len(accessible)}\n"
            f"Assigned devices (separate from access): {len(assigned)}"
        )

    all_ids = list(dict.fromkeys(accessible + assigned + device_ids))
    devices = []
    device_list_complete = True
    device_list_note = ""
    if all_ids:
        op = op_by_path("/v2/devices")
        if op:
            fetched = fetch(op, "/v2/devices", {})
            device_list_complete = getattr(fetched, "complete", True)
            device_list_note = getattr(fetched, "note", "")
            by_id = {str(row.get("id")): row for row in fetched
                     if isinstance(row, dict) and row.get("id") is not None}
            devices = [by_id.get(str(device_id)) for device_id in all_ids]

    def describe_ids(label, values):
        if not values:
            return f"{label} (0): none returned."
        lines = []
        for index, device_id in enumerate(values, 1):
            row = next((item for item in devices if isinstance(item, dict)
                        and str(item.get("id")) == str(device_id)), None)
            name_value = row_name(row) if row else "device details unavailable"
            dns_value = str(row.get("dnsName") or "not available") if row else "not available"
            lines.append(
                f"{index}. Device Name: {name_value} (ID {device_id}) | "
                f"Device ID: {device_id} | DNS Name: {dns_value}"
            )
        sections = []
        for offset in range(0, len(lines), 20):
            batch = lines[offset:offset + 20]
            sections.append(
                f"{label} ({len(lines)}) — devices {offset + 1}-{offset + len(batch)} of {len(lines)}:\n"
                + "\n".join(batch)
            )
        return "\n\n".join(sections)

    who = row_name(user)
    email = f' <{user["email"]}>' if user.get("email") else ""
    sections = [
        f"NinjaOne device-access details for {who}{email}:",
        describe_ids("Accessible devices", accessible),
        describe_ids("Assigned devices", assigned) + " (assignment is separate from device access)",
    ]
    if device_ids and set(map(str, device_ids)) != set(map(str, accessible + assigned)):
        sections.append(describe_ids("Other device IDs on user record", device_ids))
    if not any((accessible, assigned, device_ids)):
        sections.append(
            "The matched end-user record contains no accessibleDeviceIds or assignedDeviceIds. "
            "The API response does not establish device-level access for this user."
        )
    if not device_list_complete:
        sections.append("Device details may be incomplete: " + (device_list_note or "the device endpoint returned a partial page."))
    matched_device_count = sum(1 for row in devices if isinstance(row, dict))
    if matched_device_count < len(all_ids):
        sections.append(
            f"{len(all_ids) - matched_device_count} device ID(s) could not be matched to the device inventory; "
            "those IDs are still shown above."
        )
    return "\n\n".join(sections)

def recipe_device_details(q):
    """Resolve a device name/system name to its numeric ID, then fetch its full detail record."""
    text = re.sub(r"\s+", " ", q.lower().strip().rstrip("?.! "))
    match = re.search(
        r"\b(?:system|device|computer|machine|endpoint)\s+"
        r"(?:details?|information|info|specifications?)\s+"
        r"(?:of|for|about)\s+(.+)$",
        text,
    )
    if not match:
        return None

    identifier = match.group(1).strip().strip(chr(34) + chr(39))
    if not identifier:
        return "Please provide a device name or identifier."

    resolved = json.loads(t_resolve({"kind": "device", "name": identifier}))
    matches = resolved.get("matches") or []
    if not matches:
        return f'No NinjaOne device matched "{identifier}".'

    def norm(value):
        return re.sub(r"[^a-z0-9]", "", str(value or "").lower())

    exact = []
    for row in matches:
        labels = (
            row.get("systemName"), row.get("displayName"), row.get("dnsName"),
            row.get("netbiosName"), row.get("serialNumber"), row.get("uid"),
            row.get("name"),
        )
        if any(norm(label) == norm(identifier) for label in labels if label):
            exact.append(row)

    if len(exact) > 1:
        choices = ", ".join(
            f'{row_name(row)} (device ID {row.get("id")})' for row in exact[:8]
        )
        return f'Multiple NinjaOne devices exactly match "{identifier}": {choices}. Please confirm which device.'

    if not exact:
        choices = ", ".join(
            f'{row_name(row)} (device ID {row.get("id")}, match {row.get("match")})'
            for row in matches[:5]
        )
        return (
            f'I could not verify an exact device match for "{identifier}". '
            f'Closest matches: {choices}. Please provide the exact system name or confirm a match.'
        )

    device = exact[0]
    device_id = device.get("id")
    if isinstance(device_id, bool) or not str(device_id).isdigit():
        return (
            f'The device "{row_name(device)}" resolved, but NinjaOne did not return a numeric device ID. '
            'The device-details endpoint requires the numeric ID; no details request was sent.'
        )

    path = "/v2/device/{id}"
    op = op_by_path(path)
    if not op:
        return f'The bundled NinjaOne API specification does not contain GET {path}. No details request was sent.'

    # Ask the operation schema for its complete top-level response field list.
    fields = []
    for response in (op.get("responses") or {}).values():
        if not isinstance(response, dict):
            continue
        schema = ((response.get("content") or {}).get("application/json") or {}).get("schema") or {}
        properties = schema.get("properties") or {}
        if properties:
            fields = list(properties)
            break

    arguments = {
        "operation_id": op["id"],
        "path_params": {"id": int(device_id)},
    }
    if fields:
        arguments["fields"] = fields

    result_text = t_call(arguments)
    try:
        result = json.loads(result_text)
    except (TypeError, ValueError):
        return "The NinjaOne device-details operation returned an unreadable response."

    if result.get("error"):
        return "NinjaOne device-details lookup failed: " + json.dumps(result, default=str)

    rows = result.get("rows") or []
    if not rows:
        return f'NinjaOne returned no device details for "{identifier}" (device ID {device_id}).'

    summary = format_record_summary(rows[0], title="System summary")
    # Keep exact API field names and values alongside the readable summary.
    # This preserves the established details response for callers verifying source data.
    source_values = json.dumps(rows[0], indent=2, ensure_ascii=False, default=str)
    return (
        f'NinjaOne system details for {row_name(device)} (device ID {device_id}) '
        f'from GET {path.replace("{id}", str(device_id))}.\n\n'
        + summary
        + "\n\n**Exact API response**\n\n```json\n"
        + source_values
        + "\n```"
    )



def recipe_device_summary(q):
    """Build a descriptive, read-only device summary from verified API records."""
    text = re.sub(r"\s+", " ", (q or "").strip().rstrip("?.! "))
    patterns = (
        r"\b(?:descriptive\s+)?(?:summary|overview|report)\s+(?:of|for|about)\s+(?:the\s+)?(?:device|computer|machine|endpoint)\s+(.+)$",
        r"\b(?:device|computer|machine|endpoint)\s+(?:summary|overview|report)\s+(?:of|for|about)\s+(.+)$",
    )
    match = next((re.search(pattern, text, re.I) for pattern in patterns
                  if re.search(pattern, text, re.I)), None)
    if not match:
        return None

    identifier = match.group(1).strip().strip(chr(34) + chr(39))
    if not identifier:
        return "Please provide a device name or identifier."

    # Reuse the exact-match and numeric-ID verification in the established details recipe.
    details = recipe_device_details(f"device details for {identifier}")
    if not details or not details.startswith("NinjaOne system details for "):
        return details

    sections = [details]
    subresources = (
        ("/v2/device/{id}/processors", "Processors"),
        ("/v2/device/{id}/disks", "Disk drives"),
        ("/v2/device/{id}/network-interfaces", "Network interfaces"),
        ("/v2/device/{id}/volumes", "Storage volumes"),
    )
    device_id_match = re.search(r"\(device ID (\d+)\)", details)
    if not device_id_match:
        return details
    device_id = int(device_id_match.group(1))

    for path_template, label in subresources:
        operation = op_by_path(path_template)
        if not operation:
            sections.append(f"**{label}**\nNot available: GET {path_template} is not present in the loaded API specification.")
            continue
        result_text = t_call({
            "operation_id": operation["id"],
            "path_params": {"id": device_id},
        })
        try:
            result = json.loads(result_text)
        except (TypeError, ValueError):
            sections.append(f"**{label}**\nNot available: NinjaOne returned an unreadable response.")
            continue
        if result.get("error"):
            sections.append(f"**{label}**\nNot retrieved: {result.get('error')}.")
            continue
        rows = result.get("rows") or []
        if not rows:
            sections.append(f"**{label}**\nNo records returned.")
            continue
        rendered = [format_record_summary(row, title=f"{label[:-1] if label.endswith('s') else label} {index}")
                    for index, row in enumerate(rows, 1) if isinstance(row, dict)]
        sections.append(f"**{label}**\n" + ("\n\n".join(rendered) if rendered else "No readable records returned."))

    sections.append(
        "This summary is based on the device detail and hardware/network endpoints listed above. "
        "It does not establish a complete health assessment; unavailable endpoints are identified individually."
    )
    return "\n\n".join(sections)

def recipe_devices_in(q):
    m = re.search(r"\b(?:device|machine|computer|endpoint)s?\s+(?:in|of|at|under|for)\s+(?:the\s+)?"
                  r"(?:organization\s+|org\s+|client\s+)?(.+?)\s*[?.!]*$", q.lower())
    if not m or re.search(r"\b(how|many|count|per|each|which|what|all)\b", m.group(1)):
        return None
    dop = op_by_path("/v2/devices")
    ms = json.loads(t_resolve({"kind": "organization", "name": m.group(1)})).get("matches", [])
    if not dop or not ms or ms[0].get("match", 0) < 0.9 or (len(ms) > 1 and ms[1]["match"] > ms[0]["match"] - 0.2):
        return None
    fetched = fetch(dop, "/v2/devices", {})
    devs = [d for d in fetched if isinstance(d, dict)]
    if not any("organizationId" in d for d in devs):
        return None
    n = sum(1 for d in devs if d.get("organizationId") == ms[0].get("id"))
    if getattr(fetched, "complete", True) is False:
        return (f'At least {n} devices in {ms[0].get("name")} were found in the returned page; '
                f'the organization-wide total is unknown. {_partial_note(fetched)}')
    return f'{n} devices in {ms[0].get("name")}.'



def recipe_count_device_prefix(q):
    """Count device names by prefix using the complete spec-aware inventory fetch."""
    text = re.sub(r"""["']""", "", (q or "").strip())
    if not re.search(r"\b(?:count|how many|number of|total)\b", text, re.I):
        return None
    if not re.search(r"\b(?:devices?|machines?|computers?|endpoints?)\b", text, re.I):
        return None

    patterns = (
        r"\b(?:device|machine|computer|endpoint)s?\b.*?\b(?:names?|hostnames?)\s+(?:start|starts|begin|begins)\s+with\s+([a-z0-9._-]+)",
        r"\b(?:devices?|machines?|computers?|endpoints?)\s+(?:that\s+)?(?:start|starts|begin|begins)\s+with\s+([a-z0-9._-]+)",
        r"\b(?:names?|hostnames?)\s+(?:starting|beginning)\s+with\s+([a-z0-9._-]+)",
    )
    match = next((re.search(pattern, text, re.I) for pattern in patterns
                  if re.search(pattern, text, re.I)), None)
    if not match:
        return None

    prefix = match.group(1).rstrip(".,;:!?")
    if not prefix:
        return None
    operation = op_by_path("/v2/devices")
    if not operation:
        return None
    fetched = fetch(operation, "/v2/devices", {})
    name_fields = ("systemName", "name", "displayName", "hostname")
    matched = 0
    for row in fetched:
        if not isinstance(row, dict):
            continue
        device_name = next((str(row.get(field)).strip() for field in name_fields
                            if row.get(field) not in (None, "")), "")
        if device_name.casefold().startswith(prefix.casefold()):
            matched += 1

    if getattr(fetched, "complete", True) is False:
        return (f'At least {matched} devices have names starting with "{prefix}" in the returned page; '
                f'the complete total is unknown.{_partial_note(fetched)}')
    return f'{matched} devices have names starting with "{prefix}".'


def recipe_catalog_collection_read(q):
    """Answer simple unfiltered collection list/count requests using the OpenAPI catalog."""
    if not IDX:
        return None
    lowered = re.sub(r"\s+", " ", str(q or "").strip()).casefold()
    if re.search(
        r"\b(?:create|add|assign|grant|remove|revoke|update|change|modify|edit|"
        r"enable|disable|invite|delete|erase|purge|destroy|reset|rename|move)\b",
        lowered,
    ):
        return None

    count_intent = bool(re.search(r"\b(?:how many|count|number of|total)\b", lowered))
    list_intent = bool(re.search(r"\b(?:list|show|display|enumerate|retrieve|fetch|get)\b", lowered))
    if not (count_intent or list_intent):
        return None

    search_text = re.sub(r"\bin\s+(?:ninjaone|ninja\s*one|ninjarmm)\b", "", lowered)
    # Filtered, relational, field-specific or per-entity requests need the model/tool route.
    if re.search(
        r"\b(?:per|each|every|by|for|from|with|where|whose|between|before|after|"
        r"online|offline|active|inactive|enabled|disabled|open|closed|status|"
        r"email|name|named|identifier|serial|hostname|id|ids|assigned|accessible)\b",
        search_text,
    ):
        return None

    resource_terms = set(toks(search_text)).intersection(NOUN_WORDS)
    if not resource_terms:
        return None

    ranked = []
    for score, operation in IDX.search_scored(search_text, 40):
        if operation.get("method") != "GET" or not operation.get("read_only"):
            continue
        if operation.get("deprecated") or "{" in operation.get("path", ""):
            continue
        params = operation.get("params") or []
        if any(param.get("in") == "path" and param.get("required") for param in params):
            continue
        if any(param.get("in") == "query" and param.get("required") for param in params):
            continue
        list_field = _response_list_field(operation)
        direct_array = any(
            isinstance(response, dict)
            and (
                (((response.get("content") or {}).get("application/json") or {}).get("schema") or {}).get("type")
                == "array"
            )
            for response in (operation.get("responses") or {}).values()
        )
        if not list_field and not direct_array:
            continue
        searchable = set(toks(operation.get("path", "") + " " + operation.get("summary", "")))
        if not resource_terms.intersection(searchable):
            continue
        ranked.append((score, operation))

    if not ranked:
        return None
    ranked.sort(key=lambda item: -item[0])
    best_score, best = ranked[0]
    if best_score < 0.75:
        return None
    if len(ranked) > 1:
        second_score, second = ranked[1]
        if second.get("path") != best.get("path") and best_score - second_score < 0.35:
            return None

    try:
        rows = fetch(best, best["path"], {})
    except (requests.RequestException, RuntimeError, ValueError) as exc:
        return (
            f"I could not complete the {best.get('summary') or 'collection'} lookup: "
            f"{type(exc).__name__}: {exc}. No complete total is available."
        )

    label = best.get("summary") or best["path"].rstrip("/").split("/")[-1].replace("-", " ")
    label = re.sub(r"^(?:get|list|search|find|retrieve)\s+", "", label, flags=re.I).strip() or "records"
    partial_note = _partial_note(rows)
    if count_intent:
        if partial_note:
            return (
                f"At least {len(rows)} {label} were returned by NinjaOne; the complete total is unknown."
                f"{partial_note}"
            )
        return f"{len(rows)} {label} in NinjaOne."

    if not rows:
        return f"No {label} were returned by NinjaOne." + partial_note
    display_limit = 50
    displayed = rows[:display_limit]
    names = [row_name(row) for row in displayed if row is not None]
    if not names:
        return (
            f"NinjaOne returned {len(rows)} {label}, but no readable name field was present. "
            "Use the operation's returned fields for details." + partial_note
        )
    scope = (
        f"Returned page: {len(names)} {label}; tenant-wide total unknown."
        if partial_note else f"{len(rows)} {label}; showing {len(names)}."
    )
    if len(rows) > display_limit:
        scope += f" The display is limited to the first {display_limit} records."
    return scope + partial_note + ":\n" + "\n".join(
        f"{index}. {name}" for index, name in enumerate(names, 1)
    )



def _device_lifecycle_exact_name(record, target):
    """Match an exact device-name field or an explicit name in the audit message."""
    if not isinstance(record, dict):
        return False
    wanted = re.sub(r"[^a-z0-9]", "", str(target or "").casefold())
    if not wanted:
        return False
    for key in ("systemName", "deviceName", "name", "displayName", "dnsName", "hostname", "netbiosName"):
        value = record.get(key)
        if value not in (None, ""):
            normalized = re.sub(r"[^a-z0-9]", "", str(value).casefold())
            if normalized == wanted:
                return True
    text_values = [record.get("message"), record.get("subject")]
    data = record.get("data")
    if isinstance(data, dict):
        text_values.extend(data.get(key) for key in ("message", "subject", "description"))
    for value in text_values:
        if isinstance(value, str) and re.search(
            r"(?<![A-Za-z0-9])" + re.escape(str(target)) + r"(?![A-Za-z0-9])",
            value, re.I,
        ):
            return True
    return False

def _device_lifecycle_actor(activity):
    """Read actor attribution from the activity's documented and observed identity containers."""
    data = activity.get("data") if isinstance(activity, dict) else {}
    message = data.get("message") if isinstance(data, dict) else {}
    params = message.get("params") if isinstance(message, dict) else {}
    params = params if isinstance(params, dict) else {}
    sources = [activity, data, params]
    for source in sources:
        if not isinstance(source, dict):
            continue
        details = source.get("userDetails") or source.get("actor") or source.get("user")
        if isinstance(details, dict):
            name = details.get("name") or details.get("displayName")
            if not name:
                name = " ".join(str(details.get(key) or "") for key in ("firstName", "lastName")).strip()
            email = details.get("email") or details.get("emailAddress")
            actor_id = details.get("id") or details.get("userId")
            if name and email:
                return f"{name} ({email})", actor_id
            if name or email:
                return str(name or email), actor_id
    name = params.get("appUserName") or params.get("userName") or params.get("name")
    email = params.get("appUserEmail") or params.get("email")
    actor_id = params.get("appUserId") or params.get("userId") or activity.get("userId")
    if not actor_id:
        actor_id = data.get("userId") if isinstance(data, dict) else None
    if name and email:
        return f"{name} ({email})", actor_id
    if name or email:
        return str(name or email), actor_id
    if actor_id not in (None, "", 0, "0"):
        return f"unresolved user ID {actor_id}", actor_id
    return "not identified in the activity record", None

def _device_lifecycle_org(record):
    if not isinstance(record, dict):
        return "not provided"
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    message = data.get("message") if isinstance(data.get("message"), dict) else {}
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    for source in (record, data, params):
        name = source.get("organizationName") or source.get("organization")
        if isinstance(name, dict):
            name = name.get("name") or name.get("displayName") or name.get("id")
        if name:
            return str(name)
        org_id = source.get("organizationId") or source.get("clientId")
        if org_id not in (None, ""):
            return f"organization ID {org_id}"
    return "not provided"


def recipe_device_lifecycle(q):
    """Correlate current inventory with every matching NODE_DELETED audit event."""
    match = re.search(
        r"\b(?:who\s+(?:deleted|removed)|(?:was|has\s+been)\s+deleted|deletion\s+history\s+for|history\s+of)\s+(?:the\s+)?(?:device|computer|machine|endpoint)?\s*['\"]?([A-Za-z0-9][A-Za-z0-9._-]{1,})['\"]?\s*(?:\?|$)",
        str(q or "").strip(),
        re.I,
    )
    if not match:
        return None
    device_name = match.group(1).strip(" .?!'\"")
    if not device_name:
        return None

    activity_path = "/v2/activities"
    activity_op = op_by_path(activity_path)
    if not activity_op:
        return "I cannot verify deletion history: GET /v2/activities is not available in the loaded NinjaOne API specification."
    documented = {parameter.get("name") for parameter in activity_op.get("params", [])}
    if not {"pageSize", "newerThan", "status"}.issubset(documented):
        return "I cannot verify deletion history: the loaded NinjaOne specification does not document the required activity filters and pagination."

    # Retrieve current inventory separately: an active record does not erase
    # historical deletion events, and a deletion event does not prove identity.
    current_rows = []
    inventory_complete = False
    device_op = op_by_path("/v2/devices")
    if device_op:
        try:
            current_rows = fetch(device_op, "/v2/devices", {})
            inventory_complete = getattr(current_rows, "complete", True) is not False
        except Exception as exc:
            current_rows = []
            inventory_complete = False

    exact_current = []
    wanted = re.sub(r"[^a-z0-9]", "", device_name.casefold())
    for row in current_rows:
        if not isinstance(row, dict):
            continue
        labels = [row.get(key) for key in (
            "systemName", "deviceName", "name", "displayName", "dnsName",
            "hostname", "netbiosName",
        )]
        if any(
            re.sub(r"[^a-z0-9]", "", str(value).casefold()) == wanted
            for value in labels if value not in (None, "")
        ):
            exact_current.append(row)

    query = {"pageSize": 1000, "status": "NODE_DELETED"}
    if "class" in documented:
        query["class"] = "ALL"
    cursor = None
    deletion_events = []
    complete = False
    for _ in range(200):
        if cursor is not None:
            query["newerThan"] = cursor
        try:
            result = http_get(activity_path, dict(query))
        except Exception as exc:
            return (
                f"I found {len(deletion_events)} matching deletion event(s) for {device_name}, "
                f"but the audit request failed before the search completed ({type(exc).__name__}). "
                "The history may be incomplete."
            )
        if not isinstance(result, dict) or not isinstance(result.get("activities"), list):
            return "I cannot verify deletion history: NinjaOne returned an unexpected activity response."
        page = result["activities"]
        for event in page:
            if not isinstance(event, dict):
                continue
            if str(event.get("statusCode") or "").upper() != "NODE_DELETED":
                continue
            if _device_lifecycle_exact_name(event, device_name):
                deletion_events.append(event)
        if not page or len(page) < query["pageSize"]:
            complete = True
            break
        last_id = page[-1].get("id")
        try:
            next_cursor = int(last_id)
        except (TypeError, ValueError):
            return "I cannot confirm a complete deletion search: the activity page did not provide a valid activity ID cursor."
        if next_cursor <= 0 or (cursor is not None and next_cursor >= cursor):
            return "I cannot confirm a complete deletion search: the documented newerThan cursor did not move to older records."
        cursor = next_cursor
    if not complete:
        return (
            f"I found {len(deletion_events)} matching deletion event(s) for {device_name}, "
            "but the activity search reached its 200-page safety limit. The history may be incomplete."
        )

    def fmt_time(value):
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(float(value)))
        except (TypeError, ValueError, OverflowError):
            return str(value or "not provided")

    lines = [f"## Device lifecycle investigation: {device_name}"]
    if exact_current:
        lines.append(f"**Current inventory:** {len(exact_current)} exact-name record(s) found.")
        for row in exact_current:
            org = row.get("organizationName") or row.get("organization") or row.get("organizationId") or row.get("clientId") or "not provided"
            if isinstance(org, dict):
                org = org.get("name") or org.get("id") or "not provided"
            node_id = row.get("id", "not provided")
            serial = row.get("serialNumber") or row.get("biosSerialNumber")
            lines.append(f"- Current record ID **{node_id}**, organization **{org}**"
                         + (f", serial **{serial}**" if serial else "") + ".")
    elif inventory_complete:
        lines.append("**Current inventory:** no exact-name device record found in the completed inventory search.")
    else:
        lines.append("**Current inventory:** search was incomplete; current registration status is unknown.")

    if deletion_events:
        deletion_events.sort(key=lambda event: float(event.get("activityTime") or 0))
        lines.append(f"**Historical deletion events:** {len(deletion_events)} exact-name NODE_DELETED event(s) found.")
        for index, event in enumerate(deletion_events, 1):
            actor, actor_id = _device_lifecycle_actor(event)
            node_id = event.get("deviceId")
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            params = message.get("params") if isinstance(message.get("params"), dict) else {}
            node_id = node_id or params.get("nodeId") or params.get("deviceId") or "not provided"
            lines.append(
                f"{index}. Activity **{event.get('id', 'not provided')}** — "
                f"{fmt_time(event.get('activityTime'))}; node ID **{node_id}**; "
                f"deleted by **{actor}**; organization **{_device_lifecycle_org(event)}**."
            )
    else:
        lines.append("**Historical deletion events:** no matching deletion event was found in the completed activity search.")

    if exact_current and deletion_events:
        lines.append(
            "**Interpretation:** the device name has both a current inventory record and historical deletion event(s). "
            "These may represent repeated registrations. The name alone does not prove that the records are the same physical device; "
            "compare serial number or other hardware identifiers and organization before asserting identity."
        )
    elif not complete:
        lines.append("**Interpretation:** the audit search is incomplete, so no definitive conclusion about deletion history is possible.")
    elif not deletion_events:
        lines.append("**Interpretation:** no matching deletion was found in the completed activity search. This is not proof of absence outside the activity history exposed by this API.")
    if not inventory_complete:
        lines.append("**Coverage note:** the current device inventory response was partial; the current-state section may be incomplete.")
    return "\n".join(lines)


def fast_path(q, history=None):
    if GREET.match(q):
        return HELP
    q1 = re.sub(r"end[\s-]?users?", "enduser", q.lower())
    words = re.findall(r"[a-z]+", q1)
    cw = {(w[:-1] if len(w) > 3 and w.endswith("s") else w) for w in words if w not in FILLER}
    for nouns, path, label in FAST:
        if cw and cw <= nouns:
            op = op_by_path(path)
            if not op:
                break
            rows = fetch(op, path, {})
            partial = _partial_note(rows)
            if set(words) & {"many", "count", "number", "total"}:
                if partial:
                    return f"At least {len(rows)} {label} were returned by NinjaOne; the total is unknown.{partial}"
                return f"{len(rows)} {label} in NinjaOne."
            names = [row_name(r) for r in rows[:50]]
            heading = f"{len(rows)} {label} in the returned result"
            return heading + partial + ": " + ", ".join(names) + (" ..." if len(rows) > 50 else "")
    try:
        lifecycle = recipe_device_lifecycle(q)
        if lifecycle:
            return lifecycle
        creator_question = bool(re.search(r"\b(?:who|which person|what user)\b.{0,30}\b(?:created|added|registered|creator)\b|\bcreator\b", q, re.I))
        context = " ".join(
            str(item.get("content", "")) for item in (history or [])[-6:]
            if isinstance(item, dict)
        )
        latest_end_user_context = bool(
            re.search(r"\bend[\s-]?users?\b", context, re.I)
            and (
                re.search(r"\b(?:last|latest|newest|most recent)\b.{0,60}\b(?:created|added|registered|end user)\b|\b(?:created|added|registered)\b.{0,60}\b(?:last|latest|newest|most recent)\b", context, re.I)
                or re.search(r"\bhighest[- ]id\b", context, re.I)
            )
        )
        if creator_question and latest_end_user_context and not re.search(r"\bend[\s-]?users?\b", q, re.I):
            out = recipe_latest_end_user("who created the last end user?", include_creator=True)
            if out:
                return out
        out = recipe_latest_end_user(q, include_creator=creator_question)
        if out:
            return out
        out = recipe_count_technician_role_users(q)
        if out:
            return out
        for rec in (recipe_count_device_prefix, recipe_device_summary, recipe_device_details, recipe_person_device_access, recipe_list_entity_fields, recipe_list_organizations, recipe_list_technician_names, recipe_per_org, recipe_search_people, recipe_count_named, recipe_find, recipe_devices_in, recipe_catalog_collection_read):
            out = rec(q)
            if out:
                return out
    except requests.HTTPError as e:
        return f"NinjaOne request failed (HTTP {e.response.status_code}). Check the credentials and NINJA_BASE_URL region."
    return None


# ---------------------------------------------------------------- agent loop
llm = None


def clean(t):
    return re.sub(r"<think>.*?</think>", "", t or "", flags=re.S).strip()


def ask(q, history):
    fp = fast_path(q, history)
    if fp:
        return fp
    msgs = [{"role": "system", "content": SYSTEM + candidates(q) + ("\n/no_think" if NO_THINK else "")}] + history[-6:]
    msgs.append({"role": "user", "content": q})
    called = nudged = False
    steps_text = 0
    for _ in range(MAX_STEPS):
        m = llm.chat.completions.create(model=LLM_MODEL, messages=msgs, tools=TOOLS, temperature=0).choices[0].message
        if not m.tool_calls:
            tc = text_call(m.content)
            if tc and steps_text < 3:
                steps_text += 1
                called = True
                msgs += [{"role": "assistant", "content": m.content},
                         {"role": "user", "content": text_call_followup(tc[0], exec_tool(*tc))}]
                continue
            txt = clean(m.content)
            tool_intent = bool(re.search(
                r"\b(?:i(?:\s+will|\x27ll)|going\s+to)\s+(?:call|use|invoke)\b|\b(?:retrieve|fetch|look\s+up)\s+(?:the\s+)?(?:list|records|data)\b",
                txt,
                re.I,
            ))
            question_words = set(re.findall(r"[a-z]+", q.lower()))
            lookup_intent = not called and any(
                word in NOUN_WORDS or (word.endswith("s") and word[:-1] in NOUN_WORDS)
                for word in question_words
            )
            bad = tool_intent or (
                not called and bool(PLAN.search(txt) or BADCALL.search(txt) or lookup_intent)
            )
            if bad and not nudged:
                nudged = True
                msgs += [{"role": "assistant", "content": txt}, {"role": "user", "content": NUDGE}]
                continue
            return FALLBACK if bad else txt
        called = True
        msgs.append(m.model_dump(exclude_none=True))
        for tc in m.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
                fn = DISPATCH.get(tc.function.name)
                out = fn(args) if fn else err("unknown tool")
            except requests.HTTPError as e:
                out = err(f"HTTP {e.response.status_code}: {e.response.text[:200]}")
            except Exception as e:  # keep the loop alive; the model sees the hint
                out = err(f"{type(e).__name__}: {e}")
            msgs.append({"role": "tool", "tool_call_id": tc.id, "content": out})
    return "I couldn't finish within the step limit. Try a more specific question."


def init():
    global OPS, IDX, llm
    if not (CID and CSECRET):
        sys.exit("Set NINJA_CLIENT_ID and NINJA_CLIENT_SECRET (and NINJA_BASE_URL for your region).")
    OPS = load_ops()
    IDX = Index(OPS)
    llm = OpenAI(base_url=LLM_URL, api_key=os.getenv("LLM_API_KEY", "local"))
    print(f"Loaded {len(OPS)} operations from spec.", file=sys.stderr)


def main():
    init()
    if len(sys.argv) > 1:
        print(ask(" ".join(sys.argv[1:]), []))
        return
    history = []
    while True:
        try:
            q = input("\nask> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if q.lower() in ("", "exit", "quit"):
            if q:
                break
            continue
        a = ask(q, history)
        history += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        print(a)


if __name__ == "__main__":
    main()
