"""Per-browser technician sign-in (OAuth authorization code). Tokens are kept in memory only."""
import ipaddress
import os, re, secrets, threading, time
from contextvars import ContextVar
from http.cookies import SimpleCookie
from urllib.parse import urlencode, urlsplit
import requests

# Only these calls use the technician's token; everything else keeps the API client token.
USER_PATHS = re.compile(r"^/v2/device/[^/]+/(script/run|scripting/options)$")
_state, _users, _lock = {}, {}, threading.Lock()
_state_lock = threading.Lock()
COOKIE = "n1_user"
# Which browser is making the current request. Empty means nobody: script runs are refused.
browser = ContextVar("ninja_browser", default="")
# Set only while executing the dedicated Run Script panel API workflow.
user_api_context = ContextVar("ninja_user_api_context", default=False)


def _default_redirect_uri():
    host = os.getenv("HOST", "127.0.0.1").strip()
    if host in {"", "0.0.0.0", "::", "[::]"}:
        host = "localhost"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = os.getenv("PORT", "8080").strip() or "8080"
    return f"http://{host}:{port}/oauth/callback"


def _local_host(value):
    value = (value or "").strip().lower().rstrip(".")
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value.strip("[]")).is_loopback
    except ValueError:
        return False


def _canonical_local_origin(scope):
    """Return the configured OAuth origin when a request uses another loopback alias."""
    redirect = os.getenv("NINJA_REDIRECT_URI") or _default_redirect_uri()
    target = urlsplit(redirect)
    if target.scheme not in {"http", "https"} or not target.hostname or target.username or target.password:
        return None
    headers = dict(scope.get("headers") or [])
    host_header = headers.get(b"host", b"").decode("latin-1")
    request = urlsplit("//" + host_header)
    try:
        target_port = target.port or (443 if target.scheme == "https" else 80)
        request_port = request.port or (443 if scope.get("scheme") == "https" else 80)
    except ValueError:
        return None
    if not (_local_host(target.hostname) and _local_host(request.hostname)):
        return None
    if request_port != target_port or request.hostname.lower() == target.hostname.lower():
        return None
    return f"{target.scheme}://{target.netloc}"


class BrowserMiddleware:
    """Keep the UI and OAuth callback on one loopback host so the session cookie survives."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        canonical_origin = _canonical_local_origin(scope)
        if canonical_origin:
            path = scope.get("raw_path") or scope.get("path", "/").encode("utf-8")
            query = scope.get("query_string") or b""
            location = canonical_origin.encode("ascii") + path + (b"?" + query if query else b"")
            await send({
                "type": "http.response.start",
                "status": 307,
                "headers": [(b"location", location), (b"cache-control", b"no-store")],
            })
            await send({"type": "http.response.body", "body": b""})
            return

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
        "redirect": os.getenv("NINJA_REDIRECT_URI") or _default_redirect_uri(),
        "scope": os.getenv("NINJA_USER_SCOPE", "monitoring management offline_access"),
        "authorize": os.getenv("NINJA_AUTHORIZE_URL") or core.BASE + "/ws/oauth/authorize",
        "token": os.getenv("NINJA_USER_TOKEN_URL") or core.BASE + "/ws/oauth/token",
    }


def login_url():
    c, state = _config(), secrets.token_urlsafe(24)
    sid = browser.get()
    if not sid:
        raise ValueError("No browser session.")
    if not c["id"] or not c["secret"]:
        raise ValueError("NinjaOne Web OAuth sign-in requires a client ID and client secret. Set NINJA_USER_CLIENT_ID/SECRET or NINJA_CLIENT_ID/SECRET in .env.")
    now = time.time()
    with _state_lock:
        for old in [k for k, v in _state.items() if v[0] < now]:
            _state.pop(old, None)
        _state[state] = (now + 600, sid)
    return c["authorize"] + "?" + urlencode({
        "response_type": "code", "client_id": c["id"], "client_secret": c["secret"],
        "redirect_uri": c["redirect"], "scope": c["scope"], "state": state})


def _request_token(form, sid):
    c = _config()
    payload = {**form, "client_id": c["id"], "client_secret": c["secret"]}
    response = requests.post(c["token"], timeout=30, data=payload)
    # NinjaOne documents /ws/oauth/token for its Web authorization-code flow.
    # Some regional tenants also expose /oauth/token; mirror the native client
    # credential flow's compatibility fallback when the default route is absent.
    if (
        response.status_code in {404, 405}
        and not os.getenv("NINJA_USER_TOKEN_URL", "").strip()
    ):
        token_url = c["token"].rstrip("/")
        if token_url.endswith("/ws/oauth/token"):
            fallback_url = token_url[:-len("/ws/oauth/token")] + "/oauth/token"
        elif token_url.endswith("/oauth/token"):
            fallback_url = token_url[:-len("/oauth/token")] + "/ws/oauth/token"
        else:
            fallback_url = ""
        if fallback_url and fallback_url != token_url:
            response = requests.post(fallback_url, timeout=30, data=payload)
    if response.status_code != 200:
        raise ValueError(f"NinjaOne sign-in failed (HTTP {response.status_code}): {response.text[:200]}")
    data = response.json()
    tok = _users.setdefault(sid, {})
    tok.update(access=data["access_token"], exp=time.time() + int(data.get("expires_in", 3600)),
                refresh=data.get("refresh_token") or tok.get("refresh"))


def complete(code, state):
    if not code or not state:
        raise ValueError("NinjaOne callback is missing the authorization code or state. Start a new sign-in from the Local Agent.")

    with _state_lock:
        entry = _state.pop(state, None)
    if entry is None:
        raise ValueError("OAuth state was not found in this app process. The sign-in may have expired, the app may have restarted, or the callback may be from an old tab. Start a new sign-in.")
    expires, sid = entry
    if expires < time.time():
        raise ValueError("Sign-in expired after 10 minutes. Start a new sign-in.")
    if not sid or sid != browser.get():
        raise ValueError("The callback returned on a different browser hostname/session. Open the Local Agent using the registered redirect hostname and start a new sign-in.")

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
