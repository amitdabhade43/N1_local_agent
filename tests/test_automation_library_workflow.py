import json
import unittest
from pathlib import Path
from unittest.mock import patch

import ninja_agent as core
import script_batch
import user_auth
import ninja_native
from ninja_openapi import build_operations


class AutomationLibraryWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.original = {
            "OPS": core.OPS,
            "IDX": core.IDX,
            "SPEC_DATA": core.SPEC_DATA,
            "SCOPE": core.SCOPE,
        }
        self.spec = {
            "openapi": "3.0.1",
            "paths": {
                "/v2/automation/scripts": {
                    "get": {
                        "operationId": "getAutomationScripts",
                        "summary": "List all available automation scripts",
                        "description": "Returns the approved automation library.",
                        "responses": {"200": {"content": {"application/json": {
                            "schema": {"type": "array", "items": {"type": "object",
                                "properties": {
                                    "id": {"type": "integer"},
                                    "name": {"type": "string"},
                                    "active": {"type": "boolean"},
                                    "language": {"type": "string"},
                                    "scriptParameters": {"type": "array", "items": {"type": "string"}},
                                    "scriptVariables": {"type": "array", "items": {"type": "object"}},
                                }}
                        }}}}},
                    }
                },
                "/v2/device/{id}/scripting/options": {
                    "get": {
                        "operationId": "requestScriptingOptions",
                        "summary": "Device scripting options",
                        "parameters": [{"name": "id", "in": "path", "required": True,
                                        "schema": {"type": "integer"}}],
                        "responses": {"200": {"content": {"application/json": {
                            "schema": {"type": "object", "properties": {
                                "scripts": {"type": "array", "items": {"type": "object"}},
                                "credentials": {"type": "object"},
                            }}
                        }}}},
                    }
                },
                "/v2/device/{id}/activities": {
                    "get": {
                        "operationId": "getDeviceActivities",
                        "summary": "Device activities",
                        "parameters": [{"name": "id", "in": "path", "required": True,
                                        "schema": {"type": "integer"}}],
                        "responses": {"200": {"content": {"application/json": {
                            "schema": {"type": "object", "properties": {
                                "activities": {"type": "array", "items": {"type": "object",
                                    "properties": {
                                        "id": {"type": "integer"},
                                        "activityTime": {"type": "number"},
                                        "deviceId": {"type": "integer"},
                                        "activityType": {"type": "string"},
                                        "statusCode": {"type": "string"},
                                        "activityResult": {"type": "string"},
                                        "sourceName": {"type": "string"},
                                        "subject": {"type": "string"},
                                        "message": {"type": "string"},
                                        "seriesUid": {"type": "string"},
                                    }}
                            }}
                        }}}}},
                    }
                },
                "/v2/device/{id}/script/run": {
                    "post": {
                        "operationId": "runScriptOnDevice",
                        "summary": "Run script or built-in action",
                        "description": "Run a library script on a device.",
                        "parameters": [{"name": "id", "in": "path", "required": True,
                                        "schema": {"type": "integer"}}],
                        "requestBody": {"content": {"application/json": {
                            "schema": {"type": "object", "properties": {
                                "type": {"type": "string", "enum": ["ACTION", "SCRIPT"]},
                                "id": {"type": "integer"},
                                "uid": {"type": "string"},
                                "parameters": {"type": "string"},
                                "runAs": {"type": "string"},
                            }}
                        }}},
                        "responses": {"200": {"description": "Accepted"}},
                    }
                },
            },
        }
        core.SPEC_DATA = self.spec
        core.OPS = build_operations(self.spec)
        core.IDX = core.Index(core.OPS)
        core.SCOPE = "monitoring management"
        core.set_active_session("automation-session")
        core.clear_pending_session("automation-session")
        self.script = {
            "id": 71,
            "name": "Approved inventory check",
            "description": "Collects inventory details.",
            "active": True,
            "language": "PowerShell",
            "scriptParameters": ["siteName"],
            "scriptVariables": [],
        }
        self.options = {
            "scripts": [{"type": "SCRIPT", "id": 71, "name": "Approved inventory check",
                         "language": "PowerShell", "architecture": ["x64"]}],
            "credentials": {"roles": ["SYSTEM"], "credentials": []},
        }

    def tearDown(self):
        core.clear_pending_session("automation-session")
        core.clear_active_session()
        core.OPS = self.original["OPS"]
        core.IDX = self.original["IDX"]
        core.SPEC_DATA = self.original["SPEC_DATA"]
        core.SCOPE = self.original["SCOPE"]

    def _prepare(self, **overrides):
        args = {"device_id": 9001, "script_id": 71, "parameters": {"siteName": "North"}, "run_as": "SYSTEM"}
        args.update(overrides)
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=self.options
        ):
            return json.loads(core.t_run_library_script(args))

    def test_script_panel_reads_use_technician_token_without_machine_fallback(self):
        class Response:
            status_code = 200
            content = b"{}"
            text = ""

            @staticmethod
            def json():
                return {"scripts": []}

            @staticmethod
            def raise_for_status():
                return None

        core._cache.clear()
        browser_token = user_auth.browser.set("script-panel-test-browser")
        context_token = user_auth.user_api_context.set(True)
        try:
            with patch.object(user_auth, "access_token", return_value="technician-access-token"), \
                 patch.object(core, "token", side_effect=AssertionError("machine token must not be used")), \
                 patch.object(core.requests, "request", return_value=Response()) as request:
                result = core.http_request("GET", "/v2/automation/scripts")
            self.assertEqual(result, {"scripts": []})
            self.assertEqual(
                request.call_args.kwargs["headers"]["Authorization"],
                "Bearer technician-access-token",
            )

            with patch.object(user_auth, "access_token", return_value=None), \
                 patch.object(core, "token", side_effect=AssertionError("machine token fallback is forbidden")) as machine_token:
                with self.assertRaisesRegex(ValueError, "technician session"):
                    core.http_request("GET", "/v2/automation/scripts")
                machine_token.assert_not_called()
        finally:
            user_auth.user_api_context.reset(context_token)
            user_auth.browser.reset(browser_token)
            core._cache.clear()

    def test_script_catalog_bootstrap_does_not_require_machine_credentials(self):
        catalog = {"getAutomationScripts": {"method": "GET", "path": "/v2/automation/scripts"}}
        with patch.object(core, "OPS", {}), patch.object(core, "load_ops", return_value=catalog) as load:
            result = ninja_native._ensure_script_catalog()
        self.assertEqual(result, catalog)
        load.assert_called_once_with()

    def test_device_scripting_options_fetches_unfiltered_credentials(self):
        with patch.object(core, "http_get", return_value={
            "credentials": {"roles": ["SYSTEM", "CURRENT_USER"], "credentials": []},
            "scripts": [],
        }) as request:
            result = core._device_script_options(9001, "PowerShell")
        self.assertEqual(result["credentials"]["roles"], ["SYSTEM", "CURRENT_USER"])
        request.assert_called_once_with("/v2/device/9001/scripting/options", {})

    def test_batch_run_as_options_preserve_union_and_report_device_support(self):
        device_rows = [
            {"id": 9001, "name": "WIN-01", "os": "WINDOWS"},
            {"id": 9002, "name": "WIN-02", "os": "WINDOWS"},
        ]
        responses = {
            9001: {"scripts": [{"type": "SCRIPT", "id": 71}],
                   "credentials": {"roles": ["SYSTEM", "CURRENT_USER"], "credentials": []}},
            9002: {"scripts": [{"type": "SCRIPT", "id": 71}],
                   "credentials": {"roles": ["SYSTEM"], "credentials": []}},
        }
        with patch.object(script_batch, "devices", return_value=device_rows), patch.object(
            core, "_script_by_id", side_effect=AssertionError("options must not reload the script catalog")
        ) as script_lookup, patch.object(
            core, "_device_script_options", side_effect=lambda device_id, language=None: responses[device_id]
        ):
            result = script_batch.options(71, ["WIN-01", "WIN-02"])
        script_lookup.assert_not_called()
        by_id = {item["id"]: item for item in result["run_as"]}
        self.assertEqual(set(by_id), {
            "system", "CURRENT_USER", "loggedonuser",
            "SR_LOCAL_ADMINISTRATOR", "SR_DOMAIN_ADMINISTRATOR",
        })
        self.assertEqual(by_id["system"]["available_on"], ["WIN-01", "WIN-02"])
        self.assertEqual(by_id["CURRENT_USER"]["available_on"], ["WIN-01"])
        self.assertEqual(by_id["system"]["name"], "System")
        self.assertEqual(by_id["loggedonuser"]["name"], "Current Logged on User")
        self.assertEqual(by_id["SR_LOCAL_ADMINISTRATOR"]["name"], "Preferred Windows Local Admin")
        self.assertEqual(by_id["SR_DOMAIN_ADMINISTRATOR"]["name"], "Preferred Windows Domain Admin")

    def test_batch_run_as_options_include_system_when_api_returns_no_credentials(self):
        device_rows = [
            {"id": 9001, "name": "WIN-01", "os": "WINDOWS"},
            {"id": 9002, "name": "WIN-02", "os": "WINDOWS"},
        ]
        responses = {
            device_id: {
                "scripts": [{"type": "SCRIPT", "id": 71}],
                "credentials": {"roles": [], "credentials": []},
            }
            for device_id in (9001, 9002)
        }
        with patch.object(script_batch, "devices", return_value=device_rows), patch.object(
            core, "_script_by_id", side_effect=AssertionError("options must not reload the script catalog")
        ) as script_lookup, patch.object(
            core, "_device_script_options", side_effect=lambda device_id, language=None: responses[device_id]
        ):
            result = script_batch.options(71, ["WIN-01", "WIN-02"])
        script_lookup.assert_not_called()
        self.assertEqual(result["run_as"], [
            {"id": "system", "name": "System", "available_on": ["WIN-01", "WIN-02"],
             "reported_by_ninjaone": False, "documented_builtin": True},
            {"id": "loggedonuser", "name": "Current Logged on User", "available_on": ["WIN-01", "WIN-02"],
             "reported_by_ninjaone": False, "documented_builtin": True},
            {"id": "SR_LOCAL_ADMINISTRATOR", "name": "Preferred Windows Local Admin", "available_on": ["WIN-01", "WIN-02"],
             "reported_by_ninjaone": False, "documented_builtin": True},
            {"id": "SR_DOMAIN_ADMINISTRATOR", "name": "Preferred Windows Domain Admin", "available_on": ["WIN-01", "WIN-02"],
             "reported_by_ninjaone": False, "documented_builtin": True},
        ])

    def test_platform_specific_system_run_as_values(self):
        device_rows = [
            {"id": 9003, "name": "LINUX-01", "os": "LINUX_SERVER"},
            {"id": 9004, "name": "MAC-01", "os": "MAC"},
        ]
        responses = {
            device_id: {
                "scripts": [{"type": "SCRIPT", "id": 71}],
                "credentials": {"roles": [], "credentials": []},
            }
            for device_id in (9003, 9004)
        }
        with patch.object(script_batch, "devices", return_value=device_rows), patch.object(
            core, "_script_by_id", return_value=self.script
        ), patch.object(core, "_device_script_options", side_effect=lambda device_id, language=None: responses[device_id]):
            result = script_batch.options(71, ["LINUX-01", "MAC-01"])
        by_id = {item["id"]: item for item in result["run_as"]}
        self.assertEqual(set(by_id), {"SR_LINUX_SCRIPT", "SR_MAC_SCRIPT"})
        self.assertEqual(by_id["SR_LINUX_SCRIPT"]["name"], "System")
        self.assertEqual(by_id["SR_LINUX_SCRIPT"]["available_on"], ["LINUX-01"])
        self.assertEqual(by_id["SR_MAC_SCRIPT"]["name"], "System")
        self.assertEqual(by_id["SR_MAC_SCRIPT"]["available_on"], ["MAC-01"])

    def test_library_discovery_returns_metadata_without_script_source(self):
        row = dict(self.script, scriptSource="Write-Host should never be exposed")
        with patch.object(core, "_automation_script_rows", return_value=[row]):
            result = json.loads(core.t_list_automation_scripts({"query": "inventory"}))
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["scripts"][0]["id"], 71)
        self.assertNotIn("scriptSource", json.dumps(result))
        self.assertIn("never retrieves script source", result["note"])

    def test_script_discovery_defaults_to_full_catalog_and_uses_real_metadata_filters(self):
        rows = [
            dict(self.script, id=index, name=f"Inventory script {index}",
                 operatingSystems=["Windows"] if index % 2 else ["Linux"],
                 architecture=["x64"], createdOn=1739212666.936035)
            for index in range(1, 82)
        ]
        with patch.object(core, "_automation_script_rows", return_value=rows):
            all_scripts = json.loads(core.t_list_automation_scripts({}))
            windows = json.loads(core.t_list_automation_scripts({"operating_system": "Windows", "architecture": "x64"}))
            inactive = json.loads(core.t_list_automation_scripts({"active": False}))
        self.assertEqual(all_scripts["total"], 81)
        self.assertEqual(all_scripts["returned"], 81)
        self.assertFalse(all_scripts["truncated"])
        self.assertEqual(len(all_scripts["scripts"]), 81)
        self.assertNotIn("category", json.dumps(all_scripts).casefold())
        self.assertEqual(windows["total"], 41)
        self.assertTrue(all(row["operatingSystems"] == ["Windows"] for row in windows["scripts"]))
        self.assertEqual(inactive["total"], 0)

    def test_script_discovery_reports_when_api_pagination_is_not_proven_complete(self):
        rows = core.FetchRows([dict(self.script)], complete=False, note="Only the returned page is available.")
        with patch.object(core, "_automation_script_rows", return_value=rows):
            result = json.loads(core.t_list_automation_scripts({}))
        self.assertFalse(result["catalog_complete"])
        self.assertEqual(result["catalog_note"], "Only the returned page is available.")
        self.assertEqual(result["total"], 1)

    def test_script_discovery_honors_explicit_limit_and_reports_truncation(self):
        rows = [dict(self.script, id=index) for index in range(1, 12)]
        with patch.object(core, "_automation_script_rows", return_value=rows):
            result = json.loads(core.t_list_automation_scripts({"limit": 10}))
        self.assertEqual(result["total"], 11)
        self.assertEqual(result["returned"], 10)
        self.assertTrue(result["truncated"])

    def test_script_run_is_prepared_for_approval_and_uses_only_library_metadata(self):
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=self.options
        ), patch.object(core, "http_request") as request:
            result = json.loads(core.t_run_library_script({
                "device_id": 9001, "script_id": 71,
                "parameters": {"siteName": "North"}, "run_as": "SYSTEM",
            }))
        self.assertTrue(result["approval_required"])
        self.assertEqual(result["path"], "/v2/device/9001/script/run")
        self.assertEqual(result["body"], {
            "type": "SCRIPT", "id": 71, "parameters": "siteName=North", "runAs": "SYSTEM"
        })
        self.assertIn("Approved inventory check", result["summary"])
        self.assertNotIn("script", result["body"])
        request.assert_not_called()

    def test_system_run_as_is_allowed_without_a_credential_api_entry(self):
        options = dict(self.options, credentials={"roles": [], "credentials": []})
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=options
        ):
            result = json.loads(core.t_run_library_script({
                "device_id": 9001, "script_id": 71,
                "parameters": {"siteName": "North"}, "run_as": "system",
            }))
        self.assertTrue(result["approval_required"])
        self.assertEqual(result["body"]["runAs"], "system")

    def test_all_documented_builtin_run_as_values_are_validated(self):
        options = dict(self.options, credentials={"roles": [], "credentials": []})
        for run_as in (
            "system", "loggedonuser", "SR_LOCAL_ADMINISTRATOR",
            "SR_DOMAIN_ADMINISTRATOR", "SR_MAC_SCRIPT", "SR_LINUX_SCRIPT",
        ):
            with self.subTest(run_as=run_as), patch.object(
                core, "_script_by_id", return_value=self.script
            ), patch.object(core, "_device_script_options", return_value=options):
                result = json.loads(core.t_run_library_script({
                    "device_id": 9001, "script_id": 71,
                    "parameters": {"siteName": "North"}, "run_as": run_as,
                }))
            self.assertTrue(result["approval_required"], result)

    def test_script_panel_approval_uses_web_oauth_management_scope(self):
        prepared = self._prepare()
        original_scope = core.SCOPE
        core.SCOPE = "monitoring"
        context_token = user_auth.user_api_context.set(True)
        try:
            with patch.object(user_auth, "_config", return_value={"scope": "monitoring management offline_access"}), \
                 patch.object(core, "_script_by_id", return_value=self.script), \
                 patch.object(core, "_device_script_options", return_value=self.options), \
                 patch.object(core, "http_request", return_value={"status": "accepted"}) as request:
                result = core.execute_pending_action(prepared["action_id"], "automation-session")
            self.assertTrue(result["ok"], result)
            request.assert_called_once()
        finally:
            user_auth.user_api_context.reset(context_token)
            core.SCOPE = original_scope

    def test_script_panel_approval_rejects_missing_web_management_scope_even_if_machine_scope_has_it(self):
        prepared = self._prepare()
        original_scope = core.SCOPE
        core.SCOPE = "monitoring management"
        context_token = user_auth.user_api_context.set(True)
        try:
            with patch.object(user_auth, "_config", return_value={"scope": "monitoring"}), \
                 patch.object(core, "http_request") as request:
                result = core.execute_pending_action(prepared["action_id"], "automation-session")
            self.assertFalse(result["ok"])
            self.assertIn("NINJA_USER_SCOPE", result["error"])
            self.assertIn(prepared["action_id"], core._pending_actions)
            request.assert_not_called()
        finally:
            user_auth.user_api_context.reset(context_token)
            core.SCOPE = original_scope

    def test_system_run_as_survives_approval_recheck_without_credential_api_entry(self):
        options = dict(self.options, credentials={"roles": [], "credentials": []})
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=options
        ), patch.object(core, "http_request", return_value={"status": "accepted"}) as request:
            prepared = json.loads(core.t_run_library_script({
                "device_id": 9001, "script_id": 71,
                "parameters": {"siteName": "North"}, "run_as": "system",
            }))
            self.assertTrue(prepared["approval_required"])
            result = core.execute_pending_action(prepared["action_id"], "automation-session")
        self.assertTrue(result["ok"])
        self.assertEqual(request.call_args.args[3]["runAs"], "system")

    def test_inactive_library_script_is_rejected(self):
        inactive = dict(self.script, active=False)
        with patch.object(core, "_script_by_id", return_value=inactive), patch.object(
            core, "_device_script_options", return_value=self.options
        ):
            result = json.loads(core.t_run_library_script({"device_id": 9001, "script_id": 71}))
        self.assertIn("active", result["error"].lower())
        self.assertNotIn("approval_required", result)

    def test_script_not_available_for_device_is_rejected(self):
        options = dict(self.options, scripts=[])
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=options
        ):
            result = json.loads(core.t_run_library_script({"device_id": 9001, "script_id": 71}))
        self.assertIn("not available", result["error"].lower())

    def test_undeclared_parameters_and_arbitrary_code_arguments_are_rejected(self):
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=self.options
        ):
            bad_parameter = json.loads(core.t_run_library_script({
                "device_id": 9001, "script_id": 71, "parameters": {"unlisted": "value"}
            }))
            arbitrary_code = json.loads(core.t_run_library_script({
                "device_id": 9001, "script_id": 71, "script": "Write-Host unsafe"
            }))
            unsafe_value = json.loads(core.t_run_library_script({
                "device_id": 9001, "script_id": 71, "parameters": {"siteName": "North Site; Write-Host unsafe"}
            }))
        self.assertEqual(bad_parameter["error"], "Library script validation failed")
        self.assertIn("Unknown script parameter", bad_parameter["details"][0])
        self.assertIn("cannot be safely encoded", unsafe_value["details"][0])
        self.assertIn("Unsupported script execution arguments", arbitrary_code["error"])

    def test_generic_call_api_cannot_bypass_library_script_workflow(self):
        with patch.object(core, "http_request") as request:
            result = json.loads(core.t_call({
                "operation_id": "runScriptOnDevice",
                "path_params": {"id": 9001},
                "body": {"type": "SCRIPT", "id": 71},
            }))
        self.assertIn("run_library_script", result["error"])
        request.assert_not_called()

    def test_approval_rechecks_library_and_device_then_reports_submission_not_completion(self):
        prepared = self._prepare()
        with patch.object(core, "_script_by_id", return_value=self.script), patch.object(
            core, "_device_script_options", return_value=self.options
        ), patch.object(core, "http_request", return_value={"status": "accepted"}) as request:
            result = core.execute_pending_action(prepared["action_id"], "automation-session")
        self.assertTrue(result["ok"])
        self.assertEqual(result["execution_status"], "submitted")
        self.assertEqual(result["script_name"], "Approved inventory check")
        self.assertEqual(result["device_id"], 9001)
        self.assertRegex(result["submitted_at"], r"^\d{4}-\d{2}-\d{2}T")
        self.assertIn("not successful script completion", result["message"])
        request.assert_called_once()
        self.assertTrue(request.call_args.kwargs["approved"])

    def test_approval_rejects_script_that_was_deactivated_after_preparation(self):
        prepared = self._prepare()
        with patch.object(core, "_script_by_id", side_effect=ValueError("Only active scripts")) as lookup, patch.object(
            core, "http_request"
        ) as request:
            result = core.execute_pending_action(prepared["action_id"], "automation-session")
        self.assertFalse(result["ok"])
        self.assertIn("Only active scripts", result["error"])
        request.assert_not_called()

    def test_automation_tools_are_registered_and_isolated_to_automation_specialist(self):
        declared = {item["function"]["name"] for item in core.TOOLS}
        self.assertEqual(declared, set(core.DISPATCH))
        automation_tools = {
            "list_automation_scripts", "get_device_scripting_options",
            "run_library_script", "verify_library_script_execution",
        }
        self.assertTrue(automation_tools <= declared)
        automation = core.NINJA_AGENTS.get("automation")
        general = core.NINJA_AGENTS.get("general")
        self.assertTrue(automation_tools <= automation.allowed_tools)
        self.assertTrue(automation_tools.isdisjoint(general.allowed_tools))
        self.assertFalse(core.NINJA_TOOL_REGISTRY.get("run_library_script").read_only)
        self.assertTrue(core.NINJA_TOOL_REGISTRY.get("verify_library_script_execution").read_only)
        skill = core.NINJA_SKILLS.for_agent("automation")
        self.assertIn("Never generate, accept, or execute arbitrary", automation.instructions)
        self.assertIn("Never write, generate, upload, modify, or execute arbitrary", skill)
        self.assertIn("activityResult=SUCCESS", skill)

    def test_intent_search_prioritizes_script_execution_and_library_discovery(self):
        self.assertEqual(core.IDX.search("run script on device", 1)[0]["id"], "runScriptOnDevice")
        self.assertEqual(core.IDX.search("find automation scripts", 1)[0]["id"], "getAutomationScripts")
        self.assertEqual(core.IDX.search("available scripts for device", 1)[0]["id"], "requestScriptingOptions")

    def test_activity_verification_requires_a_matching_script_and_reports_exit_result(self):
        with patch.object(core, "http_get", return_value={
            "activities": [{
                "id": 444, "activityTime": 1766500000, "deviceId": 9001,
                "activityType": "SCRIPTING", "statusCode": "COMPLETED",
                "activityResult": "SUCCESS", "sourceName": "Approved inventory check",
                "subject": "Approved inventory check completed",
            }]
        }) as request:
            result = json.loads(core.t_verify_library_script_execution({
                "device_id": 9001, "script_name": "Approved inventory check",
                "since": "2026-12-24T10:00:00Z",
            }))
        self.assertEqual(result["verification"], "completed_successfully")
        self.assertTrue(result["verified"])
        self.assertTrue(result["exact_script_name_match"])
        self.assertEqual(request.call_args.args[1]["activityType"], "SCRIPTING")
        self.assertEqual(request.call_args.args[1]["startTime"], "2026-12-24T10:00:00Z")

    def test_missing_activity_is_inconclusive_not_a_failed_execution(self):
        with patch.object(core, "http_get", return_value={"activities": []}):
            result = json.loads(core.t_verify_library_script_execution({
                "device_id": 9001, "script_name": "Approved inventory check"
            }))
        self.assertFalse(result["verified"])
        self.assertEqual(result["verification"], "not_found_in_recent_activity_window")

    def test_approval_ui_does_not_label_script_submission_as_completed(self):
        html = Path(core.__file__).with_name("static").joinpath("index.html").read_text(encoding="utf-8")
        self.assertIn("Script execution requested", html)
        self.assertIn("SUBMITTED", html)
        self.assertIn("evidence_backed:!scriptSubmitted", html)
        self.assertIn("completeness:scriptSubmitted?'partial':'verified'", html)


if __name__ == "__main__":
    unittest.main()
