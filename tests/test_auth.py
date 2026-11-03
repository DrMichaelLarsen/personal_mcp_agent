from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth import install_api_key_auth
from app.config import Settings

KEY = "test-key"
CLOUDFLARE = {"Cf-Connecting-Ip": "203.0.113.7", "Cf-Ray": "abc123-DEN"}


def make_client(api_key: str | None) -> TestClient:
    app = FastAPI()
    install_api_key_auth(app, api_key)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/workflows/process-inbox")
    async def process_inbox() -> dict:
        return {"ran": True}

    return TestClient(app)


def test_settings_read_api_key_from_environment(monkeypatch):
    monkeypatch.setenv("PPMCP_API_KEY", KEY)
    assert Settings(_env_file=None).api_key == KEY


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-API-Key": "wrong"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": f"Basic {KEY}"},
        {"Authorization": "Bearer"},
        {"X-API-Key": "tést".encode("latin-1")},
    ],
)
def test_missing_or_wrong_key_is_rejected(headers):
    response = make_client(KEY).post("/workflows/process-inbox", headers=headers)
    assert response.status_code == 401
    assert "ran" not in response.text


@pytest.mark.parametrize("headers", [{"X-API-Key": KEY}, {"Authorization": f"Bearer {KEY}"}, {"authorization": f"bearer {KEY}"}])
def test_valid_key_is_accepted(headers):
    response = make_client(KEY).post("/workflows/process-inbox", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"ran": True}


def test_key_is_required_on_lan_too():
    # cloudflared can reach the app from a private address, so the source IP must not grant access.
    assert make_client(KEY).post("/workflows/process-inbox").status_code == 401


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/not-a-route", "/health/"])
def test_everything_except_health_requires_key(path):
    assert make_client(KEY).get(path, follow_redirects=False).status_code == 401


def test_health_stays_public():
    assert make_client(KEY).get("/health", headers=CLOUDFLARE).status_code == 200


def test_crafted_host_header_cannot_reach_a_protected_route():
    response = make_client(KEY).post("/workflows/process-inbox", headers={"Host": "example.com/health?"})
    assert response.status_code == 401
    assert "ran" not in response.text


@pytest.mark.parametrize("api_key", [None, "", "   "])
def test_without_key_lan_stays_open_but_cloudflare_is_refused(api_key):
    client = make_client(api_key)
    assert client.post("/workflows/process-inbox").status_code == 200
    assert client.post("/workflows/process-inbox", headers=CLOUDFLARE).status_code == 503
    assert client.post("/workflows/process-inbox", headers={"Cf-Ray": "abc123-DEN"}).status_code == 503
