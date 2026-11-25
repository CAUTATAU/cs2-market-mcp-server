"""OAuth 2.1 authorization server for the HTTP mode (single owner).

The MCP SDK serves /register (dynamic client registration), /authorize, /token, /revoke and the
metadata documents; this provider keeps their state in SQLite (tokens and codes only as SHA-256; client
secrets in clear because the SDK compares them at /token) and
sends every authorization through /oauth/approve, a page that needs MCP_OWNER_PASSWORD.
"""
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from contextlib import closing
from urllib.parse import urlparse

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from .db import connect, kv_get, kv_set

READ, WRITE = "pricempire:read", "pricempire:write"
SCOPES = [READ, WRITE]
ACCESS_TTL, REFRESH_TTL, CODE_TTL, PENDING_TTL = 3600, 30 * 86400, 300, 600
MAX_CLIENTS = 200         # open registration: cap it so nobody can fill the disk (abandoned ones are pruned)
MAX_FAILS, LOCK_S = 5, 900  # wrong passwords per IP before that IP is locked out for 15 min
MAX_FAILS_ALL = 50          # backstop across all IPs (slows a distributed password guess)

SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients(client_id TEXT PRIMARY KEY, info_json TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS oauth_items(h TEXT PRIMARY KEY, kind TEXT, client_id TEXT, data_json TEXT, expires_at REAL);
"""


def _h(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _conn():
    c = connect()
    c.executescript(SCHEMA)
    return c


class Provider:
    def __init__(self, base_url: str, resource_url: str, password: str):
        self.base_url, self.resource_url, self._password = base_url.rstrip("/"), resource_url, password

    # ---------- storage ----------
    def _put(self, kind, raw, client_id, data, ttl):
        with closing(_conn()) as c:
            c.execute("DELETE FROM oauth_items WHERE expires_at < ?", (time.time(),))
            c.execute("INSERT INTO oauth_items VALUES(?,?,?,?,?)",
                      (_h(raw), kind, client_id, json.dumps(data), time.time() + ttl))

    def _get(self, kind, raw):
        with closing(_conn()) as c:
            row = c.execute("SELECT client_id, data_json, expires_at FROM oauth_items WHERE h=? AND kind=?",
                            (_h(raw), kind)).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return {"client_id": row["client_id"], "expires_at": row["expires_at"], **json.loads(row["data_json"])}

    def _take(self, kind, raw) -> bool:
        """Delete and report whether it existed: makes codes, refresh tokens and approvals single-use."""
        with closing(_conn()) as c:
            return c.execute("DELETE FROM oauth_items WHERE h=? AND kind=? AND expires_at >= ?",
                             (_h(raw), kind, time.time())).rowcount > 0

    # ---------- clients ----------
    async def get_client(self, client_id: str):
        with closing(_conn()) as c:
            row = c.execute("SELECT info_json FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row[0]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with closing(_conn()) as c:
            # a client with nothing alive (no pending approval, code or token) after PENDING_TTL is abandoned
            c.execute("DELETE FROM oauth_clients WHERE created_at < ? AND client_id NOT IN "
                      "(SELECT client_id FROM oauth_items WHERE expires_at >= ?)", (time.time() - PENDING_TTL, time.time()))
            if c.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0] >= MAX_CLIENTS:
                raise RegistrationError("invalid_client_metadata", "limite de clientes registrados atingido")
            c.execute("INSERT INTO oauth_clients VALUES(?,?,?)",
                      (client_info.client_id, client_info.model_dump_json(), time.time()))

    # ---------- authorization ----------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != self.resource_url.rstrip("/"):
            raise AuthorizeError("invalid_target", "este servidor só emite tokens para " + self.resource_url)
        req = secrets.token_urlsafe(32)
        self._put("pending", req, client.client_id, params.model_dump(mode="json"), PENDING_TTL)
        return f"{self.base_url}/oauth/approve?req={req}"

    async def load_authorization_code(self, client, authorization_code: str):
        d = self._get("code", authorization_code)
        if not d or d["client_id"] != client.client_id:
            return None
        return AuthorizationCode(code=authorization_code, **d)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        if not self._take("code", authorization_code.code):
            raise TokenError("invalid_grant", "código já usado ou expirado")
        return self._issue(client.client_id, authorization_code.scopes)

    async def load_refresh_token(self, client, refresh_token: str):
        d = self._get("refresh", refresh_token)
        if not d or d["client_id"] != client.client_id:
            return None
        return RefreshToken(token=refresh_token, client_id=d["client_id"], scopes=d["scopes"],
                            expires_at=int(d["expires_at"]), resource=self.resource_url)

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        if not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "escopo maior que o concedido")
        if not self._take("refresh", refresh_token.token):  # rotation: an old refresh token never works twice
            raise TokenError("invalid_grant", "refresh token já usado ou expirado")
        return self._issue(client.client_id, scopes or refresh_token.scopes)

    async def load_access_token(self, token: str):
        d = self._get("access", token)
        if not d:
            return None
        return AccessToken(token=token, client_id=d["client_id"], scopes=d["scopes"],
                           expires_at=int(d["expires_at"]), resource=self.resource_url, subject="owner")

    async def revoke_token(self, token) -> None:
        d = self._get("access", token.token) or self._get("refresh", token.token)
        if d:
            with closing(_conn()) as c:
                c.execute("DELETE FROM oauth_items WHERE kind IN ('access','refresh') "
                          "AND json_extract(data_json,'$.grant')=?", (d["grant"],))

    def _issue(self, client_id, scopes) -> OAuthToken:
        grant = secrets.token_hex(16)  # links an access token to its refresh token for revocation
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self._put("access", access, client_id, {"scopes": scopes, "grant": grant}, ACCESS_TTL)
        self._put("refresh", refresh, client_id, {"scopes": scopes, "grant": grant}, REFRESH_TTL)
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=refresh)

    # ---------- approval page ----------
    @staticmethod
    def _fails(c) -> dict:
        """{ip or '*': {n, since}} with windows older than LOCK_S dropped."""
        return {k: v for k, v in (kv_get(c, "oauth_fails") or {}).items() if time.time() - v["since"] < LOCK_S}

    def _locked(self, c, ip) -> bool:
        f = self._fails(c)
        return f.get(ip, {}).get("n", 0) >= MAX_FAILS or f.get("*", {}).get("n", 0) >= MAX_FAILS_ALL

    def _fail(self, c, ip):
        f = self._fails(c)
        for k in (ip, "*"):
            f[k] = {"n": f.get(k, {}).get("n", 0) + 1, "since": f.get(k, {}).get("since", time.time())}
        kv_set(c, "oauth_fails", f)

    async def approve(self, request: Request):
        form = await request.form() if request.method == "POST" else {}
        req = (form.get("req") if form else request.query_params.get("req")) or ""
        pending = self._get("pending", req)
        if not pending:
            return _page("Pedido expirado ou inválido. Volte ao app e clique em Conectar de novo.", status=400)
        client = await self.get_client(pending["client_id"])
        requested = pending.get("scopes") or SCOPES
        if request.method == "GET":
            return _form(req, client, requested, pending["redirect_uri"])
        ip = _client_ip(request)

        with closing(_conn()) as c:
            if form.get("action") == "deny":  # denying is always allowed, even while locked
                self._take("pending", req)
                return _redirect(pending, error="access_denied")
            if self._locked(c, ip):
                return _page("Muitas senhas erradas. Tente de novo em 15 minutos.", status=429)
            if not hmac.compare_digest(str(form.get("password", "")).encode(), self._password.encode()):
                self._fail(c, ip)
                return _form(req, client, requested, pending["redirect_uri"], error="Senha incorreta.", status=401)
        if not self._take("pending", req):
            return _page("Pedido já usado ou expirado.", status=400)
        scopes = [READ] + ([WRITE] if WRITE in requested and form.get("write") == "1" else [])
        code = secrets.token_urlsafe(32)
        self._put("code", code, pending["client_id"], {
            "scopes": scopes, "code_challenge": pending["code_challenge"], "redirect_uri": pending["redirect_uri"],
            "redirect_uri_provided_explicitly": pending["redirect_uri_provided_explicitly"],
            "resource": self.resource_url, "subject": "owner"}, CODE_TTL)
        return _redirect(pending, code=code)


def _client_ip(request: Request) -> str:
    # Railway's edge appends the real peer to X-Forwarded-For; earlier entries are client-supplied.
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[-1].strip() if fwd else (request.client.host if request.client else "?")


def _redirect(pending, **params):
    return RedirectResponse(construct_redirect_uri(pending["redirect_uri"], state=pending.get("state"), **params),
                            status_code=302)


_HEAD = ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
         "<title>Autorizar acesso</title><style>body{font:16px system-ui;max-width:28rem;margin:3rem auto;padding:0 1rem;"
         "color:#222;background:#fafafa}@media(prefers-color-scheme:dark){body{color:#eee;background:#161616}}"
         "input[type=password]{width:100%;padding:.6rem;font:inherit;box-sizing:border-box}button{padding:.6rem 1rem;"
         "font:inherit;margin-right:.5rem}.err{color:#c33}</style>")
_NO_FRAME = {"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'", "Cache-Control": "no-store"}


def _page(msg, status=200):
    return HTMLResponse(f"{_HEAD}<p>{html.escape(msg)}</p>", status_code=status, headers=_NO_FRAME)


def _form(req, client, requested, redirect_uri, error="", status=200):
    name = html.escape((client.client_name if client else None) or "app sem nome")
    # Show where the code will actually go: the name is self-declared by whoever registered the client.
    host = html.escape(urlparse(redirect_uri).netloc or redirect_uri)
    redirect = html.escape(redirect_uri)
    write = WRITE in requested
    return HTMLResponse(
        f"{_HEAD}<h2>Autorizar acesso ao MCP Pricempire</h2>"
        f"<p>Um app que se apresenta como <b>{name}</b> quer acessar seus dados de skins.</p>"
        f"<p>A autorização será enviada para <b style='font-size:1.2em'>{host}</b><br><small>{redirect}</small></p>"
        "<p><small>Só autorize se esse endereço for do app que você está conectando agora (ex.: claude.ai).</small></p>"
        f"{f'<p class=err>{html.escape(error)}</p>' if error else ''}"
        f"<form method=post><input type=hidden name=req value='{html.escape(req)}'>"
        "<p>✅ Ler preços, oportunidades, portfólio e alertas</p>"
        + (f"<p><label><input type=checkbox name=write value=1> Também permitir alterar: registrar trades, "
           "criar/remover alertas, importar inventário e gastar cota com atualização manual</label></p>" if write else "")
        + "<p><input type=password name=password placeholder='Senha do dono' autofocus required></p>"
        "<button name=action value=approve>Autorizar</button><button name=action value=deny formnovalidate>Negar</button>"
        "</form>", status_code=status, headers=_NO_FRAME)


def setup(mcp, provider: Provider):
    mcp.custom_route("/oauth/approve", methods=["GET", "POST"])(provider.approve)


def owner_password() -> str:
    pw = os.environ.get("MCP_OWNER_PASSWORD", "")
    if len(pw) < 12:
        raise SystemExit("Defina MCP_OWNER_PASSWORD com pelo menos 12 caracteres para o modo HTTP.")
    return pw
