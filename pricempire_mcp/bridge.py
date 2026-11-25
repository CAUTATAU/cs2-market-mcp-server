"""stdio <-> hosted-server bridge, so Claude Desktop can use the Railway server without a custom connector.

    python -m pricempire_mcp.bridge login   # once: opens the browser on the approval page (owner password)
    python -m pricempire_mcp.bridge         # what claude_desktop_config.json runs (never opens a browser)

Tools are forwarded as-is (names, schemas, results). Tokens live in <data dir>/bridge_auth.json and
refresh on their own; only when the refresh token dies (30 days unused) is `login` needed again.
"""
import json
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import anyio
import httpx2
from mcp import Client
from mcp.client.auth.oauth2 import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from mcp_types import CallToolResult, ListToolsResult, TextContent

from . import config
from .server import INSTRUCTIONS

log = logging.getLogger("pricempire_mcp.bridge")
URL = os.environ.get("PRICEMPIRE_REMOTE_URL", "https://cs2-market-mcp-server-production.up.railway.app/mcp")
PORT = int(os.environ.get("PRICEMPIRE_BRIDGE_PORT", "33418"))
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
STORE = config.DATA_DIR / "bridge_auth.json"
LOGIN_TIMEOUT_S = 300
LOGIN_HINT = (f'Ponte sem login válido. Rode no terminal: "{sys.executable}" -m pricempire_mcp.bridge login '
              "e reinicie o Claude Desktop.")


# ---------- token store ----------
def _load() -> dict:
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(**changes):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_load() | changes), encoding="utf-8")
    os.replace(tmp, STORE)  # atomic: a reader never sees a half-written file


class FileStorage:
    async def get_tokens(self):
        t = _load().get("tokens")
        return OAuthToken.model_validate(t) if t else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        _save(tokens=tokens.model_dump(mode="json"), expires_at=time.time() + (tokens.expires_in or 3600))

    async def get_client_info(self):
        info = _load().get("client")
        return OAuthClientInformationFull.model_validate(info) if info else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        _save(client=client_info.model_dump(mode="json"))


class Auth(OAuthClientProvider):
    # Two SDK internals are patched; both behaviours matter for a long-running process:
    async def _initialize(self) -> None:
        # The SDK only knows the expiry of tokens it fetched itself. Restore it for stored tokens,
        # so an expired one is refreshed instead of sent, 401'd and replaced by a browser login.
        await super()._initialize()
        if self.context.current_tokens:
            self.context.token_expiry_time = _load().get("expires_at", 0) - 60

    async def _handle_refresh_response(self, response) -> bool:
        if await super()._handle_refresh_response(response):
            return True
        # Refresh tokens are single-use: another bridge process may have rotated ours already and
        # saved fresh tokens. Take those instead of falling back to a new login.
        await self._initialize()
        return self.context.is_token_valid()


# ---------- interactive login (only for `login`) ----------
class _ExclusiveHTTPServer(HTTPServer):
    allow_reuse_address = False  # Windows SO_REUSEADDR would let another process share the port

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


async def _open_browser(url: str) -> None:
    print(f"Abrindo o navegador para autorizar o acesso:\n{url}", file=sys.stderr)
    webbrowser.open(url)


async def _wait_for_callback() -> AuthorizationCodeResult:
    """One-shot local HTTP server on 127.0.0.1 that receives the redirect with the code."""
    got: dict = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            ok = urlparse(self.path).path == "/callback" and "code" in q
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Pronto! Pode fechar esta aba e voltar ao terminal." if ok else "Autorização não concluída."
            self.wfile.write(f"<!doctype html><meta charset=utf-8><p style='font:18px system-ui'>{msg}</p>".encode())
            if ok or "error" in q:
                got.update(q)
                done.set()

        def log_message(self, *args):
            pass

    try:
        srv = _ExclusiveHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        raise RuntimeError(f"Porta {PORT} ocupada (outro login em andamento?): {e}") from e
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        if not await anyio.to_thread.run_sync(done.wait, LOGIN_TIMEOUT_S):
            raise RuntimeError("Tempo esgotado esperando a autorização no navegador.")
    finally:
        srv.shutdown()
        srv.server_close()
    if "code" not in got:
        raise RuntimeError(f"Autorização negada ou com erro: {got.get('error')}")
    return AuthorizationCodeResult(code=got["code"], state=got.get("state"), iss=got.get("iss"))


async def _no_login(*_):
    # Serve mode runs inside Claude Desktop's request timeout: never start a browser flow there.
    raise RuntimeError(LOGIN_HINT)


def make_auth(interactive: bool) -> Auth:
    return Auth(
        server_url=URL,
        client_metadata=OAuthClientMetadata(
            client_name="Claude Desktop (ponte pricempire)", redirect_uris=[REDIRECT],
            grant_types=["authorization_code", "refresh_token"], response_types=["code"],
            token_endpoint_auth_method="none", scope="pricempire:read pricempire:write"),
        storage=FileStorage(),
        redirect_handler=_open_browser if interactive else _no_login,
        callback_handler=_wait_for_callback if interactive else _no_login)


AUTH = make_auth(interactive=False)


# ---------- forwarding ----------
def _leaf(e: BaseException) -> BaseException:
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


async def remote(fn, auth=None):
    """Run fn(client) on a fresh connection. shortcut: one HTTP session per call (+~0.3 s each), so a
    remote session that idled out or a server redeploy never leaves the bridge stuck."""
    try:
        async with httpx2.AsyncClient(auth=auth or AUTH, timeout=httpx2.Timeout(30, read=300)) as http:
            async with Client(streamable_http_client(URL, http_client=http)) as client:
                return await fn(client)
    except BaseExceptionGroup as eg:  # anyio task groups hide the real cause
        raise _leaf(eg) from None


async def _list_tools(ctx, params):
    try:
        tools = await remote(lambda c: c.list_tools())
        _save(tools=tools.model_dump(mode="json", by_alias=True))
        return tools
    except Exception as e:  # offline or logged out at Desktop start: keep the last known tools visible
        log.warning("list_tools remoto falhou: %s", e)
        cached = _load().get("tools")
        if cached:
            return ListToolsResult.model_validate(cached)
        raise


async def _call_tool(ctx, params):
    async def run(c):
        await c.list_tools()  # the client validates results against tool schemas: fetch them before the call
        return await c.call_tool(params.name, params.arguments or {})
    try:
        return await remote(run)
    except Exception as e:
        return CallToolResult(content=[TextContent(type="text", text=f"Servidor remoto indisponível: {e}")],
                              is_error=True)


server = Server("pricempire", instructions=INSTRUCTIONS, on_list_tools=_list_tools, on_call_tool=_call_tool)


async def _serve():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


async def _login():
    STORE.unlink(missing_ok=True)  # start clean: a registration the server pruned would otherwise stick
    tools = await remote(lambda c: c.list_tools(), auth=make_auth(interactive=True))
    _save(tools=tools.model_dump(mode="json", by_alias=True))
    print(f"Conectado a {URL}: {len(tools.tools)} ferramentas. Já pode reiniciar o Claude Desktop.", file=sys.stderr)


def main():
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    anyio.run(_login if sys.argv[1:] == ["login"] else _serve)


if __name__ == "__main__":
    main()
