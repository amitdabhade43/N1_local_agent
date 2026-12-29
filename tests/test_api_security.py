import time

import pytest
from starlette.testclient import TestClient

import n1_security
import ninja_agent
import ninja_native
import user_auth


@pytest.fixture(scope="module")
def client():
    import app as app_module
    with TestClient(app_module.app, base_url="http://127.0.0.1") as c:
        c.token = app_module.API_TOKEN
        yield c


def test_api_requires_token(client):
    assert client.post("/api/actions/x/reject", json={"session_id": "s"}).status_code == 401
    assert client.get("/api/config").status_code == 401


def test_wrong_token_rejected(client):
    r = client.post("/api/actions/x/reject", json={"session_id": "s"},
                    headers={"x-n1-token": "nope"})
    assert r.status_code == 401


def test_non_ascii_token_does_not_crash(client):
    r = client.post("/api/actions/x/reject", json={"session_id": "s"},
                    headers={"x-n1-token": "é".encode("latin-1")})
    assert r.status_code == 401


def test_valid_token_reaches_handler(client):
    r = client.post("/api/actions/x/reject", json={"session_id": "s"},
                    headers={"x-n1-token": client.token})
    assert r.status_code == 200
    assert r.json()["ok"] is False  # unknown action, but auth passed


def test_health_is_public(client):
    assert client.get("/api/health").status_code != 401


def test_technician_login_and_status_do_not_require_machine_credentials(client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(
        app_module.ninja_native, "_ensure",
        lambda: pytest.fail("technician OAuth must not initialize client-credentials API access"),
    )
    monkeypatch.setattr(
        app_module.user_auth, "login_url",
        lambda: "https://eu.ninjarmm.com/ws/oauth/authorize?state=test",
    )
    headers = {"x-n1-token": client.token}
    status = client.post("/api/ninja-auth/status", headers=headers)
    login = client.post("/api/ninja-auth/login", headers=headers)
    assert status.status_code == 200
    assert "signed_in" in status.json()
    assert login.status_code == 200
    assert login.json()["url"].endswith("state=test")


def test_script_catalog_route_uses_technician_context(client, monkeypatch):
    import app as app_module
    import script_batch
    monkeypatch.setattr(app_module.user_auth, "signed_in", lambda: True)
    monkeypatch.setattr(app_module.ninja_native, "_ensure_script_catalog", lambda: None)

    def scripts_in_user_context():
        assert app_module.user_auth.user_api_context.get() is True
        return [{"id": 71, "name": "Approved inventory check"}]

    monkeypatch.setattr(script_batch, "scripts", scripts_in_user_context)
    response = client.post(
        "/api/script-run/scripts",
        headers={"x-n1-token": client.token},
        json={"session_id": "test-script-panel"},
    )
    assert response.status_code == 200
    assert response.json()["scripts"][0]["id"] == 71


def test_foreign_host_header_rejected(client):
    r = client.get("/", headers={"host": "evil.example.com"})
    assert r.status_code == 400


@pytest.mark.parametrize("path", ["/", "/static/index.html", "/static/agent-execution-studio.html"])
def test_html_carries_token_and_frame_protection(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert client.token in r.text
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_other_static_files_still_served(client):
    # The explicit studio route must not break the static mount.
    assert client.get("/static/index.html").status_code == 200


def test_token_is_not_exposed_by_api(client):
    r = client.get("/api/config", headers={"x-n1-token": client.token})
    assert client.token not in r.text


def test_inject_token_without_head_tag():
    out = n1_security.inject_token("<p>hi</p>", "tok")
    assert out.startswith("<script>") and "tok" in out and out.endswith("<p>hi</p>")


def test_inject_token_cannot_break_out_of_script_tag():
    out = n1_security.inject_token("<head></head>", 'a"</script><img src=x onerror=1>')
    assert out.count("</script>") == 1  # only the shim's own closing tag
    assert "<img" not in out


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2"])
def test_loopback_bind_allowed(host, monkeypatch):
    monkeypatch.delenv("N1_API_TOKEN", raising=False)
    n1_security.assert_safe_bind(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "myhost.corp"])
def test_non_loopback_bind_refused_without_opt_in(host, monkeypatch):
    monkeypatch.delenv("N1_API_TOKEN", raising=False)
    monkeypatch.delenv("ALLOWED_HOSTS", raising=False)
    with pytest.raises(RuntimeError):
        n1_security.assert_safe_bind(host)


def test_non_loopback_bind_allowed_with_token_and_hosts(monkeypatch):
    monkeypatch.setenv("N1_API_TOKEN", "x" * 32)
    monkeypatch.setenv("ALLOWED_HOSTS", "n1.corp")
    n1_security.assert_safe_bind("0.0.0.0")


@pytest.mark.parametrize("question", [
    "i want script list",
    "list scripts",
    "show automation scripts",
])
def test_chat_script_list_uses_technician_session_without_machine_credentials(question, monkeypatch):
    import script_batch

    browser_token = user_auth.browser.set("chat-script-list-test-browser")
    try:
        monkeypatch.setattr(
            ninja_native, "_ensure",
            lambda: pytest.fail("script-list fast path must not require machine credentials"),
        )
        monkeypatch.setattr(ninja_native, "_ensure_script_catalog", lambda: None)
        monkeypatch.setattr(user_auth, "access_token", lambda force=False: "technician-token")
        monkeypatch.setattr(user_auth, "signed_in", lambda: True)

        def scripts_in_technician_context():
            assert user_auth.user_api_context.get() is True
            return [{"id": 71, "name": "Approved inventory check",
                     "language": "PowerShell", "os": ["WINDOWS"]}]

        monkeypatch.setattr(script_batch, "scripts", scripts_in_technician_context)
        answer, activity = ninja_native._try_fast_path("chat-script-list", question)
        assert "Approved inventory check" in answer
        assert "ID 71" in answer
        assert activity[0]["tool"] == "list_automation_scripts"
    finally:
        user_auth.browser.reset(browser_token)


def test_chat_script_list_explains_technician_sign_in_without_machine_fallback(monkeypatch):
    import script_batch

    browser_token = user_auth.browser.set("chat-script-list-unsigned-browser")
    try:
        monkeypatch.setattr(
            ninja_native, "_ensure",
            lambda: pytest.fail("script-list fast path must not require machine credentials"),
        )
        monkeypatch.setattr(user_auth, "access_token", lambda force=False: None)
        monkeypatch.setattr(
            script_batch, "scripts",
            lambda: pytest.fail("unsigned requests must not reach the NinjaOne API"),
        )
        answer, activity = ninja_native._try_fast_path("chat-script-list", "i want script list")
        assert "Sign in to NinjaOne" in answer
        assert activity[0]["stage"] == "technician_sign_in_required"
    finally:
        user_auth.browser.reset(browser_token)


def _pending(action_id="a1", session_id="s1"):
    return {
        "action_id": action_id, "session_id": session_id, "operation_id": "op",
        "method": "PATCH", "path": "/v2/x", "query": {}, "body": {}, "headers": {},
        "media_type": "application/json", "summary": "",
        "expires_at": time.time() + 60,
    }


def test_missing_management_scope_keeps_action_pending(monkeypatch):
    monkeypatch.setattr(ninja_agent, "SCOPE", "monitoring")
    monkeypatch.setitem(ninja_agent._pending_actions, "a1", _pending())
    result = ninja_agent.execute_pending_action("a1", "s1")
    assert result["ok"] is False and "management" in result["error"]
    assert "a1" in ninja_agent._pending_actions  # not burned


def test_action_consumed_once_when_scope_present(monkeypatch):
    calls = []
    monkeypatch.setattr(ninja_agent, "SCOPE", "monitoring management")
    monkeypatch.setattr(ninja_agent, "http_request", lambda *a, **k: calls.append(1) or {"ok": 1})
    monkeypatch.setitem(ninja_agent._pending_actions, "a2", _pending("a2"))
    assert ninja_agent.execute_pending_action("a2", "s1")["ok"] is True
    assert "a2" not in ninja_agent._pending_actions
    assert ninja_agent.execute_pending_action("a2", "s1")["ok"] is False
    assert len(calls) == 1
