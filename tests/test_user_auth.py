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
