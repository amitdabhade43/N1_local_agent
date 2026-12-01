# NinjaOne Local Expert Agent

Local browser UI for Microsoft Foundry Local with two NinjaOne backends:
- **MCP mode**: connects to the configured streamable HTTP MCP server.
- **Native mode**: uses the bundled NinjaOne API v2 OpenAPI specification directly; no MCP server is required.

## Foundry endpoint and model discovery

The app discovers the running Foundry Local endpoint and loaded models. It runs `foundry server status`, queries the discovered `/v1/models` endpoint, and populates the model selector. Leave `FOUNDRY_BASE_URL` blank for automatic discovery. Use **Refresh Foundry models** after starting/loading models or restarting Foundry.

## Optional OpenAI-compatible LLM Gateway

Foundry Local and a remote OpenAI-compatible gateway can be used side by side. The provider selector in the browser UI chooses the inference provider for each chat request; it does not change the Native/MCP backend or NinjaOne API permissions.

Configure the gateway in your local, untracked `.env` file:

```dotenv
LLM_PROVIDER=foundry
LLM_GATEWAY_BASE_URL=https://llm-gateway.example.com/v1
LLM_GATEWAY_API_KEY=your_gateway_token
# Optional path to your company's PEM-encoded root/intermediate CA bundle
LLM_GATEWAY_CA_BUNDLE=C:/certificates/company-root-ca.pem
LLM_GATEWAY_MODEL=your_model_id
# Optional, for vision models with non-descriptive IDs:
LLM_GATEWAY_VISION_MODELS=model-id-1,model-id-2
```

Set `LLM_GATEWAY_BASE_URL` to the API base URL (normally ending in `/v1`), not the full `/chat/completions` route. The agent queries `/models` to populate the model selector. `LLM_GATEWAY_MODEL` is an optional fallback when the gateway does not expose model discovery.

The gateway must accept OpenAI-compatible `/chat/completions` requests with Bearer-token authentication. Tool/function calling is required for model-driven NinjaOne operations in both Native and MCP modes. Vision requests additionally require a gateway vision model. Capability is detected from model IDs/metadata where possible; set `LLM_GATEWAY_VISION_MODELS` to a comma-separated list when the gateway uses model IDs that do not identify vision support.

For an internally issued TLS certificate, export the approved company root/intermediate CA certificate in PEM format and set `LLM_GATEWAY_CA_BUNDLE` to its local file path (for example, `C:/certificates/company-root-ca.pem`). This CA bundle is used for both `/models` discovery and inference requests to the configured gateway. Leave it blank for the normal system trust store. Do not use `verify=False` or disable TLS verification.

The gateway token is read only by the backend and is never returned by the configuration endpoint or sent to browser JavaScript. Keep `.env` out of Git. Gateway inference sends prompts and any included NinjaOne context to that gateway, so confirm its data-handling policy before using it with production information. Foundry Local remains available as the local/private option.

Verify discovery in PowerShell:

```powershell
foundry server status
```

## Configuration

Copy `.env.example` to `.env` and configure:
- `FOUNDRY_BASE_URL`: optional explicit override; blank enables automatic discovery.
- `MCP_URL`: streamable HTTP endpoint for MCP mode.
- `AGENT_BACKEND`: `mcp` or `native`.
- `NINJA_BASE_URL`: your NinjaOne regional API host.
- `NINJA_CLIENT_ID`, `NINJA_CLIENT_SECRET`: required for Native mode.
- `NINJA_TOKEN_URL`: optional token endpoint override; the default is `/oauth/token` on your regional host, with a fallback to the legacy `/ws/oauth/token` endpoint when the default returns 404/405.
- `NINJA_SCOPE`: NinjaOne OAuth scopes. `monitoring` is read-only; approved write actions require `monitoring management`.

For write support, enable **Management** in the NinjaOne OAuth application and set:

```dotenv
NINJA_SCOPE=monitoring management
```

The OAuth app must actually be granted those scopes. Changing `.env` cannot grant permissions that are not enabled in NinjaOne. NinjaOne documents Management as allowing device/organization changes and script execution, so protect the client secret and keep the app bound to the smallest scope set required. The Control scope is for remote access and is not requested by this agent.

## Start

1. Start Foundry Local and load a chat model.
2. In MCP mode, start your MCP server.
3. From the project directory run:

```powershell
.\run.ps1
```

4. Open `http://127.0.0.1:8080`.
5. Select a loaded model and ask a NinjaOne question.

## Request routing and performance

Chat requests first check for a safe deterministic route before resolving or invoking an LLM:
- Native mode can answer supported fast-path requests directly through the NinjaOne API, before any LLM provider discovery.
- MCP servers that expose resource-specific list tools can answer supported simple inventory requests directly through the cached tool catalog, before provider discovery.
- The schema-driven `NinjaRMM-API-Gateway-MCP` is also supported: the orchestrator can use its generic `discover_endpoints`, `inspect_endpoint` and GET execution tools directly for simple, single-purpose reads, without resolving or invoking the main model. The MCP server skips its secondary semantic-model call for those simple discovery intents. Filtered, cursor-paginated, contextual and multi-step requests continue through the model.
- Requests that do not qualify continue through the selected model and the relevant Native or MCP execution adapter.

Foundry discovery results are cached for 30 seconds after success and 3 seconds after failure. Gateway discovery results are cached for 30 seconds after success and 8 seconds after failure. The Foundry and Gateway refresh actions bypass these caches. Gateway cache durations can be overridden with `LLM_GATEWAY_DISCOVERY_CACHE_SECONDS` and `LLM_GATEWAY_ERROR_CACHE_SECONDS`.

Execution activity includes elapsed-time metrics for direct MCP calls, Native model inference and Native NinjaOne tool calls. The server log records total request duration and MCP model-agent duration. These measurements help distinguish model latency from NinjaOne API latency.

**MCP server boundary:** this repository contains the MCP client, routing and UI integration. The configured `MCP_URL` points to a separately hosted MCP server; changes here improve client-side discovery, routing and measurement, but do not change the server's own implementation or internal API pagination.

## Native OpenAPI backend

Set `AGENT_BACKEND=native`. The bundled `ninja_spec.json` is the source of truth for executable endpoint discovery and request validation. The bundled `ninjaOne-API-core-resources.yaml` is loaded as a supplemental schema catalog; it enriches field discovery without adding or overriding executable operations.

Reference sources: [NinjaOne Public API v2 JSON](https://app.ninjarmm.com/apidocs/NinjaRMM-API-v2.json) and [supplemental NinjaOne core-resources YAML](https://github.com/amitdabhade43/N1_local_agent/blob/feature/ninjaone-spec-field-awareness/ninjaOne-API-core-resources.yaml). Review both when changing endpoint routing, request/response validation, schema discovery, role membership or device-access behavior.
To compare or refresh it from NinjaOne's official OpenAPI URL, run `python scripts/sync_ninjaone_api_catalog.py --check` (check only) or `python scripts/sync_ninjaone_api_catalog.py` (safe atomic update). The sync script validates OpenAPI format and catalog size and refuses an unexpected catalog downgrade unless explicitly overridden. The agent can also refresh on startup with `NINJA_SPEC_REFRESH=1`; it validates the downloaded document and replaces the file atomically.

The current specification contains 315 operations across 254 paths:
- **416 component schemas** and **2,485 top-level schema properties** are bundled. The published NinjaOne API documentation currently lists the same 315 operations and 416 models (Public API 2.0, `2.0.9-draft`).
- **151 GET** read operations.
- **91 POST**, **30 PATCH**, and **20 PUT** operations in the source specification.
- **23 DELETE** operations are blocked.
- A further **7 POST operations explicitly perform delete actions** and are also blocked.
- The resulting catalog exposes **285 operations**: 151 GET, 84 POST, 30 PATCH and 20 PUT.

Capabilities:
- Search API operations by endpoint name, description, tags, parameters, and request/response fields.
- Search every component-schema field and every operation parameter, request-body field and response field with `search_fields`; results include exact field paths, types, descriptions, required flags, enums, formats and read/write constraints where published.
- `inspect_api` returns a lossless field catalog for an operation, paginated when necessary. It does not silently stop at the first 35 properties or depth four; use its `schema_fields_next_offset` to retrieve remaining fields.
- Search/indexing traverses nested schemas and enum values deeply, including array item objects and composed schemas.
- Response shaping preserves nested non-secret fields and supports dotted field selection/filtering. Credential-like values (passwords, tokens, secrets, keys and authorization values) are redacted.
- Inspect the exact operation schema, required parameters, enums, and request body before calling it.
- Execute validated GET requests and POST operations explicitly documented as read-only queries (for example, listing tickets by board); filter, count, group, and paginate where the OpenAPI request/response schemas define an integer ID cursor, opaque nextCursor/pageInfo cursor, or ticket-board lastCursorId cursor; unknown pagination is marked partial.
- Prepare state-changing POST/PUT/PATCH requests using OpenAPI request schemas. The agent displays the exact method, path, query and body; it does not send the mutation until you click **Approve and execute**.
- Approval is tied to the originating chat session, expires after 10 minutes, and can be used once. Rejecting or clearing the conversation discards the pending action.
- Delete operations are excluded from discovery and blocked again at the HTTP execution layer. This includes POST endpoints whose path or operation description explicitly indicates deletion.

Every write requires both the Management OAuth scope and an explicit user approval. NinjaOne's own role permissions remain authoritative. Script execution, reboot, patch actions, decommissioning, policy changes and other state-changing operations are treated as writes and require approval.

For count-only questions such as "total device access count of a user", the Native backend returns the count from the complete `accessibleDeviceIds` array and does not fetch or print the device inventory. The complete ID array is preserved (not truncated to 50) for every resolved end-user record. List requests still resolve device names and display results in groups of 20.

Technician account type and technician-role membership are distinct API concepts. `GET /v2/users?userType=TECHNICIAN` filters user records by account type; `GET /v2/user/roles?roleType=TECHNICIAN` returns technician-type roles with their `members` array. The Native count recipe for the wording "users in technician role" counts distinct member IDs across those roles (so a user assigned to multiple technician roles is counted once) and discloses partial role-inventory results instead of claiming a complete total. Do not substitute the technician account count for the technician-role membership count without saying which metric is being reported.

Person-access reporting follows the fields actually exposed by the API: the agent resolves end users through `GET /v2/user/end-users`, preserves the complete `accessibleDeviceIds` list (not just the first 50), and displays long lists in groups of 20. `assignedDeviceIds` are shown separately and are never counted as accessible devices. The documented `PATCH /v2/user/end-user/{id}/device-access` operation can add or remove up to 100 accessible device IDs per request; the agent must check current access first, avoid re-adding IDs already present, and prepare changes for explicit UI approval. This direct device-access operation is for end users only; the published spec does not expose the equivalent operation for technicians. `GET /v2/users?includeRoles=true` provides user device IDs and role names. Technician roles and members are readable, but this specification has no GET endpoint for reading role `organizationPermissions` (only a PATCH setter). The agent must not invent technician organization-access totals.

**Current transport limitation:** five multipart operations are catalogued but not yet executable through the JSON chat interface: `uploadTempAttachments`, `uploadKnowledgeBaseArticles`, `createRelatedItem`, `createComment`, and `updateScanGroup` (CSV upload). They are not silently converted into JSON; a session-bound file attachment workflow is required.

## MCP backend

Set `AGENT_BACKEND=mcp`. The app discovers tools exposed by the configured MCP server. Its available capabilities are limited to the tools that server actually exposes; the current local MCP server may expose fewer operations than the full NinjaOne API specification.

## Notes

- Qwen/VL screenshot uploads are enabled only when the selected Foundry model is identified as vision-capable.
- Chat and pending-approval state are held in backend memory and cleared when the backend restarts.
- Keep the web server bound to loopback unless authentication and network protections are added.
- Local model tool-calling reliability varies; the Native backend uses deterministic API discovery and schema validation to reduce dependence on model-generated tool syntax.


## Unified spec-driven agent workflow

Native and MCP are execution interfaces to one user-facing agent workflow. The bundled ninja_spec.json is the executable source of truth: the agent searches the operation catalog, inspects the selected contract and fields, resolves entity IDs, validates parameters and request bodies, and uses the resulting live data to answer.

- Reads: GET and specification-confirmed read-only POST queries may run directly. Pagination is followed only when the OpenAPI request and response schemas establish a safe cursor. Counts and lists disclose incomplete pagination or display truncation.
- Writes: documented non-delete JSON and URL-encoded POST, PUT and PATCH operations are approval-gated. The exact method, path, query and body are presented before execution. A chat message such as "yes" does not approve a write; the user must press Approve and execute.
- Safety: DELETE and explicit delete operations remain blocked. Ambiguous targets, missing required fields, unsupported payloads and incomplete identity searches fail closed rather than guessing.
- MCP approval: every call/raw_call is matched to the same local JSON OpenAPI specification and its parameters/body are validated before execution. The Local Agent intercepts the NinjaOne gateway's call/raw_call tools and compatible execute_endpoint tools. Write requests are held server-side and invoked only after the approval button is clicked; the upstream call/raw_call tools do not accept an approval-token argument.
- Native tool use: requests that need live NinjaOne evidence trigger a tool-call retry if the model initially responds with prose. The Native backend requests tool_choice=required where the OpenAI-compatible local provider supports it, and otherwise falls back to an explicit tool-call instruction with fail-closed response checks.
- Coverage limits: multipart and file-upload operations can be discovered in the specification but are not executed through the current chat transport. The agent must explain this boundary instead of claiming that an upload occurred.

Simple unfiltered collection counts and lists can be routed from the loaded OpenAPI catalog without hard-coded endpoint tables. Filtered, relational, entity-specific and investigative requests use the full tool-using workflow.


## Generic execution planning, verification and progress evidence

The Native backend now creates a structured execution outline for each model-routed request using the loaded OpenAPI operation index. The outline records the request intent (read, mutation, or blocked destructive action), the route selected, the top specification-ranked candidate operations, their HTTP methods and paths, whether each is read-only or approval-gated, and the safety constraints that apply. This is an inspectable execution summary, not private model chain-of-thought.

The Native activity stream includes an `execution_plan` event before model tool execution. Each live `call_api` and `resolve_entity` result also receives a separate `verification` event. The shared result verifier checks the JSON response envelope, required result shape, explicit API/validation errors, approval-prepared state, and partial/truncated pagination markers. A partial result is never labelled complete. A prepared write is explicitly distinguished from an executed write.

This is a first reusable verification layer, not proof that every business-level interpretation is correct. The model must still match returned fields and filters to the user's request; write completion must still be established from the approval action's NinjaOne response. The verifier does not infer missing fields or silently promote a partial result to a complete tenant-wide count.

Deterministic recipes remain as fast paths for narrow, high-confidence workflows. They should be treated as optimizations over the common specification-driven engine, not as the only way the agent can support an API operation. New resource support should preferentially use the OpenAPI operation/field index, shared entity resolution, request validation, pagination handling and shared verification instead of adding another question-specific regex recipe.


## Live Execution Studio

Open `/static/agent-execution-studio.html` for the detailed execution timeline. Native mode streams the specification plan, model-selected NinjaOne tool calls, tool responses, verification results, timing events and approval requests as the runtime reports them. Direct-route events are replayed into the same timeline format so the viewer remains consistent.

The timeline is an operational trace, not a transcript of private model reasoning. It shows actual selected operations and their arguments/results, plus concise runtime status messages; it does not expose hidden chain-of-thought or invent progress for work that has not happened. Tool responses and verification details can be expanded per event. State-changing requests remain visibly pending until the user approves the exact action; DELETE remains blocked.

## ClawSpring-inspired agent runtime

The separate `feature/clawspring-inspired-agent-architecture` branch introduces reusable orchestration patterns while retaining NinjaOne's OpenAPI contract as the authority:

- **Shared tool registry:** Native tools and dynamically discovered MCP execution tools are registered through one registry. It stores each tool's schema, handler, read-only/concurrency metadata and category; it supports lazy and asynchronous handlers and validates required arguments/types before dispatch.
- **Specialist routing and team planning:** Requests are classified into inventory, people, access, policy, ticketing, automation or general specialist lanes. Cross-resource requests can select up to three relevant specialists and combine their domain guidance into one coordinated model request. This avoids launching several simultaneous local Qwen inference calls while still giving the planner the right domain coverage.
- **Skills:** Trusted repository-local Markdown skills are loaded from `skills/` and only the skills matching the selected specialist team are injected into the active request context. This keeps detailed operational rules modular instead of growing one giant system prompt.
- **Task lifecycle and events:** Native runs are tracked as queued/running/completed/failed tasks. Runtime events are published through an isolated event bus so UI subscribers cannot break execution.
- **Bounded read-only specialist execution:** The runtime exposes `SubagentManager.run_many` for independent read-only specialist jobs, with a configurable fan-out cap, isolated child context, task lifecycle events and per-specialist failure isolation. Mutating specialists are rejected from this parallel path; state changes still use the foreground approval workflow. The current native model path coordinates specialist guidance in one model call rather than fanning out multiple local-model calls.
- **Loop and budget controls:** Native model turns start with a configurable 20-iteration cap (maximum 40), a configurable wall-clock budget, and duplicate-tool-call detection. Repeating the same tool and arguments more than twice is blocked instead of burning the remaining model budget.
- **Live chat activity:** The main chat renders real tool calls, results, verification, task status and approval requests as events arrive. The detailed Execution Studio remains available for the expanded operational trace.

Native execution limits can be adjusted in the local, untracked `.env` file:

```dotenv
NINJA_AGENT_MAX_STEPS=20
NINJA_AGENT_MAX_SECONDS=180
```

The step count is a model-turn budget, not a limit on the number of NinjaOne records returned. Pagination still follows the OpenAPI cursor contract, and the wall-clock/iteration guards do not weaken write approval or the DELETE block.

The runtime deliberately does not import ClawSpring's coding-agent permission model, workspace manipulation, shell execution, or worktree behavior. Those concepts are not appropriate for a NinjaOne tenant-operations agent. Any future subagent must inherit the same NinjaOne tool registry, OpenAPI validation, entity-resolution rules, approval gate and destructive-operation policy.

## Local API security

The approve endpoint executes NinjaOne writes, so `/api/*` is protected:

- Every `/api/*` request (except `/api/health`) needs the `x-n1-token` header. The token is generated per launch (or taken from `N1_API_TOKEN`) and injected only into the pages this app serves (`/` and `/static/agent-execution-studio.html`), so other websites and DNS-rebinding pages cannot call the API.
- Requests must carry an allowed `Host` header (`127.0.0.1`, `localhost`, `[::1]` by default; override with `ALLOWED_HOSTS`).
- The app refuses to start on a non-loopback `HOST` unless both `N1_API_TOKEN` and `ALLOWED_HOSTS` are set. Put it behind TLS if you do.
- HTML is served with `X-Frame-Options: DENY` so the approval buttons cannot be framed.
- Limits: this does not protect against malware already running as your user (it can fetch `/` and read the token), and the in-memory approvals/token are per process, so run a single worker.

An approval is only consumed once it can actually execute: if `NINJA_SCOPE` lacks `management` the prepared action stays pending (until its 10-minute expiry) so you can fix `.env` and approve the same card.

## Specialist orchestration

`AgentRegistry` picks specialists by whole-word keyword match (plural-tolerant, weighted; per-agent `weights` override the defaults, `min_score` sets a threshold). `SubagentManager` runs read-only specialists in parallel with: depth limit 1, at most 4 children **per parent task** (use `begin_request()` and pass its id as `parent_task_id`), recursive secret scrubbing of the context passed to children (optional `context_allowlist`), and a wait timeout (`NINJA_AGENT_MAX_SECONDS`) after which a slow specialist is reported as failed. Threads cannot be killed, so runners must also enforce their own HTTP/LLM timeouts. Mutating specialists are never run in parallel; writes stay in the foreground approval flow.

## Audit log

Every write approval is recorded in `logs/n1-audit.log` (JSON lines, rotating 5 MB x 5; change with `N1_AUDIT_LOG`, or set it to `off`). Events: `action_prepared`, `action_approved`, `action_rejected`, `action_expired`, `action_blocked` (missing `management` scope), `action_executed`, `action_failed`, `action_not_found` (unknown or replayed action IDs), plus `batch_item_executed` / `batch_item_failed` per device and a `batch_executed` summary for bulk moves.

Only an allowlist of fields is written (action and operation IDs, method, path, backend, status code, counts, error class). Request bodies, query strings, headers, tokens and credentials cannot be logged, and the chat session ID is stored only as a short hash. Errors returned to the UI keep NinjaOne HTTP statuses and validation messages but never raw exception text; the rest goes to the server log.

Chat histories and pending approvals are held in bounded in-memory stores (sessions expire after 24 h or beyond 200 sessions; 50 native / 100 MCP pending approvals). They are per process, so run a single worker.

## Development

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.lock
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m pytest -q
```

- `requirements.txt` / `requirements-dev.txt` hold the loose, human-edited constraints. `requirements.lock` / `requirements-dev.lock` are the exact, cross-platform pins that `run.ps1` and CI install. Regenerate them after editing the `.txt` files: `uv pip compile requirements.txt --universal --python-version 3.12 -o requirements.lock` (same for the dev file).
- `run.ps1` installs dependencies only when the lock file changed and starts the app with `python app.py`, which loads `.env` itself (`HOST` defaults to `127.0.0.1`, `PORT` to `8080`).
- CI (`.github/workflows/ci.yml`) runs ruff (syntax errors and undefined names) and the test suite on Ubuntu and Windows for every push and pull request.

## Security model

Prompt injection cannot be prevented: anything the model reads (device names, ticket text, notes, custom fields) may contain instructions, and a model can be fooled. N1 therefore assumes the model *will* sometimes be fooled and limits what a fooled model can do, in code:

| Threat | Control (enforced in code, not by the prompt) |
|---|---|
| Injected text makes the agent change something | Every POST/PUT/PATCH needs a human click on an approval card built from server-side data; DELETE is blocked; approvals are single-use, session-bound and expire |
| Injected text steers the agent to a dangerous write | `n1_policy.HIGH_RISK_OPERATION_IDS` (run script on device, webhooks, technicians, roles and permissions, policies, device and invoice approval, installer) can never be prepared; no card is created. Re-checked when the card is approved. Enable one deliberately with `N1_ALLOW_HIGH_RISK_OPERATIONS=<operationId>,...` in `.env` (the model cannot change this) |
| A new API operation silently skips approval | Approval-free non-GET operations are an explicit allowlist (`READ_ONLY_POST_OPERATION_IDS`); tests fail when the OpenAPI spec adds a sensitive write that nobody has classified |
| Forged or deceptive approval card | Cards are produced only from the server's pending-action store; tool output can never create one. Card text (summary, method, path, body) is never model-written |
| Approval fatigue | At most 10 pending cards per chat |
| Credential theft / SSRF | Request paths must be a single `/`-rooted path (no `@host`, `.host`, `//`, dot-segments, control characters) before the bearer token is attached; credential, routing and method-override headers are never forwarded; MCP requests containing control characters are refused |
| Data leaving through the browser | Strict CSP (no external origins at all), no markup rendering of model output (`textContent` only), framing blocked |
| Unnoticed attacks | Tool results containing instruction-like text are flagged to the model (`security_notice`) and logged (`injection_suspected`, without the content); every approval event is in the audit log |

The system prompts also start with security rules, but they are defence in depth only. Residual risk: a fooled model can still *propose* an allowed write (for example a contact edit) and the human gate is then the control, so read the card. CI runs ruff, bandit and pip-audit against the hash-pinned lock files.

## Device counts by domain and reports (Native backend)

Ask, for example, "how many devices are in contoso.com" or "give me a report of devices in corp.contoso.com".

- **Domain** means the DNS suffix of each device's `dnsName` (`pc-01.corp.contoso.com` is in `corp.contoso.com`). Matching is by whole label, so `notcorp.contoso.com` and `corp.contoso.com.au` are never counted for `corp.contoso.com`. The Windows Active Directory domain is not part of the bulk device list, so it is not available; devices without an FQDN cannot be matched (the answer states how many).
- **Ambiguity is never guessed.** If devices sit under several matching domains (`contoso.com`, `corp.contoso.com`, `eu.contoso.com`, ...), the agent lists numbered options with device counts and waits for your choice. If nothing matches, it offers near matches. The count always covers the complete inventory and is refused if the inventory could not be read completely.
- **Reports** are created only when you ask. The chat shows a *Report ready* card with a **Download CSV** button. Files are kept in server memory for one hour, are bound to your chat session, are limited to 50,000 rows / 5 MB, and require the API token. Spreadsheet formulas in device names (`=`, `+`, `-`, `@`) are neutralised so opening the file cannot execute anything. Creation and download are written to the audit log.
- **Not supported:** emailing reports and scheduled/recurring reports. The agent says so instead of pretending. (Email would be a data-exfiltration channel and scheduling needs an always-running service, so both need explicit design decisions first.)
- A `where` filter on a field that no record has now returns a warning instead of a silent `0`.
