"""End-to-end OAuth + streamable HTTP, in process (no network, no Pricempire calls)."""
import base64
import hashlib
import importlib
import json
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

BASE = "http://localhost:8000"
PW = "senha-de-teste-123"
CB = "http://localhost:9999/cb"


@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("PUBLIC_URL", BASE)
    monkeypatch.setenv("MCP_OWNER_PASSWORD", PW)
    from pricempire_mcp import db, server
    with db.connect() as shared:  # the provider uses the shared data dir: start each test clean
        shared.execute("DELETE FROM kv WHERE key='oauth_fails'")
        shared.execute("DROP TABLE IF EXISTS oauth_clients")
        shared.execute("DROP TABLE IF EXISTS oauth_items")
    srv = importlib.reload(server)
    with TestClient(srv.mcp.streamable_http_app(host="0.0.0.0"), base_url=BASE) as c:
        yield c
    monkeypatch.delenv("MCP_TRANSPORT")
    importlib.reload(server)


def _pkce():
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(c):
    r = c.post("/register", json={"redirect_uris": [CB], "client_name": "Cora teste"})
    assert r.status_code == 201, r.text
    return r.json()


def _authorize(c, reg, scope="pricempire:read pricempire:write"):
    verifier, challenge = _pkce()
    r = c.get("/authorize", params={"response_type": "code", "client_id": reg["client_id"], "redirect_uri": CB,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "xyz",
                                    "scope": scope, "resource": BASE + "/mcp"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    approve = urlparse(r.headers["location"])
    assert approve.path == "/oauth/approve"
    return parse_qs(approve.query)["req"][0], verifier


def _approve(c, req, password=PW, write=True, ip=None):
    data = {"req": req, "password": password, "action": "approve"} | ({"write": "1"} if write else {})
    headers = {"X-Forwarded-For": f"9.9.9.9, {ip}"} if ip else {}
    return c.post("/oauth/approve", data=data, headers=headers, follow_redirects=False)


def _token(c, reg, code, verifier):
    r = c.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
                               "client_id": reg["client_id"], "client_secret": reg.get("client_secret"),
                               "code_verifier": verifier, "resource": BASE + "/mcp"})
    assert r.status_code == 200, r.text
    return r.json()


def _login(c, write=True):
    reg = _register(c)
    req, verifier = _authorize(c, reg)
    r = _approve(c, req, write=write)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["xyz"]
    return reg, _token(c, reg, q["code"][0], verifier)


def _rpc(c, token, method, params=None, session=None, rid=1):
    h = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
         "Content-Type": "application/json"} | ({"mcp-session-id": session} if session else {})
    r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    body = next((json.loads(line[5:]) for line in r.text.splitlines() if line.startswith("data:")), None)
    return r, body


def _tool(c, token, name, args):
    r, init = _rpc(c, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "t", "version": "1"}})
    assert r.status_code == 200, r.text
    sid = r.headers.get("mcp-session-id")
    c.post("/mcp", headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json", "mcp-session-id": sid},
           json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    _, out = _rpc(c, token, "tools/call", {"name": name, "arguments": args}, session=sid, rid=2)
    return out["result"]["content"][0]["text"]


def test_mcp_requires_token(client):
    r, _ = _rpc(client, "nope", "tools/list")
    assert r.status_code == 401 and "resource_metadata" in r.headers.get("www-authenticate", "")
    assert client.get("/.well-known/oauth-authorization-server").status_code == 200


def test_full_flow_and_scopes(client):
    _, tok = _login(client, write=True)
    assert set(tok["scope"].split()) == {"pricempire:read", "pricempire:write"}
    assert "Sem permissão" not in _tool(client, tok["access_token"], "alerts", {"action": "remove", "alert_id": 999})

    _, ro = _login(client, write=False)
    assert ro["scope"] == "pricempire:read"
    assert "Sem permissão" in _tool(client, ro["access_token"], "alerts", {"action": "remove", "alert_id": 999})
    assert "Sem permissão" in _tool(client, ro["access_token"], "data_status", {"action": "refresh"})
    assert "Sem permissão" not in _tool(client, ro["access_token"], "alerts", {})


def test_code_and_refresh_token_are_single_use(client):
    reg = _register(client)
    req, verifier = _authorize(client, reg)
    code = parse_qs(urlparse(_approve(client, req).headers["location"]).query)["code"][0]
    tok = _token(client, reg, code, verifier)
    again = client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CB,
                                        "client_id": reg["client_id"], "client_secret": reg.get("client_secret"),
                                        "code_verifier": verifier})
    assert again.status_code == 400

    def refresh(rt):
        return client.post("/token", data={"grant_type": "refresh_token", "refresh_token": rt,
                                           "client_id": reg["client_id"], "client_secret": reg.get("client_secret")})
    r1 = refresh(tok["refresh_token"])
    assert r1.status_code == 200 and r1.json()["access_token"] != tok["access_token"]
    assert refresh(tok["refresh_token"]).status_code == 400  # rotated


def test_wrong_password_and_lockout(client):
    reg = _register(client)
    req, _ = _authorize(client, reg)
    for _ in range(5):
        assert _approve(client, req, password="errada", ip="1.1.1.1").status_code == 401
    assert _approve(client, req, ip="1.1.1.1").status_code == 429  # that IP is locked even with the right password
    assert _approve(client, req, ip="2.2.2.2").status_code == 302  # the owner elsewhere is not


def test_deny_redirects_with_access_denied(client):
    reg = _register(client)
    req, _ = _authorize(client, reg)
    r = client.post("/oauth/approve", data={"req": req, "action": "deny"}, follow_redirects=False)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["xyz"]
    assert _approve(client, req).status_code == 400  # request consumed


def test_page_shows_where_the_code_really_goes(client):
    # A client may register a trusted-looking URI first and use another one in /authorize.
    r = client.post("/register", json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback", CB],
                                       "client_name": "Claude"})
    req, _ = _authorize(client, r.json())
    page = client.get("/oauth/approve", params={"req": req}).text
    assert "localhost:9999" in page and "claude.ai/api" not in page
    assert "name=write value=1>" in page  # write is opt-in, never pre-checked


def test_abandoned_clients_are_pruned(client):
    from pricempire_mcp import oauth
    from pricempire_mcp.db import connect
    first = _register(client)
    with connect() as c:
        c.execute("UPDATE oauth_clients SET created_at = 0 WHERE client_id = ?", (first["client_id"],))
    _register(client)
    with connect() as c:
        ids = [r[0] for r in c.execute("SELECT client_id FROM oauth_clients")]
    assert first["client_id"] not in ids and len(ids) == 1 and oauth.MAX_CLIENTS >= 100


def test_owner_can_grant_write_when_client_asked_only_read(client):
    # claude.ai-style clients request only what the resource metadata advertises (read).
    reg = _register(client)
    req, verifier = _authorize(client, reg, scope="pricempire:read")
    code = parse_qs(urlparse(_approve(client, req, write=True).headers["location"]).query)["code"][0]
    assert set(_token(client, reg, code, verifier)["scope"].split()) == {"pricempire:read", "pricempire:write"}
