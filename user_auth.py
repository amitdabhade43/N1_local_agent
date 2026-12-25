"""Per-browser technician sign-in (OAuth authorization code). Tokens are kept in memory only."""
import os, re, secrets, threading, time
from contextvars import ContextVar
from http.cookies import SimpleCookie
from urllib.parse import urlencode
import requests

# Only these calls use the technician's token; everything else keeps the API client token.
USER_PATHS = re.compile(r"^/v2/device/[^/]+/(script/run|scripting/options)$")
_state, _users, _lock = {}, {}, threading.Lock()
COOKIE = "n1_user"
# Which browser is making the current request. Empty means nobody: script runs are refused.
browser = ContextVar("ninja_browser", default="")


class BrowserMiddleware:
    """Give each browser its own id in an HttpOnly cookie. Pure ASGI, so streaming is unaffected."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        jar = SimpleCookie(dict(scope.get("headers") or []).get(b"cookie", b"").decode("latin-1"))
        known = jar[COOKIE].value if COOKIE in jar else ""
        sid = known or secrets.token_urlsafe(32)

        async def reply(message):
            if not known and message["type"] == "http.response.start":
                secure = "; Secure" if scope.get("scheme") == "https" else ""
                value = f"{COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax{secure}"
                message = {**message, "headers": [*message.get("headers", []), (b"set-cookie", value.encode())]}
            await send(message)

        previous = browser.set(sid)
        try:
            await self.app(scope, receive, reply)
        finally:
            browser.reset(previous)


def _config():
    import ninja_agent as core
    return {
        "id": os.getenv("NINJA_USER_CLIENT_ID") or core.CID,
        "secret": os.getenv("NINJA_USER_CLIENT_SECRET") or core.CSECRET,
        "redirect": os.getenv("NINJA_REDIRECT_URI", "http://localhost:8000/oauth/callback"),
        "scope": os.getenv("NINJA_USER_SCOPE", "monitoring management offline_access"),
        "authorize": os.getenv("NINJA_AUTHORIZE_URL") or core.BASE + "/oauth/authorize",
        "token": core.TOKEN_URL or core.BASE + "/oauth/token",
    }


def login_url():
    c, state = _config(), secrets.token_urlsafe(24)
    if not browser.get():
        raise ValueError("No browser session.")
    for old in [k for k, v in _state.items() if v[0] < time.time()]:
        _state.pop(old)
    _state[state] = (time.time() + 600, browser.get())
    return c["authorize"] + "?" + urlencode({
        "response_type": "code", "client_id": c["id"], "redirect_uri": c["redirect"],
        "scope": c["scope"], "state": state})


def _request_token(form, sid):
    c = _config()
    response = requests.post(c["token"], timeout=30,
                             data={**form, "client_id": c["id"], "client_secret": c["secret"]})
    if response.status_code != 200:
        raise ValueError(f"NinjaOne sign-in failed (HTTP {response.status_code}): {response.text[:200]}")
    data = response.json()
    tok = _users.setdefault(sid, {})
    tok.update(access=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)),
                refresh=data.get("refresh_token") or tok.get("refresh"))


def complete(code, state):
    expires, sid = _state.pop(state, (0, ""))
    # The browser finishing the sign-in must be the one that started it.
    if expires < time.time() or sid != browser.get():
        raise ValueError("Sign-in expired or was not started in this browser.")
    with _lock:
        _request_token({"grant_type": "authorization_code", "code": code,
                        "redirect_uri": _config()["redirect"]}, sid)


def signed_in():
    tok = _users.get(browser.get()) or {}
    return bool(tok.get("access") and (tok["exp"] > time.time() + 30 or tok.get("refresh")))


def access_token(force=False):
    with _lock:
        if not signed_in():
            return None
        sid = browser.get()
        if force or _users[sid]["exp"] <= time.time() + 30:
            try:
                _request_token({"grant_type": "refresh_token", "refresh_token": _users[sid]["refresh"]}, sid)
            except Exception:
                _users.pop(sid, None)
                return None
        return _users[sid]["access"]


def logout():
    _users.pop(browser.get(), None)
