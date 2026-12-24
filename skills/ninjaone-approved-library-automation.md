---
name: ninjaone-approved-library-automation
description: Safe discovery, approval-gated execution, and activity verification for scripts already in the NinjaOne automation library.
agents: automation
---

# NinjaOne approved-library automation

## Mandatory execution boundary

- Never write, generate, upload, modify, or execute arbitrary PowerShell, Bash, shell, batch, JavaScript, or other script source.
- Only run a custom script that is already present in the NinjaOne automation library and is marked active.
- Never use `call_api` for `runScriptOnDevice`. Use only `run_library_script`.
- Never pass source code, command text, or free-form script content as parameters.
- Only pass name/value parameters declared by the selected library script. If a required value is missing, ask the user rather than inventing it.
- Parameter values must be single tokens accepted by the tool's conservative parameter validator. If a value contains spaces or shell metacharacters, explain that this workflow does not currently support that value format; do not try to escape or rewrite it as code.
- Treat script execution as a high-impact remote action. Show the exact device, script name, script ID, declared parameters, and run-as identity in the approval request.
- Execution must pass through the shared UI approval engine. Never call the HTTP transport with an unapproved script request.
- Recheck that the script remains active and available for the target device immediately before the approved request is submitted.
- Never retry a script-run POST automatically. If the request outcome is ambiguous, inspect activity evidence instead of submitting again.

## Required workflow

1. Resolve the requested device to an exact NinjaOne device ID.
2. Use `list_automation_scripts` to find an active library script by name, description, or language. Do not request or expose script source.
3. Use `get_device_scripting_options` for the exact device. Confirm the selected custom script ID is present with type `SCRIPT`; check language and architecture compatibility.
4. Read the script's declared parameters and variables. Validate required values and any dropdown options. Do not invent parameter values or run-as credentials.
5. Use `run_library_script` to prepare the exact request. The tool validates the library entry, device compatibility, parameter names, and run-as option, then creates an approval card. Wait for explicit approval.
6. After approval, describe the API response as **submitted**, not completed.
7. Use `verify_library_script_execution` with the exact device ID, script name, and `submitted_at` timestamp returned by the approval result. Report success only when a matching NinjaOne activity has `activityResult=SUCCESS`. Report failure only when a matching activity has `activityResult=FAILURE`. Treat missing, ambiguous, or incomplete activity evidence as unverified.

## Response rules

- Clearly distinguish: discovered, compatible, awaiting approval, submitted, in progress, completed successfully, completed with failure, and unverified.
- A successful HTTP response from the run endpoint proves only that NinjaOne accepted the request; it does not prove the script completed.
- If no matching activity is found, state that the returned activity window did not contain a match. Do not claim the script failed or did not run.
- Include the script name, target device, and evidence status in the concise user-facing summary. Keep raw activity details collapsed unless requested.
