"""The Claude connector: OAuth sign-in, and filing forwarded emails. Gmail, Drive and Notion are fakes."""
from __future__ import annotations

import base64
import hashlib
import threading
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.gmail_client import GmailClient
from app.auth import install_api_key_auth
from app.config import ConnectorConfig, Settings
from app.connector import oauth
from app.connector.oauth import OAuthStore
from app.connector.routes import PATHS, build_router, connector_enabled, state_path
from app.connector.tools import EmailTools
from app.schemas.email import EmailMessage, ProcessEmailsInput
from app.schemas.tasks import TaskCreateInput
from app.workflows.process_emails.graph import ProcessEmailsWorkflow
from tests.fakes import FakeDriveClient, FakeGmailClient, make_attachment
from tests.test_services_and_workflows import build_context

BASE = "https://agent.example.test"
KEY = "the-api-key"
PASSWORD = "correct horse battery"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


class Gmail(FakeGmailClient):
    """Labels work like the real ones: a processed email stops matching the query."""

    def list_waiting(self, query, max_count):
        return [{"id": m.id, "subject": m.subject, "sender": m.sender, "received": None, "labels": m.labels,
                 "attachments": [{"name": a.filename, "size_bytes": a.size_bytes} for a in m.attachments]}
                for m in self.messages if "Processed" not in m.labels][:max_count]

    def get_message(self, message_id):
        return next(m for m in self.messages if m.id == message_id)

    def mark_processed(self, email_id, processed_label):
        super().mark_processed(email_id, processed_label)
        self.get_message(email_id).labels.append(processed_label)


def email(id, subject="Fw: Flyer", labels=("note",), files=("flyer.pdf",)):
    return EmailMessage(id=id, thread_id="t", subject=subject, sender="me@example.test", body="For reference.",
                        labels=list(labels), attachments=[make_attachment(f, "data") for f in files])


class World:
    def __init__(self, tmp_path, wait=5.0):
        self.settings, self.notion, projects, matching, self.tasks, notes, calendar, service, _ = build_context()
        self.settings.attachments.mode = "drive_link"
        self.gmail, self.drive = Gmail([]), FakeDriveClient()
        service.gmail, service.drive = self.gmail, self.drive
        self.workflow = ProcessEmailsWorkflow({
            "email_service": service, "matching_service": matching, "project_service": projects,
            "task_service": self.tasks, "note_service": notes, "calendar_service": calendar})
        self.store = OAuthStore(str(tmp_path / "connector.db"), PASSWORD)
        self.tools = EmailTools(self.gmail, self.workflow, self.settings, wait_seconds=wait)
        app = FastAPI()
        install_api_key_auth(app, KEY, PATHS)
        app.include_router(build_router(self.store, self.tools, BASE + "/"))

        @app.post("/workflows/process-inbox")
        def process_inbox():
            return {"ran": True}

        self.client = TestClient(app, base_url=BASE)

    def register(self, uris=(CALLBACK,)):
        return self.client.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": list(uris)})

    def params(self, client_id, **kw):
        return {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "s", "scope": "email:file",
                "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": BASE + "/mcp", **kw}

    def allow(self, p, password=PASSWORD, decision="allow", **headers):
        return self.client.post("/oauth/authorize", data={**p, "password": password, "decision": decision}, headers=headers,
                                follow_redirects=False)

    def trade(self, code, client_id, **kw):
        return self.client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                                      "redirect_uri": CALLBACK, "code_verifier": VERIFIER, **kw})

    def renew(self, token, client_id):
        return self.client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id})

    def connect(self):
        cid = self.register().json()["client_id"]
        r = self.trade(answer(self.allow(self.params(cid)))["code"], cid)
        assert r.status_code == 200, r.text
        self.token = r.json()["access_token"]
        return {**r.json(), "client_id": cid}

    def rpc(self, method, params=None, token=None, **headers):
        return self.client.post("/mcp", headers={"Authorization": f"Bearer {token or self.token}", **headers},
                                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def call(self, tool, ok=True, **args):
        r = self.rpc("tools/call", {"name": tool, "arguments": args}).json()["result"]
        assert r["isError"] is not ok, r
        return r["structuredContent"] if ok else r["content"][0]["text"]


def answer(r):
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith(CALLBACK + "?"), r.headers["location"]
    return {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}


@pytest.fixture()
def w(tmp_path):
    return World(tmp_path)


# --- Who gets in ------------------------------------------------------------------

def test_closed_without_signing_in_and_the_key_and_tokens_stay_apart(w):
    for method in ("get", "post", "delete"):
        r = getattr(w.client, method)("/mcp")
        assert r.status_code == 401 and f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
    assert w.rpc("tools/list", token=KEY).status_code == 401
    assert w.client.post("/mcp", headers={"X-API-Key": KEY}).status_code == 401
    t = w.connect()
    assert w.rpc("tools/list").status_code == 200
    assert w.rpc("tools/list", token=t["refresh_token"]).status_code == 401
    for h in ({"Authorization": f"Bearer {t['access_token']}"}, {"X-API-Key": t["access_token"]}, {}):
        assert w.client.post("/workflows/process-inbox", headers=h).status_code == 401
    assert w.client.post("/workflows/process-inbox", headers={"X-API-Key": KEY}).json() == {"ran": True}
    for path in ("/mcp/", "/oauth/other", "/.well-known/openid-configuration", "/docs"):
        assert w.client.get(path, follow_redirects=False).status_code == 401  # only the exact paths are exempt


def test_discovery(w):
    for p in ("", "/mcp"):
        d = w.client.get("/.well-known/oauth-protected-resource" + p).json()
        assert d["resource"] == BASE + "/mcp" and d["authorization_servers"] == [BASE]
    a = w.client.get("/.well-known/oauth-authorization-server").json()
    assert a["issuer"] == BASE and a["code_challenge_methods_supported"] == ["S256"]


def test_only_claude_can_register_and_get_a_code(w):
    for uri in ("https://evil.test/cb", "https://claude.ai.evil.test/api/mcp/auth_callback", "http://localhost@evil.test/cb",
                "http://127.0.0.1:99999/cb", "javascript:alert(1)", 7):
        assert w.register([uri]).json()["error"] == "invalid_redirect_uri", uri
    for body in (b"[1]", b"nope", b"x" * 100_000, b""):
        assert w.client.post("/oauth/register", content=body).status_code == 400
    cid = w.register().json()["client_id"]
    for p in (w.params("unknown"), w.params(cid, redirect_uri="https://evil.test/cb"), w.params(cid, redirect_uri="")):
        for r in (w.client.get("/oauth/authorize", params=p, follow_redirects=False), w.allow(p)):
            assert r.status_code == 400 and "location" not in r.headers
    for change, err in (({"code_challenge_method": "plain"}, "invalid_request"), ({"resource": "https://x.test/mcp"}, "invalid_target"),
                        ({"scope": "admin"}, "invalid_scope"), ({"response_type": "token"}, "unsupported_response_type")):
        assert answer(w.allow(w.params(cid, **change)))["error"] == err
    local = w.register(["http://localhost/callback"]).json()["client_id"]
    assert w.client.get("/oauth/authorize", params=w.params(local, redirect_uri="http://localhost:3118/callback")).status_code == 200


def test_the_page_needs_the_password_and_limits_guessing(w):
    cid = w.register().json()["client_id"]
    page = w.client.get("/oauth/authorize", params=w.params(cid, state='"><script>x</script>'))
    assert 'type="password"' in page.text and "<script>" not in page.text and "claude.ai" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert page.text.index('value="allow"') < page.text.index('value="deny"')  # Enter means Allow
    assert answer(w.allow(w.params(cid), decision="deny"))["error"] == "access_denied"
    codes = [w.allow(w.params(cid), password=p).status_code for p in ("", "wrong", "wrong", "wrong", "wrong", "wrong")]
    assert codes == [401] * 5 + [429]
    assert w.allow(w.params(cid)).status_code == 429  # even the right one, from that address
    assert answer(w.allow(w.params(cid), **{"CF-Connecting-IP": "203.0.113.9"}))["code"]


def test_codes_and_refresh_tokens(w):
    cid, other = w.register().json()["client_id"], w.register().json()["client_id"]
    code = answer(w.allow(w.params(cid)))["code"]
    for c, kw in ((cid, {"code_verifier": "x" * 64}), (cid, {"redirect_uri": "http://localhost/cb"}), (other, {})):
        assert w.trade(code, c, **kw).json()["error"] == "invalid_grant"
    t = w.trade(code, cid).json()
    assert w.renew(t["refresh_token"], other).json()["error"] == "invalid_grant"
    new = w.renew(t["refresh_token"], cid).json()
    assert w.renew(t["refresh_token"], cid).status_code == 200  # a lost answer, asked again right away
    w.store._db.execute("UPDATE tokens SET used_at = used_at - 600 WHERE used_at IS NOT NULL AND kind = 'refresh'")
    assert w.renew(t["refresh_token"], cid).json()["error"] == "invalid_grant"  # reused later: everything ends
    assert w.rpc("ping", token=new["access_token"]).status_code == 401
    assert w.renew(new["refresh_token"], cid).json()["error"] == "invalid_grant"
    t = w.connect()
    used = answer(w.allow(w.params(cid)))["code"]
    first = w.trade(used, cid).json()["access_token"]
    assert w.trade(used, cid).json()["error"] == "invalid_grant"
    assert w.rpc("ping", token=first).status_code == 401 and w.rpc("ping", token=t["access_token"]).status_code == 200


def test_tokens_expire_survive_a_restart_and_end_with_a_new_password(w, tmp_path):
    t = w.connect()
    path = str(tmp_path / "connector.db")
    assert OAuthStore(path, PASSWORD).access_ok(t["access_token"])
    assert not OAuthStore(path, "another password").access_ok(t["access_token"])
    with pytest.raises(oauth.OAuthError):
        OAuthStore(path, "another password").refresh(t["refresh_token"], t["client_id"])
    stored = {r["hash"] for r in w.store._db.execute("SELECT hash FROM tokens")}
    assert t["access_token"] not in stored and len(stored) == 3
    w.store._db.execute("UPDATE tokens SET expires_at = 1")
    assert w.rpc("ping").status_code == 401
    w.store._db.execute("UPDATE grants SET created_at = 1")
    w.store._db.execute("UPDATE clients SET created_at = 1")
    w.register()
    assert [w.store._db.execute(f"SELECT COUNT(*) FROM {x}").fetchone()[0] for x in ("tokens", "grants", "clients")] == [0, 0, 1]


def test_off_unless_set_up_properly(tmp_path):
    def on(**kw):
        return connector_enabled(Settings(_env_file=None, connector=ConnectorConfig(**kw)))
    assert not on() and not on(public_url=BASE) and not on(password=PASSWORD)
    assert not on(public_url=BASE, password="short") and not on(public_url="http://agent.example.test", password=PASSWORD)
    assert on(public_url=f" {BASE} ", password=PASSWORD)
    s = Settings(_env_file=None, gmail={"token_path": "/config/secrets/token.pickle"})
    assert state_path(s).replace("\\", "/") == "/config/secrets/connector.db"


def test_protocol(w):
    w.connect()
    r = w.rpc("initialize", {"protocolVersion": "2025-06-18"}).json()["result"]
    assert r["protocolVersion"] == "2025-06-18" and "patient" in r["instructions"]
    tools = {t["name"]: t["annotations"]["readOnlyHint"] for t in w.rpc("tools/list").json()["result"]["tools"]}
    assert tools == {"list_forwarded_emails": True, "file_forwarded_emails": False, "get_filing_status": True}
    h = {"Authorization": f"Bearer {w.token}"}
    assert w.client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert w.client.get("/mcp", headers=h).status_code == 405
    assert w.rpc("ping", **{"MCP-Protocol-Version": "2026-07-28"}).status_code == 400
    assert w.rpc("ping", Origin="https://evil.test").status_code == 403
    assert w.rpc("nope").json()["error"]["code"] == -32601


# --- Filing -------------------------------------------------------------------------------

def test_forwarded_note_with_attachments_is_filed_with_links(w):
    w.connect()
    w.gmail.messages = [email("m1", files=("flyer.pdf", "map.png"))]
    waiting = w.call("list_forwarded_emails")["waiting"]
    assert [(x["email_id"], x["attachments"]) for x in waiting] == [("m1", ["flyer.pdf", "map.png"])]
    r = w.call("file_forwarded_emails", email_ids=["m1"])
    assert r["status"] == "done"
    one = r["emails"][0]
    assert one["status"] == "filed" and one["safe_to_archive_original"] is True and one["problems"] == []
    assert [a["name"] for a in one["attachments"]] == ["flyer.pdf", "map.png"]
    page = one["notion_pages"][0]
    assert page["type"] == "note" and page["url"].startswith("https://www.notion.so/")
    stored = next(p for p in w.notion.pages.values() if page["url"].endswith(p["id"].replace("-", "")))
    assert one["attachments"][0]["drive_url"] in str(stored)
    assert w.call("list_forwarded_emails")["count"] == 0
    # Asked again after a lost answer: the same result, no second copy
    pages = len(w.notion.pages)
    assert w.call("file_forwarded_emails", email_ids=["m1"])["job_id"] == r["job_id"]
    assert len(w.notion.pages) == pages and len(w.drive.uploads) == 2


def test_only_mail_waiting_to_be_filed_can_be_touched(w):
    w.connect()
    w.gmail.messages = [email("private", labels=["Processed"])]
    assert "Not waiting" in w.call("file_forwarded_emails", ok=False, email_ids=["private"])
    assert "Not waiting" in w.call("file_forwarded_emails", ok=False, email_ids=["../x"])
    assert "email_ids" in w.call("file_forwarded_emails", ok=False, email_ids=[])
    assert "isn't known" in w.call("get_filing_status", ok=False, job_id="x")
    assert w.notion.pages == {} and w.gmail.processed == []


def test_slow_filing_answers_working_then_done(tmp_path):
    w = World(tmp_path, wait=0.05)
    w.connect()
    w.gmail.messages = [email("m1"), email("m2", subject="Fw: Other")]
    go, upload = threading.Event(), w.drive.upload_bytes
    w.drive.upload_bytes = lambda **kw: (go.wait(5), upload(**kw))[1]
    r = w.call("file_forwarded_emails", email_ids=["m1"])
    assert r["status"] == "working" and r["emails"] == []
    assert w.call("file_forwarded_emails", email_ids=["m1"])["job_id"] == r["job_id"]
    assert "being filed right now" in w.call("file_forwarded_emails", ok=False, email_ids=["m1", "m2"])
    go.set()
    for _ in range(100):
        s = w.call("get_filing_status", job_id=r["job_id"])
        if s["status"] == "done":
            break
    assert s["emails"][0]["status"] == "filed" and len(w.drive.uploads) == 1


def test_problems_are_reported_and_one_failure_doesnt_stop_the_rest(w):
    w.connect()
    w.settings.attachments.max_attachment_size_mb = 0
    w.gmail.messages = [email("big")]
    assert w.call("list_forwarded_emails")["waiting"][0]["too_big_to_save"] == ["flyer.pdf"]
    one = w.call("file_forwarded_emails", email_ids=["big"])["emails"][0]
    assert one["status"] == "filed" and one["safe_to_archive_original"] is False and "1 of 1 attachments" in one["problems"][-1]

    w.settings.attachments.max_attachment_size_mb = 20
    w.settings.attachments.max_attachments_per_email = 1
    w.gmail.messages = [email("many", files=("a", "b", "c"))]
    assert "2 of 3 attachments" in w.call("file_forwarded_emails", email_ids=["many"])["emails"][0]["problems"][0]

    upload, calls = w.drive.upload_bytes, []

    def flaky(**kw):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("secret detail")
        return upload(**kw)
    w.drive.upload_bytes = flaky
    w.gmail.messages = [email("x1"), email("x2")]
    first, second = w.call("file_forwarded_emails", email_ids=["x1", "x2"])["emails"]
    assert first["status"] == "failed" and "secret detail" not in str(first) and second["status"] == "filed"
    assert [m["email_id"] for m in w.call("list_forwarded_emails")["waiting"]] == ["x1"]
    assert w.call("file_forwarded_emails", email_ids=["x1"])["emails"][0]["status"] == "filed"  # a failed one can be retried


def test_attachments_are_linked_when_the_task_already_exists(w):
    w.connect()
    old = w.tasks.create_task(TaskCreateInput(title="Fw: Sign the form")).task
    w.gmail.messages = [email("t1", subject="Fw: Sign the form", labels=["Todo"], files=("form.pdf",))]
    one = w.call("file_forwarded_emails", email_ids=["t1"])["emails"][0]
    assert one["notion_pages"][0]["new"] is False and one["safe_to_archive_original"] is True
    assert one["notion_pages"][0]["url"].endswith(old.id.replace("-", ""))
    assert one["attachments"][0]["drive_url"] in str(w.notion.pages[old.id]["children"])


def test_runs_take_turns(w):
    w.gmail.messages = [email("m1")]
    active, worst = [], []
    original = w.workflow._run

    def slow(request):
        active.append(1)
        worst.append(len(active))
        time.sleep(0.05)
        out = original(request)
        active.pop()
        return out
    w.workflow._run = slow
    threads = [threading.Thread(target=w.workflow.run, args=(ProcessEmailsInput(preview_only=False, input_emails=[email(f"e{i}")]),)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert worst == [1, 1, 1, 1]


def test_gmail_listing_reads_names_without_downloading():
    detail = {"id": "m1", "internalDate": "1797500000000", "labelIds": ["INBOX", "L1"], "payload": {
        "headers": [{"name": "Subject", "value": "Fw: Hi"}, {"name": "From", "value": "a@b.test"}],
        "parts": [{"mimeType": "multipart/alternative", "parts": [{"mimeType": "text/plain", "filename": ""}]},
                  {"filename": "a.pdf", "body": {"size": 5, "attachmentId": "x"}}]}}

    class Call:
        def __init__(self, value):
            self.value = value

        def execute(self):
            return self.value

    class Service:  # no attachments(): asking for one would fail
        users = messages = labels = lambda self: self

        def list(self, userId, q=None, maxResults=None):
            return Call({"messages": [{"id": "m1"}]} if q else {"labels": [{"id": "L1", "name": "note"}]})

        def get(self, userId, id, format):
            return Call(detail)

    g = GmailClient()
    g._service = Service()
    assert g.list_waiting("label:note", 5) == [{
        "id": "m1", "subject": "Fw: Hi", "sender": "a@b.test", "received": "2026-12-17T09:33:20+00:00",
        "labels": ["note"], "attachments": [{"name": "a.pdf", "size_bytes": 5}]}]
