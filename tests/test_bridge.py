import json
import time

import anyio
import pytest
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from pricempire_mcp import bridge


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "STORE", tmp_path / "auth.json")
    s = bridge.FileStorage()
    anyio.run(s.set_client_info, OAuthClientInformationFull(client_id="c", redirect_uris=[bridge.REDIRECT]))
    anyio.run(s.set_tokens, OAuthToken(access_token="a", refresh_token="r", expires_in=3600))
    return s


def _expire():
    d = json.loads(bridge.STORE.read_text())
    d["expires_at"] = time.time() - 1
    bridge.STORE.write_text(json.dumps(d))


def test_stored_expiry_is_restored_so_a_restart_refreshes(store):
    auth = bridge.make_auth(interactive=False)
    anyio.run(auth._initialize)
    assert auth.context.is_token_valid()
    _expire()
    auth = bridge.make_auth(interactive=False)
    anyio.run(auth._initialize)
    assert not auth.context.is_token_valid() and auth.context.can_refresh_token()  # refresh, not a login


def test_serve_mode_never_opens_a_browser(store):
    auth = bridge.make_auth(interactive=False)
    with pytest.raises(RuntimeError, match="bridge login"):
        anyio.run(auth.context.redirect_handler, "https://example.invalid/authorize")


def test_last_known_tools_survive_an_offline_start(store, monkeypatch):
    from mcp_types import ListToolsResult, Tool
    tools = ListToolsResult(tools=[Tool(name="price", input_schema={"type": "object"})])

    async def ok(fn, auth=None):
        return tools

    async def down(fn, auth=None):
        raise OSError("offline")

    monkeypatch.setattr(bridge, "remote", ok)
    anyio.run(bridge._list_tools, None, None)
    monkeypatch.setattr(bridge, "remote", down)
    assert [t.name for t in anyio.run(bridge._list_tools, None, None).tools] == ["price"]

    class P:
        name, arguments = "price", {}
    res = anyio.run(bridge._call_tool, None, P())
    assert res.is_error and "offline" in res.content[0].text


def test_corrupt_store_means_logged_out(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "STORE", tmp_path / "auth.json")
    bridge.STORE.write_text("{not json")
    assert anyio.run(bridge.FileStorage().get_tokens) is None
