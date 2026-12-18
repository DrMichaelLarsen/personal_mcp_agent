"""The connector's web addresses: discovery, sign-in (OAuth) and /mcp. They replace the API key on these
paths only (see PATHS and app/auth.py); every other route still needs the key."""
from __future__ import annotations

import json
import logging
import time
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from app.connector import oauth
from app.connector.oauth import OAuthError, OAuthStore
from app.connector.tools import PROTOCOLS, EmailTools, error, handle

logger = logging.getLogger(__name__)
PATHS = frozenset({"/mcp", "/oauth/register", "/oauth/authorize", "/oauth/token", "/.well-known/oauth-protected-resource",
                   "/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server"})
FIELDS = ("response_type", "client_id", "redirect_uri", "state", "scope", "code_challenge", "code_challenge_method", "resource")
MIN_PASSWORD = 12
MAX_BODY = 64 * 1024
NO_STORE = {"Cache-Control": "no-store"}
STYLE = """*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:20px;background:#f5f5f4;
color:#1c1917;font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}main{width:100%;max-width:420px;background:#fff;
border:1px solid #e7e5e4;border-radius:16px;padding:28px}h1{font-size:22px;line-height:1.3;margin:0 0 8px}p,ul{margin:0 0 16px;
color:#57534e}ul{padding-left:20px}label{display:block;font-weight:600;font-size:14px;margin:0 0 16px}input[type=password]{
display:block;width:100%;margin-top:4px;padding:11px 12px;font:inherit;border:1px solid #a8a29e;border-radius:10px}
.row{display:flex;gap:10px}.row .main{order:2}button{flex:1;padding:12px;font:inherit;font-weight:600;border-radius:10px;border:1px solid #a8a29e;
background:#fff;color:#1c1917;cursor:pointer}button.main{background:#1d4ed8;border-color:#1d4ed8;color:#fff}
:focus-visible{outline:3px solid #93c5fd;outline-offset:2px}.error{background:#fef2f2;color:#991b1b;border-radius:10px;
padding:10px 12px}small{display:block;margin-top:16px;color:#57534e}"""


def connector_enabled(settings) -> bool:
    cfg = settings.connector
    if not cfg.public_url and not cfg.password:
        return False
    if not cfg.public_url.startswith(("https://", "http://localhost", "http://127.0.0.1")) or len(cfg.password) < MIN_PASSWORD:
        logger.warning(f"The Claude connector is off: set PPMCP_CONNECTOR__PUBLIC_URL (https) and a PPMCP_CONNECTOR__PASSWORD "
                       f"of at least {MIN_PASSWORD} characters.", extra={"event": "connector.misconfigured"})
        return False
    return True


def state_path(settings) -> str:
    """Next to the Google token by default: that folder is writable and survives container updates."""
    if settings.connector.state_path:
        return settings.connector.state_path
    return str(Path(settings.gmail.token_path).parent / "connector.db") if settings.gmail.token_path else "data/connector.db"


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    html = (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)}</title>'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><style>{STYLE}</style></head>'
            f"<body><main><h1>{escape(title)}</h1>{body}</main></body></html>")
    return HTMLResponse(html, status, headers={
        **NO_STORE, "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"})


def _sign_in(params: dict, client: str, problem: str = "", status: int = 200) -> HTMLResponse:
    hidden = "".join(f'<input type="hidden" name="{k}" value="{escape(params.get(k) or "")}">' for k in FIELDS)
    note = f'<p class="error" role="alert">{escape(problem)}</p>' if problem else ""
    back = escape(urlsplit(params["redirect_uri"]).hostname or "")
    return _page(f"Let {client} file your emails?", f"""<p>It will be able to:</p>
<ul><li>See the subject, sender and attachment names of emails you forwarded for filing</li>
<li>File them in Notion, with the attachments saved in your Google Drive</li></ul><p>It can't read the rest of your email.</p>{note}
<form method="post" action="/oauth/authorize">{hidden}
<label>Connector password<input type="password" name="password" autocomplete="current-password" autofocus></label>
<div class="row"><button class="main" name="decision" value="allow">Allow</button>
<button name="decision" value="deny">Cancel</button></div></form>
<small>Only allow this if you just started it in Claude yourself. You'll go back to <b>{back}</b>.</small>""", status)


def _ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


async def _body(request: Request) -> bytes | None:
    """The request body, or None if it's too big. Stops reading as soon as it is."""
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY:
            return None
    return raw


def _form(raw: bytes | None) -> dict:
    return dict(parse_qsl((raw or b"").decode("utf-8", "replace"), keep_blank_values=True))


def build_router(store: OAuthStore, tools: EmailTools, public_url: str) -> APIRouter:
    router = APIRouter(include_in_schema=False)
    base = public_url.rstrip("/")
    resource = f"{base}/mcp"

    def oauth_error(exc: OAuthError) -> JSONResponse:
        return JSONResponse({"error": exc.error, "error_description": exc.description}, 400, headers=NO_STORE)

    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/mcp")
    async def resource_metadata() -> dict:
        return {"resource": resource, "authorization_servers": [base], "scopes_supported": [oauth.SCOPE],
                "bearer_methods_supported": ["header"], "resource_name": "Personal Agent: email to Notion"}

    @router.get("/.well-known/oauth-authorization-server")
    async def server_metadata() -> dict:
        return {"issuer": base, "authorization_endpoint": f"{base}/oauth/authorize", "token_endpoint": f"{base}/oauth/token",
                "registration_endpoint": f"{base}/oauth/register", "scopes_supported": [oauth.SCOPE],
                "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none"], "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": True}

    @router.post("/oauth/register")
    async def register(request: Request):
        key = f"register:{_ip(request)}"
        if store.limited(key, 30, 3600) or store.limited("register", 300, 3600):
            return JSONResponse({"error": "temporarily_unavailable"}, 429, headers={"Retry-After": "600"})
        store.count(key)
        store.count("register")
        raw = await _body(request)
        try:
            client = store.register(json.loads(raw or b""))
        except ValueError:
            return oauth_error(OAuthError("invalid_client_metadata", "Send JSON"))
        except OAuthError as exc:
            return oauth_error(exc)
        return JSONResponse({**client, "client_id_issued_at": int(time.time()), "token_endpoint_auth_method": "none",
                             "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}, 201, headers=NO_STORE)

    def check(params: dict):
        """The client's name, or the page or redirect that says what's wrong."""
        client = store.client_for(params.get("client_id") or "", params.get("redirect_uri") or "")
        if not client:
            return _page("Can't connect", '<p class="error">This connection request is out of date, or it would send you somewhere '
                                          "that isn't Claude. Remove the connector in Claude and add it again.</p>", 400)
        try:
            oauth.check_request(params, resource)
        except OAuthError as exc:
            return RedirectResponse(oauth.send_back(params, base, error=exc.error, error_description=exc.description), 303)
        return client

    @router.get("/oauth/authorize")
    async def authorize(request: Request):
        params = {k: request.query_params.get(k) for k in FIELDS}
        client = check(params)
        return _sign_in(params, client) if isinstance(client, str) else client

    @router.post("/oauth/authorize")
    async def allow(request: Request):
        form = _form(await _body(request))
        params = {k: form.get(k) for k in FIELDS}
        client = check(params)
        if not isinstance(client, str):
            return client
        if form.get("decision") != "allow":
            return RedirectResponse(oauth.send_back(params, base, error="access_denied"), 303)
        key = f"password:{_ip(request)}"
        if store.limited(key, 5, 900) or store.limited("password", 50, 3600):
            return _sign_in(params, client, "Too many wrong tries. Wait 15 minutes and try again.", 429)
        if not store.password_ok(form.get("password", "")):
            store.count(key)
            store.count("password")
            logger.warning("Wrong connector password.", extra={"event": "connector.auth.rejected", "context": {"ip": _ip(request)}})
            return _sign_in(params, client, "That password isn't right.", 401)
        code = store.create_code(params["client_id"], params["redirect_uri"], params["code_challenge"])
        logger.info("Connector allowed.", extra={"event": "connector.auth.allowed", "context": {"client": client}})
        return RedirectResponse(oauth.send_back(params, base, code=code), 303, headers=NO_STORE)

    @router.post("/oauth/token")
    async def token(request: Request):
        form = _form(await _body(request))
        get = lambda k: form.get(k, "")  # noqa: E731
        try:
            oauth.check_resource(get("resource"), resource)
            if get("grant_type") == "authorization_code":
                out = store.exchange_code(get("code"), get("client_id"), get("redirect_uri"), get("code_verifier"))
            elif get("grant_type") == "refresh_token":
                out = store.refresh(get("refresh_token"), get("client_id"))
            else:
                raise OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token")
        except OAuthError as exc:
            return oauth_error(exc)
        return JSONResponse(out, headers=NO_STORE)

    def origin_ok(request: Request) -> bool:
        """Browsers send Origin; Claude's servers normally don't. Other web pages have no business here."""
        origin = request.headers.get("origin")
        if not origin:
            return True
        try:
            u = urlsplit(origin)
            host = u.hostname or ""
        except ValueError:
            return False
        return host in ("localhost", "127.0.0.1") or origin == base or (
            u.scheme == "https" and (host in ("claude.ai", "claude.com") or host.endswith((".claude.ai", ".claude.com"))))

    @router.api_route("/mcp", methods=["GET", "POST", "DELETE"])
    async def mcp(request: Request):
        if not origin_ok(request):
            return JSONResponse(error(None, -32600, "Origin not allowed"), 403)
        scheme, _, presented = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not store.access_ok(presented.strip()):
            challenge = f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp", scope="{oauth.SCOPE}"'
            if scheme:
                challenge += ', error="invalid_token"'
            return JSONResponse({"error": "invalid_token", "error_description": "Sign in required"}, 401,
                                headers={"WWW-Authenticate": challenge})
        if request.method != "POST":  # no server-sent stream, and no sessions to end
            return Response(status_code=405, headers={"Allow": "POST"})
        version = request.headers.get("mcp-protocol-version")
        if version and version not in PROTOCOLS:  # a plain 400 is how newer clients learn to fall back
            return JSONResponse(error(None, -32600, "Unsupported MCP-Protocol-Version"), 400)
        raw = await _body(request)
        try:
            message = json.loads(raw or b"")
        except ValueError:
            return JSONResponse(error(None, -32700, "Not valid JSON"), 400)
        answer = await run_in_threadpool(handle, tools, message)
        return Response(status_code=202) if answer is None else JSONResponse(answer, headers=NO_STORE)

    return router


def install_connector(app: FastAPI, settings, gmail, workflow) -> None:
    """Add the connector's routes. Call only when connector_enabled(settings)."""
    cfg = settings.connector
    store = OAuthStore(state_path(settings), cfg.password, cfg.redirect_uris)
    app.include_router(build_router(store, EmailTools(gmail, workflow, settings), cfg.public_url))
