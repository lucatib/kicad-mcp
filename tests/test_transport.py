"""Transport options: stdio by default, HTTP on loopback, a token required anywhere else."""

from __future__ import annotations

import asyncio

import pytest

from kicad_mcp import transport


def test_defaults_to_stdio():
    o = transport.parse([], env={})
    assert (o.transport, o.host, o.port, o.path, o.token) == ("stdio", "127.0.0.1", transport.DEFAULT_PORT, "/mcp", None)


def test_http_from_flags_and_env():
    assert transport.parse(["--http", "--port", "9000", "--path", "kicad"], env={}).path == "/kicad"
    o = transport.parse([], env={"KICAD_MCP_TRANSPORT": "streamable-http", "KICAD_MCP_PORT": "9001"})
    assert (o.transport, o.port) == ("http", 9001)


def test_off_loopback_needs_a_token(capsys):
    with pytest.raises(SystemExit):
        transport.parse(["--http", "--host", "0.0.0.0"], env={})
    assert "token" in capsys.readouterr().err
    o = transport.parse(["--http", "--host", "0.0.0.0"], env={"KICAD_MCP_TOKEN": "t"})
    assert o.token == "t"


@pytest.mark.parametrize("host,loop", [("127.0.0.1", True), ("localhost", True), ("::1", True),
                                       ("[::1]", True), ("0.0.0.0", False), ("192.168.1.5", False),
                                       ("myhost", False)])
def test_loopback(host, loop):
    assert transport.is_loopback(host) is loop


def _call(app, headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        sent.append(msg)

    scope = {"type": "http", "headers": headers, "method": "POST", "path": "/mcp"}
    asyncio.run(app(scope, receive, send))
    return sent


def test_bearer_token_guard():
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})

    app = transport.BearerAuth(inner, "s3cret")
    assert _call(app, [])[0]["status"] == 401
    assert _call(app, [(b"authorization", b"Bearer wrong")])[0]["status"] == 401
    assert _call(app, [(b"authorization", b"Bearer s3cret")])[0]["status"] == 200
    assert len(reached) == 1


_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "127.1.2.3", "::1"])
def test_every_loopback_host_refuses_a_rebound_name(host):
    """No token on loopback, so a web page reaching it by DNS rebinding (a foreign Host) must be refused."""
    from starlette.testclient import TestClient

    from kicad_mcp import server
    opts = transport.parse(["--http", "--host", host], env={})
    assert opts.token is None
    url = f"http://[{host}]:8765" if ":" in host else f"http://{host}:8765"
    with TestClient(transport.build_app(server.mcp, opts), base_url=url) as c:
        accept = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        bad = c.post("/mcp", json=_INIT, headers={**accept, "Host": "evil.example:8765",
                                                  "Origin": "http://evil.example:8765"})
        assert bad.status_code == 421
        good = c.post("/mcp", json=_INIT, headers=accept)
        assert good.status_code == 200, good.text
