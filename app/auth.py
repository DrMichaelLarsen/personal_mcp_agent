from __future__ import annotations

import hmac
import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

# Everything else requires the key, so routes added later are protected by default.
PUBLIC_PATHS = frozenset({"/health"})
# cloudflared forwards these on every tunneled request.
CLOUDFLARE_HEADERS = ("cf-connecting-ip", "cf-ray")


def _presented_key(request: Request) -> str | None:
    api_key = request.headers.get("x-api-key")
    if api_key:
        return api_key
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" and token else None


def install_api_key_auth(app: FastAPI, api_key: str | None, own_auth_paths: frozenset[str] = frozenset()) -> None:
    """own_auth_paths: exact paths that check sign-in themselves (the Claude connector's OAuth)."""
    expected = (api_key or "").strip().encode()
    if not expected:
        logger.warning(
            "PPMCP_API_KEY is not set; LAN requests are unauthenticated and tunneled requests are refused.",
            extra={"event": "api.auth.disabled"},
        )

    @app.middleware("http")
    async def require_api_key(request: Request, call_next):
        # request.url is rebuilt from the Host header, so a crafted Host can change
        # its path. The ASGI scope holds the path that is actually routed.
        path = request.scope["path"]
        if path in PUBLIC_PATHS or path in own_auth_paths:
            return await call_next(request)

        if not expected:
            if any(header in request.headers for header in CLOUDFLARE_HEADERS):
                return JSONResponse(
                    status_code=503,
                    content={"detail": "API key is not configured; public access is disabled."},
                )
            return await call_next(request)

        presented = _presented_key(request)
        if presented is None or not hmac.compare_digest(presented.encode(), expected):
            logger.warning(
                "Rejected request without a valid API key.",
                extra={
                    "event": "api.auth.rejected",
                    "context": {"path": path, "cf_connecting_ip": request.headers.get("cf-connecting-ip")},
                },
            )
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid API key."},
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)
