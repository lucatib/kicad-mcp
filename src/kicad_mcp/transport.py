"""How the server talks: stdio (the default), or HTTP for clients on other machines.

  kicad-mcp                                   stdio, for a local client
  kicad-mcp --http [--host H] [--port P]      streamable HTTP at http://H:P/mcp
  kicad-mcp --sse                             the older SSE transport

The tools read and write files and run KiCad scripts, so HTTP listens on
127.0.0.1 unless told otherwise, and any other address needs a token: clients
then send "Authorization: Bearer <token>". The same settings come from
KICAD_MCP_TRANSPORT (stdio, http, sse), KICAD_MCP_HOST, KICAD_MCP_PORT,
KICAD_MCP_PATH and KICAD_MCP_TOKEN.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import os
import sys
from dataclasses import dataclass

DEFAULT_PORT = 8765


@dataclass
class Options:
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    path: str = "/mcp"
    token: str | None = None


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def parse(argv: list[str], env: dict[str, str] | None = None) -> Options:
    env = os.environ if env is None else env
    p = argparse.ArgumentParser(prog="kicad-mcp", description="KiCad MCP server.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--stdio", dest="transport", action="store_const", const="stdio")
    mode.add_argument("--http", dest="transport", action="store_const", const="http",
                      help="streamable HTTP")
    mode.add_argument("--sse", dest="transport", action="store_const", const="sse")
    p.add_argument("--host", default=env.get("KICAD_MCP_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env.get("KICAD_MCP_PORT", DEFAULT_PORT)))
    p.add_argument("--path", default=env.get("KICAD_MCP_PATH", "/mcp"), help="HTTP endpoint path")
    p.add_argument("--token", default=env.get("KICAD_MCP_TOKEN") or None,
                   help="bearer token clients must send (required off loopback)")
    a = p.parse_args(argv)
    transport = a.transport or env.get("KICAD_MCP_TRANSPORT", "stdio").lower()
    if transport in ("streamable-http", "streamable_http"):
        transport = "http"
    if transport not in ("stdio", "http", "sse"):
        p.error(f"unknown transport {transport!r}: use stdio, http or sse")
    opts = Options(transport, a.host, a.port, "/" + a.path.strip("/"), a.token)
    if transport != "stdio" and not is_loopback(opts.host) and not opts.token:
        p.error(f"listening on {opts.host} exposes file access and KiCad scripting to the network: "
                "pass --token (or KICAD_MCP_TOKEN), or keep the default host 127.0.0.1")
    return opts


class BearerAuth:
    """ASGI middleware: refuse HTTP requests without the right bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        got = headers.get(b"authorization", b"")
        if got.lower().startswith(b"bearer ") and hmac.compare_digest(got[7:].strip(), self.token):
            return await self.app(scope, receive, send)
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"),
                                (b"www-authenticate", b'Bearer realm="kicad-mcp"')]})
        await send({"type": "http.response.body", "body": b'{"error":"missing or wrong bearer token"}'})


def build_app(server, opts: Options):
    """The ASGI app for `opts`: the MCP endpoint, wrapped in the token check when there is a token."""
    from mcp.server.transport_security import TransportSecuritySettings  # noqa: PLC0415
    security = None
    if not is_loopback(opts.host):
        # off loopback the Host header is whatever name clients use; the token is the guard
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    if opts.transport == "sse":
        app = server.sse_app(transport_security=security, host=opts.host)
    else:
        app = server.streamable_http_app(streamable_http_path=opts.path, transport_security=security,
                                         host=opts.host)
    return BearerAuth(app, opts.token) if opts.token else app


def serve(server, opts: Options) -> None:
    if opts.transport == "stdio":
        server.run(transport="stdio")
        return
    import uvicorn  # noqa: PLC0415
    app = build_app(server, opts)
    where = f"http://{opts.host}:{opts.port}{opts.path if opts.transport == 'http' else '/sse'}"
    print(f"kicad-mcp: {opts.transport} on {where}" + (" (bearer token required)" if opts.token else ""),
          file=sys.stderr, flush=True)
    uvicorn.run(app, host=opts.host, port=opts.port, log_level="warning")
