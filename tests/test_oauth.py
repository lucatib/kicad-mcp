"""OAuth 2.1 on the HTTP transports, against a fake authorization server in memory."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from kicad_mcp import oauth, transport

ISSUER = "https://auth.example.com/realms/eda"
RESOURCE = "https://cad.example.com/mcp"


class FakeAS:
    """Authorization server: RFC 8414 metadata, JWKS, introspection; signs tokens."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "k1"
        self.hits: list[str] = []
        self.opaque: dict[str, dict] = {}

    def jwk(self):
        d = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {**d, "kid": self.kid, "use": "sig", "alg": "RS256"}

    def token(self, **claims):
        now = int(time.time())
        body = {"iss": ISSUER, "aud": RESOURCE, "sub": "user1", "client_id": "claude", "iat": now,
                "exp": now + 300, "scope": "kicad"} | claims
        body = {k: v for k, v in body.items() if v is not None}
        return jwt.encode(body, self.key, algorithm="RS256", headers={"kid": self.kid})

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        self.hits.append(path)
        if path == "/.well-known/oauth-authorization-server/realms/eda":
            return httpx2.Response(200, json={
                "issuer": ISSUER, "jwks_uri": "https://auth.example.com/certs",
                "introspection_endpoint": "https://auth.example.com/introspect",
                "authorization_endpoint": "https://auth.example.com/auth",
                "token_endpoint": "https://auth.example.com/token",
                "code_challenge_methods_supported": ["S256"]})
        if path == "/certs":
            return httpx2.Response(200, json={"keys": [self.jwk()]})
        if path == "/introspect":
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            return httpx2.Response(200, json=self.opaque.get(form["token"], {"active": False}))
        return httpx2.Response(404)

    def verifier(self, **cfg):
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))
        return oauth.OAuthVerifier(oauth.OAuthConfig(issuer=ISSUER, resource=RESOURCE, **cfg), http=client)


@pytest.fixture(scope="module")
def fas():
    return FakeAS()


def verify(v, token):
    return asyncio.run(v.verify_token(token))


# -- options ------------------------------------------------------------------

def test_oauth_options():
    o = transport.parse(["--http", "--host", "0.0.0.0", "--oauth-issuer", ISSUER, "--oauth-resource", RESOURCE,
                         "--oauth-scopes", "kicad,kicad:write"], env={"KICAD_MCP_OAUTH_CLIENT_SECRET": "x"})
    assert o.oauth.scopes == ["kicad", "kicad:write"] and o.oauth.client_secret == "x" and o.token is None
    o = transport.parse(["--http"], env={"KICAD_MCP_OAUTH_ISSUER": ISSUER, "KICAD_MCP_OAUTH_RESOURCE": RESOURCE})
    assert o.oauth.accepted_audiences() == [RESOURCE]


@pytest.mark.parametrize("args", [
    ["--oauth-issuer", ISSUER],
    ["--oauth-issuer", "http://auth.example.com", "--oauth-resource", RESOURCE],
    ["--oauth-issuer", ISSUER, "--oauth-resource", "cad.example.com/mcp"],
    ["--oauth-issuer", ISSUER, "--oauth-resource", RESOURCE, "--token", "t"],
])
def test_bad_oauth_options(args):
    with pytest.raises(SystemExit):
        transport.parse(["--http", *args], env={})


def test_http_issuer_allowed_on_loopback():
    o = transport.parse(["--http", "--oauth-issuer", "http://127.0.0.1:8080/realms/x",
                         "--oauth-resource", "http://localhost:8765/mcp"], env={})
    assert o.oauth.issuer.startswith("http://127.0.0.1")


def test_metadata_urls():
    assert oauth.metadata_urls(ISSUER) == [
        "https://auth.example.com/.well-known/oauth-authorization-server/realms/eda",
        "https://auth.example.com/.well-known/openid-configuration/realms/eda",
        "https://auth.example.com/realms/eda/.well-known/openid-configuration"]


# -- token checks -------------------------------------------------------------

def test_valid_jwt(fas):
    t = verify(fas.verifier(), fas.token(scope="kicad other"))
    assert t.scopes == ["kicad", "other"] and t.resource == RESOURCE and t.subject == "user1"
    assert t.client_id == "claude"


@pytest.mark.parametrize("claims", [
    {"aud": "https://other.example.com/mcp"},          # issued for another server
    {"iss": "https://evil.example.com"},
    {"exp": int(time.time()) - 3600},
    {"aud": None},
    {"exp": None},
])
def test_refused_jwt(fas, claims):
    assert verify(fas.verifier(), fas.token(**claims)) is None


def test_audience_list_and_override(fas):
    assert verify(fas.verifier(), fas.token(aud=["account", RESOURCE + "/"])) is not None
    assert verify(fas.verifier(audiences=["kicad-mcp"]), fas.token(aud="kicad-mcp")) is not None
    assert verify(fas.verifier(audiences=["kicad-mcp"]), fas.token()) is None


def test_refuses_symmetric_and_unsigned(fas):
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": RESOURCE, "exp": now + 300}
    # signed with the public key as an HMAC secret: the classic algorithm confusion
    pem = fas.key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")  # noqa: E731
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT", "kid": fas.kid}).encode()) + b"." + \
        b64(json.dumps(claims).encode())
    hs = (head + b"." + b64(hmac.new(pem, head, hashlib.sha256).digest())).decode()
    assert verify(fas.verifier(), hs) is None
    none = jwt.encode(claims, None, algorithm="none")
    assert verify(fas.verifier(), none) is None


def test_forged_signature(fas):
    other = FakeAS()
    assert verify(fas.verifier(), other.token()) is None


def test_key_rotation_refetches_keys(fas):
    v = fas.verifier()
    assert verify(v, fas.token()) is not None
    old_key, old_kid = fas.key, fas.kid
    try:
        fas.key, fas.kid = rsa.generate_private_key(public_exponent=65537, key_size=2048), "k2"
        v._jwks_at -= oauth.JWKS_MIN_REFRESH + 1
        assert verify(v, fas.token()) is not None
    finally:
        fas.key, fas.kid = old_key, old_kid


def test_opaque_tokens_need_introspection(fas):
    fas.opaque["abc"] = {"active": True, "iss": ISSUER, "aud": RESOURCE, "scope": "kicad",
                         "exp": int(time.time()) + 60, "client_id": "claude"}
    fas.opaque["foreign"] = {**fas.opaque["abc"], "aud": "https://other.example.com"}
    assert verify(fas.verifier(), "abc") is None                       # no client to introspect with
    v = fas.verifier(client_id="kicad-mcp", client_secret="s")
    assert verify(v, "abc").scopes == ["kicad"]
    assert verify(v, "foreign") is None
    assert verify(v, "nope") is None


def test_issuer_mismatch_in_metadata(fas):
    v = oauth.OAuthVerifier(oauth.OAuthConfig(issuer="https://auth.example.com/realms/other", resource=RESOURCE),
                            http=httpx2.AsyncClient(transport=httpx2.MockTransport(fas.handler)))
    assert verify(v, fas.token(iss="https://auth.example.com/realms/other")) is None


# -- the HTTP app -------------------------------------------------------------

def _app(fas, scopes=("kicad",)):
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("kicad-test")

    @server.tool()
    def ping() -> str:
        return "pong"

    opts = transport.Options("http", oauth=oauth.OAuthConfig(issuer=ISSUER, resource=RESOURCE,
                                                             scopes=list(scopes)))
    return transport.build_app(server, opts, verifier=fas.verifier(scopes=list(scopes)))


async def _requests(app, calls):
    inner = app.app
    out = []
    async with inner.router.lifespan_context(inner):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as c:
            for method, path, headers, body in calls:
                out.append(await c.request(method, path, headers=headers, json=body))
    return out


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def test_protected_resource_metadata_and_challenges(fas):
    meta, anon, bad, noscope, ok = asyncio.run(_requests(_app(fas), [
        ("GET", "/.well-known/oauth-protected-resource/mcp", {}, None),
        ("POST", "/mcp", MCP_HEADERS, INIT),
        ("POST", "/mcp", MCP_HEADERS | {"authorization": "Bearer " + fas.token(aud="https://x.example")}, INIT),
        ("POST", "/mcp", MCP_HEADERS | {"authorization": "Bearer " + fas.token(scope="email")}, INIT),
        ("POST", "/mcp", MCP_HEADERS | {"authorization": "Bearer " + fas.token()}, INIT),
    ]))
    assert meta.status_code == 200
    m = meta.json()
    assert m["resource"] == RESOURCE and m["authorization_servers"] == [ISSUER] and m["scopes_supported"] == ["kicad"]
    for r in (anon, bad):
        assert r.status_code == 401
        www = r.headers["www-authenticate"]
        assert www.startswith("Bearer ") and \
            'resource_metadata="https://cad.example.com/.well-known/oauth-protected-resource/mcp"' in www
        assert 'scope="kicad"' in www
    assert noscope.status_code == 403 and "insufficient_scope" in noscope.headers["www-authenticate"]
    assert ok.status_code == 200 and "pong" not in ok.text and "kicad-test" in ok.text

def test_known_key_is_rechecked_after_cache_expiry(fas):
    verifier = fas.verifier()
    old_token = fas.token()
    assert verify(verifier, old_token) is not None
    fas.key, fas.kid = rsa.generate_private_key(public_exponent=65537, key_size=2048), "replacement"
    verifier._jwks_at -= 3600
    assert verify(verifier, old_token) is None


def test_known_keys_survive_an_unreachable_issuer(fas):
    verifier = fas.verifier()
    token = fas.token()
    assert verify(verifier, token) is not None
    # the issuer goes down just as the cached keys expire
    verifier._http = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda request: httpx2.Response(503)))
    verifier._jwks_at -= 3600
    assert verify(verifier, token) is not None
    # with no keys ever fetched, an unreachable issuer still refuses
    cold = fas.verifier()
    cold._http = verifier._http
    assert verify(cold, token) is None
