import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from urllib.parse import parse_qs, urlsplit

import user_auth


def test_loopback_alias_redirects_to_oauth_hostname(monkeypatch):
    monkeypatch.setenv("NINJA_REDIRECT_URI", "http://localhost:8080/oauth/callback")
    app = FastAPI()
    app.add_middleware(user_auth.BrowserMiddleware)

    @app.get("/{path:path}")
    async def echo(path: str):
        return {"path": path, "browser": user_auth.browser.get()}

    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        response = client.get(
            "/oauth/callback?code=example&state=example-state",
            follow_redirects=False,
        )

    assert response.status_code == 307
    assert response.headers["location"] == (
        "http://localhost:8080/oauth/callback?code=example&state=example-state"
    )
    assert "set-cookie" not in response.headers


def test_browser_cookie_is_reused_for_callback(monkeypatch):
    monkeypatch.setenv("NINJA_REDIRECT_URI", "http://localhost:8080/oauth/callback")
    app = FastAPI()
    app.add_middleware(user_auth.BrowserMiddleware)

    @app.get("/{path:path}")
    async def echo(path: str):
        return {"browser": user_auth.browser.get()}

    with TestClient(app, base_url="http://localhost:8080") as client:
        first = client.get("/start")
        second = client.get("/oauth/callback")

    assert first.status_code == second.status_code == 200
    assert first.json()["browser"] == second.json()["browser"]
    assert "n1_user=" in first.headers["set-cookie"]


def test_technician_token_endpoint_does_not_reuse_machine_token_override(monkeypatch):
    monkeypatch.setenv("NINJA_TOKEN_URL", "https://eu.ninjarmm.com/oauth/token")
    monkeypatch.delenv("NINJA_USER_TOKEN_URL", raising=False)
    import ninja_agent as core
    monkeypatch.setattr(core, "BASE", "https://eu.ninjarmm.com")
    monkeypatch.setattr(core, "TOKEN_URL", "https://eu.ninjarmm.com/oauth/token")
    monkeypatch.setattr(user_auth, "_default_redirect_uri", lambda: "http://127.0.0.1:8080/oauth/callback")
    config = user_auth._config()
    assert config["token"] == "https://eu.ninjarmm.com/ws/oauth/token"


def test_login_url_uses_ninjaone_web_authorization_parameters(monkeypatch):
    config = {
        "id": "client-id",
        "secret": "client-secret",
        "redirect": "http://localhost:8080/oauth/callback",
        "scope": "monitoring management offline_access",
        "authorize": "https://eu.ninjarmm.com/ws/oauth/authorize",
        "token": "https://eu.ninjarmm.com/oauth/token",
    }
    monkeypatch.setattr(user_auth, "_config", lambda: config)
    token = user_auth.browser.set("browser-login-url")
    try:
        url = user_auth.login_url()
        query = parse_qs(urlsplit(url).query)
        assert urlsplit(url).path == "/ws/oauth/authorize"
        assert query["response_type"] == ["code"]
        assert query["client_id"] == ["client-id"]
        assert query["client_secret"] == ["client-secret"]
        assert query["redirect_uri"] == [config["redirect"]]
        assert query["scope"] == [config["scope"]]
        assert len(query["state"][0]) >= 24
    finally:
        user_auth.browser.reset(token)


def test_login_url_requires_web_client_secret(monkeypatch):
    config = {
        "id": "client-id", "secret": "", "redirect": "http://localhost:8080/oauth/callback",
        "scope": "monitoring management offline_access",
        "authorize": "https://eu.ninjarmm.com/ws/oauth/authorize",
        "token": "https://eu.ninjarmm.com/oauth/token",
    }
    monkeypatch.setattr(user_auth, "_config", lambda: config)
    token = user_auth.browser.set("browser-no-secret")
    try:
        with pytest.raises(ValueError, match="client ID and client secret"):
            user_auth.login_url()
    finally:
        user_auth.browser.reset(token)


def test_oauth_state_is_bound_to_same_browser_and_consumed_once(monkeypatch):
    config = {
        "id": "client-id",
        "secret": "client-secret",
        "redirect": "http://localhost:8080/oauth/callback",
        "scope": "monitoring management offline_access",
        "authorize": "https://eu.ninjarmm.com/ws/oauth/authorize",
        "token": "https://eu.ninjarmm.com/ws/oauth/token",
    }
    monkeypatch.setattr(user_auth, "_config", lambda: config)
    calls = []
    monkeypatch.setattr(user_auth, "_request_token", lambda form, sid: calls.append((form, sid)))

    token = user_auth.browser.set("browser-A")
    try:
        login = user_auth.login_url()
        state = parse_qs(urlsplit(login).query)["state"][0]
        user_auth.complete("authorization-code", state)
        assert calls == [(
            {"grant_type": "authorization_code", "code": "authorization-code",
             "redirect_uri": config["redirect"]},
            "browser-A",
        )]
        with pytest.raises(ValueError, match="not found in this app process"):
            user_auth.complete("authorization-code", state)
    finally:
        user_auth.browser.reset(token)


def test_token_exchange_falls_back_to_ws_endpoint_on_404(monkeypatch):
    config = {
        "id": "client-id",
        "secret": "client-secret",
        "redirect": "http://localhost:8080/oauth/callback",
        "scope": "monitoring management offline_access",
        "authorize": "https://eu.ninjarmm.com/ws/oauth/authorize",
        "token": "https://eu.ninjarmm.com/ws/oauth/token",
    }
    monkeypatch.setattr(user_auth, "_config", lambda: config)
    monkeypatch.delenv("NINJA_USER_TOKEN_URL", raising=False)
    responses = [
        type("Response", (), {"status_code": 404, "text": "not found"})(),
        type("Response", (), {
            "status_code": 200,
            "json": lambda self: {"access_token": "user-access-token", "expires_in": 3600},
        })(),
    ]
    calls = []
    def post(url, **kwargs):
        calls.append((url, kwargs))
        return responses.pop(0)
    monkeypatch.setattr(user_auth.requests, "post", post)
    user_auth._users.pop("browser-token-fallback", None)
    user_auth._request_token(
        {"grant_type": "authorization_code", "code": "auth-code",
         "redirect_uri": config["redirect"]},
        "browser-token-fallback",
    )
    assert [call[0] for call in calls] == [
        "https://eu.ninjarmm.com/ws/oauth/token",
        "https://eu.ninjarmm.com/oauth/token",
    ]
    assert calls[0][1]["data"]["client_secret"] == "client-secret"
    assert user_auth._users["browser-token-fallback"]["access"] == "user-access-token"


def test_oauth_state_rejects_different_browser_session(monkeypatch):
    config = {
        "id": "client-id",
        "secret": "client-secret",
        "redirect": "http://localhost:8080/oauth/callback",
        "scope": "monitoring management offline_access",
        "authorize": "https://eu.ninjarmm.com/ws/oauth/authorize",
        "token": "https://eu.ninjarmm.com/ws/oauth/token",
    }
    monkeypatch.setattr(user_auth, "_config", lambda: config)

    token = user_auth.browser.set("browser-A")
    try:
        login = user_auth.login_url()
        state = parse_qs(urlsplit(login).query)["state"][0]
        other_token = user_auth.browser.set("browser-B")
        try:
            with pytest.raises(ValueError, match="different browser hostname/session"):
                user_auth.complete("authorization-code", state)
        finally:
            user_auth.browser.reset(other_token)
    finally:
        user_auth.browser.reset(token)
