"""How the server talks: stdio (the default), or HTTP for clients on other machines.

  kicad-mcp                                   stdio, for a local client
  kicad-mcp --http [--host H] [--port P]      streamable HTTP at http://H:P/mcp
  kicad-mcp --sse                             the older SSE transport

The tools read and write files and run KiCad scripts, so HTTP listens on
127.0.0.1 unless told otherwise, and any other address needs a token: clients
then send "Authorization: Bearer <token>". The same settings come from
KICAD_MCP_TRANSPORT (stdio, http, sse), KICAD_MCP_HOST, KICAD_MCP_PORT,
KICAD_MCP_PATH and KICAD_MCP_TOKEN.

For a shared server, use OAuth 2.1 as the MCP authorization specification
describes (see oauth.py): the server becomes a resource server of your
authorization server, publishes its Protected Resource Metadata and accepts
only tokens issued for it.

  kicad-mcp --http --host 0.0.0.0 \
      --oauth-issuer https://login.example.com/realms/eda \
      --oauth-resource https://cad.example.com/mcp --oauth-scopes kicad

or KICAD_MCP_OAUTH_ISSUER, KICAD_MCP_OAUTH_RESOURCE, KICAD_MCP_OAUTH_SCOPES,
KICAD_MCP_OAUTH_AUDIENCE, KICAD_MCP_OAUTH_JWKS_URI, and for opaque tokens
(introspection) KICAD_MCP_OAUTH_CLIENT_ID and KICAD_MCP_OAUTH_CLIENT_SECRET.
The resource URL must be https unless it is on loopback.

What clients may reach (see access.py):
  --root DIR          limit every path a tool takes to DIR (repeatable;
                      KICAD_MCP_ROOTS, separated by os.pathsep)
  --require-live-placement
                      require place_footprints to edit the open PCB in KiCad
  --allow-script      offer run_kicad_script over HTTP/SSE or with --root
  --no-script         withdraw it over stdio too (KICAD_MCP_ENABLE_SCRIPT=0/1)
  --trust-project-code
                      over HTTP/SSE too, run the code projects carry: KiKit
                      preset Python, ngspice's .spiceinit and included
                      .control blocks (KICAD_MCP_TRUST_PROJECT_CODE=1)
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import os
import sys
from dataclasses import dataclass, field
from urllib.parse import urlparse

from .oauth import OAuthConfig, OAuthVerifier, ScopeChallenge

DEFAULT_PORT = 8765


@dataclass
class Options:
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = DEFAULT_PORT
    path: str = "/mcp"
    token: str | None = None
    oauth: OAuthConfig | None = None
    roots: list[str] = field(default_factory=list)
    allow_script: bool | None = None  # None: on for stdio without roots, else off
    require_live_placement: bool = False
    trust_project_code: bool = False  # over HTTP/SSE, run KiKit presets and ngspice project config
    compact: bool = False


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
    p.add_argument("--compact", action="store_true", help="discover operation schemas on demand")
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
    o = p.add_argument_group("OAuth 2.1 (MCP authorization)")
    o.add_argument("--oauth-issuer", default=env.get("KICAD_MCP_OAUTH_ISSUER") or None,
                   help="authorization server (issuer URL) whose tokens are accepted")
    o.add_argument("--oauth-resource", default=env.get("KICAD_MCP_OAUTH_RESOURCE") or None,
                   help="this server's public URL, the audience tokens must be issued for")
    o.add_argument("--oauth-scopes", default=env.get("KICAD_MCP_OAUTH_SCOPES", ""),
                   help="scopes a token must carry, space or comma separated")
    o.add_argument("--oauth-audience", default=env.get("KICAD_MCP_OAUTH_AUDIENCE", ""),
                   help="audiences to accept instead of the resource URL (e.g. a client id)")
    o.add_argument("--oauth-jwks-uri", default=env.get("KICAD_MCP_OAUTH_JWKS_URI") or None)
    o.add_argument("--oauth-client-id", default=env.get("KICAD_MCP_OAUTH_CLIENT_ID") or None,
                   help="client for token introspection of opaque tokens")
    g = p.add_argument_group("What clients may reach")
    g.add_argument("--root", action="append", default=None, metavar="DIR",
                   help="only files and folders under DIR (repeatable)")
    g.add_argument("--require-live-placement", action="store_true",
                   help="require place_footprints to edit the open PCB in KiCad")
    g.add_argument("--trust-project-code", action="store_true",
                   help="over HTTP/SSE too, run code from project files (KiKit presets, ngspice "
                        ".spiceinit, the schematic's and included .control blocks): only for projects from people you trust")
    s = g.add_mutually_exclusive_group()
    s.add_argument("--allow-script", dest="allow_script", action="store_const", const=True, default=None,
                   help="offer run_kicad_script (arbitrary Python) even over HTTP/SSE or with --root")
    s.add_argument("--no-script", dest="allow_script", action="store_const", const=False,
                   help="never offer run_kicad_script")
    a = p.parse_args(argv)
    transport = a.transport or env.get("KICAD_MCP_TRANSPORT", "stdio").lower()
    if transport in ("streamable-http", "streamable_http"):
        transport = "http"
    if transport not in ("stdio", "http", "sse"):
        p.error(f"unknown transport {transport!r}: use stdio, http or sse")
    opts = Options(transport, a.host, a.port, "/" + a.path.strip("/"), a.token)
    roots = a.root if a.root is not None else [r for r in env.get("KICAD_MCP_ROOTS", "").split(os.pathsep) if r]
    opts.compact = a.compact
    opts.roots = roots
    opts.require_live_placement = a.require_live_placement
    opts.trust_project_code = a.trust_project_code or env.get("KICAD_MCP_TRUST_PROJECT_CODE") == "1"
    opts.allow_script = a.allow_script
    if opts.allow_script is None and env.get("KICAD_MCP_ENABLE_SCRIPT") in ("0", "1"):
        opts.allow_script = env["KICAD_MCP_ENABLE_SCRIPT"] == "1"
    if a.oauth_issuer or a.oauth_resource:
        if not (a.oauth_issuer and a.oauth_resource):
            p.error("OAuth needs both --oauth-issuer and --oauth-resource")
        if a.token:
            p.error("use either --token or OAuth, not both")
        for what, url in (("issuer", a.oauth_issuer), ("resource", a.oauth_resource)):
            u = urlparse(url)
            if u.scheme not in ("https", "http") or not u.netloc or u.fragment:
                p.error(f"--oauth-{what} must be an absolute URL without a fragment: {url!r}")
            if u.scheme == "http" and not is_loopback(u.hostname or ""):
                p.error(f"--oauth-{what} must use https (http only on loopback): {url!r}")
        split = lambda v: [x for x in v.replace(",", " ").split() if x]  # noqa: E731
        opts.oauth = OAuthConfig(
            issuer=a.oauth_issuer, resource=a.oauth_resource, scopes=split(a.oauth_scopes),
            audiences=split(a.oauth_audience), jwks_uri=a.oauth_jwks_uri, client_id=a.oauth_client_id,
            client_secret=env.get("KICAD_MCP_OAUTH_CLIENT_SECRET") or None)
    if transport != "stdio" and not is_loopback(opts.host) and not (opts.token or opts.oauth):
        p.error(f"listening on {opts.host} exposes file access and KiCad scripting to the network: "
                "configure OAuth (--oauth-issuer/--oauth-resource) or pass --token (or KICAD_MCP_TOKEN), "
                "or keep the default host 127.0.0.1")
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


def loopback_security(host: str):
    """Host/Origin checks for a server on loopback: the address it listens on, and the usual local names."""
    from mcp.server.transport_security import TransportSecuritySettings  # noqa: PLC0415
    bare = host.strip("[]")
    names = {"127.0.0.1", "localhost", "[::1]", f"[{bare}]" if ":" in bare else bare}
    return TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                     allowed_hosts=sorted(f"{n}:*" for n in names),
                                     allowed_origins=sorted(f"http://{n}:*" for n in names))


def enable_oauth(server, cfg: OAuthConfig, verifier: OAuthVerifier | None = None) -> OAuthVerifier:
    """Make `server` an OAuth resource server: bearer checks, 401 challenges, RFC 9728 metadata."""
    from mcp.server.auth.settings import AuthSettings  # noqa: PLC0415
    verifier = verifier or OAuthVerifier(cfg)
    # the verifier checks the audience itself (RFC 8707), so the SDK need not
    server.settings.auth = AuthSettings(issuer_url=cfg.issuer, resource_server_url=cfg.resource,
                                        required_scopes=cfg.scopes or None, validate_token_resource=False)
    server._token_verifier = verifier
    return verifier


def build_app(server, opts: Options, verifier: OAuthVerifier | None = None):
    """The ASGI app for `opts`: the MCP endpoint, behind OAuth or the static token when configured."""
    from mcp.server.transport_security import TransportSecuritySettings  # noqa: PLC0415
    if opts.oauth:
        enable_oauth(server, opts.oauth, verifier)
    if is_loopback(opts.host):
        # On loopback no token is asked for, so the Host and Origin checks are the guard against a
        # web page reaching the server through DNS rebinding. The SDK turns them on only for
        # 127.0.0.1, localhost and ::1; any other loopback address (127.0.0.2, ::ffff:127.0.0.1)
        # would be left open, so they are set here for every loopback host.
        security = loopback_security(opts.host)
    else:
        # off loopback the Host header is whatever name clients use; the token is the guard
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    if opts.transport == "sse":
        app = server.sse_app(transport_security=security, host=opts.host)
    else:
        app = server.streamable_http_app(streamable_http_path=opts.path, transport_security=security,
                                         host=opts.host)
    if opts.oauth:
        return ScopeChallenge(app, opts.oauth.scopes)
    return BearerAuth(app, opts.token) if opts.token else app


def serve(server, opts: Options) -> None:
    if opts.transport == "stdio":
        server.run(transport="stdio")
        return
    import uvicorn  # noqa: PLC0415
    app = build_app(server, opts)
    where = f"http://{opts.host}:{opts.port}{opts.path if opts.transport == 'http' else '/sse'}"
    guard = (f" (OAuth 2.1, tokens from {opts.oauth.issuer} for {opts.oauth.resource})" if opts.oauth
             else " (bearer token required)" if opts.token else "")
    print(f"kicad-mcp: {opts.transport} on {where}{guard}", file=sys.stderr, flush=True)
    from . import access  # noqa: PLC0415
    reach = access.describe()
    placement = "live editor required" if reach["require_live_placement"] else "file fallback allowed"
    print(f"kicad-mcp: run_kicad_script {reach['run_kicad_script']}; place_footprints {placement}; "
          + f"project code (KiKit presets, ngspice config) {reach['kikit_panels']}; "
          + (f"paths limited to {', '.join(reach['roots'])}" if reach["roots"]
             else "any path the server account can reach (use --root to limit)"),
          file=sys.stderr, flush=True)
    uvicorn.run(app, host=opts.host, port=opts.port, log_level="warning")
