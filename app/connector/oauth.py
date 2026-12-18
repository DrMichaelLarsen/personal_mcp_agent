"""Sign-in for the Claude connector (OAuth 2.1 with PKCE), used only by /mcp.

Claude registers itself, sends the owner to /oauth/authorize, and trades the one-time code for an
access token (1 hour) and a refresh token (works once; each refresh hands out a new one). Only
Claude's own return address, or a program on the owner's computer, can receive a code.

Tokens are stored as hashes. They don't open the rest of the API, and the API key doesn't open /mcp.
Changing the connector password ends every connection.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

SCOPE = "email:file"
CODE_SECONDS = 5 * 60
ACCESS_SECONDS = 60 * 60
REFRESH_SECONDS = 90 * 86400
# Claude may repeat a refresh if the answer got lost. Later reuse means a stolen token.
REUSE_GRACE_SECONDS = 60
CLAUDE_REDIRECTS = ("https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback")

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, name TEXT NOT NULL, redirect_uris TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS grants (id INTEGER PRIMARY KEY, client_id TEXT NOT NULL, password_mark TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, grant_id INTEGER NOT NULL, kind TEXT NOT NULL, expires_at REAL NOT NULL,
    used_at REAL, redirect_uri TEXT, challenge TEXT);
"""


class OAuthError(Exception):
    def __init__(self, error: str, description: str):
        super().__init__(description)
        self.error, self.description = error, description


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _loopback(uri: str) -> tuple | None:
    """(host, path, query) of an http://localhost or http://127.0.0.1 address; the port can vary."""
    try:
        u = urlsplit(uri)
        _ = u.port  # raises on a bad port
    except ValueError:
        return None
    if u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1") and not (u.username or u.password or u.fragment):
        return u.hostname, u.path, u.query
    return None


class OAuthStore:
    def __init__(self, path: str, password: str, extra_redirect_uris: list[str] | None = None):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._lock = threading.RLock()
        self._allowed = (*CLAUDE_REDIRECTS, *(extra_redirect_uris or []))
        self._password = password.encode()
        # Stored with each connection, so a new password ends the old ones. Slow on purpose.
        self._mark = hashlib.scrypt(self._password, salt=b"ppmcp-connector", n=2**14, r=8, p=1).hex()
        self._fails: dict[str, list[float]] = {}

    @contextmanager
    def _tx(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    # --- Guessing limits --------------------------------------------------------

    def limited(self, key: str, limit: int, seconds: int) -> bool:
        with self._lock:
            recent = [t for t in self._fails.get(key, []) if t > time.time() - seconds]
            self._fails[key] = recent
            return len(recent) >= limit

    def count(self, key: str) -> None:
        with self._lock:
            if len(self._fails) > 5000:
                self._fails.clear()
            self._fails.setdefault(key, []).append(time.time())

    def password_ok(self, password: str) -> bool:
        return hmac.compare_digest(password.encode(), self._password)

    # --- Clients ---------------------------------------------------------------------

    def _redirect_allowed(self, uri) -> bool:
        return isinstance(uri, str) and (uri in self._allowed or _loopback(uri) is not None)

    def register(self, body) -> dict:
        uris = body.get("redirect_uris") if isinstance(body, dict) else None
        if not isinstance(uris, list) or not 1 <= len(uris) <= 5 or not all(self._redirect_allowed(u) for u in uris):
            raise OAuthError("invalid_redirect_uri", "Only Claude can connect to this server")
        name = body.get("client_name")
        name = re.sub(r"[^\w .,()&'-]", "", name)[:60].strip() if isinstance(name, str) else ""
        client = {"client_id": secrets.token_urlsafe(24), "client_name": name or "Claude", "redirect_uris": uris}
        now = time.time()
        with self._tx() as db:
            # Clean up: dead tokens, connections with none left, and registrations nobody used.
            db.execute("DELETE FROM tokens WHERE expires_at < ?", (now - 86400,))
            db.execute("DELETE FROM grants WHERE created_at < ? AND id NOT IN (SELECT grant_id FROM tokens)", (now - 86400,))
            db.execute("DELETE FROM clients WHERE created_at < ? AND client_id NOT IN (SELECT client_id FROM grants)", (now - 30 * 86400,))
            db.execute("INSERT INTO clients VALUES (?,?,?,?)", (client["client_id"], client["client_name"], "\n".join(uris), now))
        return client

    def client_for(self, client_id: str, redirect_uri: str) -> str | None:
        """The client's name, only if this is one of its own return addresses."""
        with self._lock:
            row = self._db.execute("SELECT * FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        if not row or not self._redirect_allowed(redirect_uri):
            return None
        loop = _loopback(redirect_uri)
        ok = any(redirect_uri == r or (loop and loop == _loopback(r)) for r in row["redirect_uris"].split("\n"))
        return row["name"] if ok else None

    # --- Codes and tokens ----------------------------------------------------------------

    def _issue(self, db, grant_id: int, kind: str, seconds: int, redirect_uri=None, challenge=None) -> str:
        token = f"ppmcp_{secrets.token_urlsafe(32)}"
        db.execute("INSERT INTO tokens (hash, grant_id, kind, expires_at, redirect_uri, challenge) VALUES (?,?,?,?,?,?)",
                   (_hash(token), grant_id, kind, time.time() + seconds, redirect_uri, challenge))
        return token

    def create_code(self, client_id: str, redirect_uri: str, challenge: str) -> str:
        with self._tx() as db:
            grant = db.execute("INSERT INTO grants (client_id, password_mark, created_at) VALUES (?,?,?)",
                               (client_id, self._mark, time.time())).lastrowid
            return self._issue(db, grant, "code", CODE_SECONDS, redirect_uri, challenge)

    def _find(self, token: str, kind: str):
        return self._db.execute(
            "SELECT t.*, g.client_id FROM tokens t JOIN grants g ON g.id = t.grant_id "
            "WHERE t.hash = ? AND t.kind = ? AND t.expires_at > ? AND g.password_mark = ?",
            (_hash(token or ""), kind, time.time(), self._mark)).fetchone()

    def access_ok(self, token: str) -> bool:
        with self._lock:
            return self._find(token, "access") is not None

    def _pair(self, db, grant_id: int) -> dict:
        return {"access_token": self._issue(db, grant_id, "access", ACCESS_SECONDS), "token_type": "Bearer",
                "expires_in": ACCESS_SECONDS, "refresh_token": self._issue(db, grant_id, "refresh", REFRESH_SECONDS),
                "scope": SCOPE}

    def _end(self, db, grant_id: int) -> None:
        db.execute("DELETE FROM tokens WHERE grant_id = ?", (grant_id,))

    def exchange_code(self, code: str, client_id: str, redirect_uri: str, verifier: str) -> dict:
        digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        with self._tx() as db:
            row = self._find(code, "code")
            if (not row or row["client_id"] != client_id or row["redirect_uri"] != redirect_uri
                    or not hmac.compare_digest(digest, row["challenge"] or "")):
                raise OAuthError("invalid_grant", "That sign-in isn't valid anymore. Connect again.")
            if not row["used_at"]:
                db.execute("UPDATE tokens SET used_at = ? WHERE hash = ?", (time.time(), row["hash"]))
                return self._pair(db, row["grant_id"])
            self._end(db, row["grant_id"])  # the same code twice: someone copied it
        raise OAuthError("invalid_grant", "That sign-in was already used. Connect again.")

    def refresh(self, token: str, client_id: str) -> dict:
        with self._tx() as db:
            row = self._find(token, "refresh")
            if not row or row["client_id"] != client_id:
                raise OAuthError("invalid_grant", "That refresh token isn't valid anymore. Connect again.")
            if not row["used_at"] or row["used_at"] > time.time() - REUSE_GRACE_SECONDS:
                db.execute("UPDATE tokens SET used_at = COALESCE(used_at, ?) WHERE hash = ?", (time.time(), row["hash"]))
                return self._pair(db, row["grant_id"])
            self._end(db, row["grant_id"])
        raise OAuthError("invalid_grant", "That refresh token was already used. Connect again.")


def check_request(params: dict, resource: str) -> None:
    """Is the authorize request complete? Errors go back to the client."""
    if params.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "Only response_type=code is supported")
    if params.get("code_challenge_method") != "S256" or not re.fullmatch(r"[\w-]{43}", params.get("code_challenge") or "", re.A):
        raise OAuthError("invalid_request", "PKCE with S256 is required")
    check_resource(params.get("resource"), resource)
    if params.get("scope") and SCOPE not in params["scope"].split():
        raise OAuthError("invalid_scope", f"Ask for {SCOPE}")


def check_resource(asked: str | None, resource: str) -> None:
    if asked and asked.rstrip("/") != resource:
        raise OAuthError("invalid_target", "That isn't this server's address")


def send_back(params: dict, issuer: str, **answer) -> str:
    answer["iss"] = issuer
    if params.get("state"):
        answer["state"] = params["state"]
    uri = params["redirect_uri"]
    return uri + ("&" if "?" in uri else "?") + urlencode(answer)
