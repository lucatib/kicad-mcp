"""OAuth 2.1 for the HTTP transports, as the MCP authorization specification asks.

The server is an OAuth 2.1 *resource server*; the tokens come from your own
authorization server (Keycloak, Entra ID, Auth0, Okta, Authentik, ...):

- it publishes its Protected Resource Metadata (RFC 9728) at
  /.well-known/oauth-protected-resource/<path>, naming the authorization
  server and the scopes, so a client finds where to sign in;
- a request without a valid token gets 401 with
  `WWW-Authenticate: Bearer resource_metadata="...", scope="..."`, one
  without the scope 403 insufficient_scope;
- a token is accepted only when it was issued by that authorization server
  *for this server* (its audience is this server's URL, the RFC 8707
  resource indicator), has not expired and carries the required scopes.
  Tokens are never passed on to anyone else.

JWT access tokens (RFC 9068) are checked locally against the authorization
server's published keys (jwks_uri); opaque tokens are checked with token
introspection (RFC 7662) when a client id and secret for it are given. The
endpoints are discovered from the issuer's metadata (RFC 8414, or OpenID
Connect discovery).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

from mcp.server.auth.provider import AccessToken

log = logging.getLogger("kicad_mcp.oauth")

ASYMMETRIC = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
LEEWAY = 60                 # seconds of clock skew
METADATA_TTL = 3600
JWKS_TTL = 300
JWKS_MIN_REFRESH = 60       # an unknown key id refetches the keys at most this often


@dataclass
class OAuthConfig:
    issuer: str
    resource: str                       # this server's public URL, e.g. https://cad.example.com/mcp
    scopes: list[str] = field(default_factory=list)
    audiences: list[str] = field(default_factory=list)   # default: [resource]
    client_id: str | None = None        # for introspection of opaque tokens
    client_secret: str | None = None
    jwks_uri: str | None = None         # override discovery
    introspection_endpoint: str | None = None
    algorithms: list[str] = field(default_factory=lambda: list(ASYMMETRIC))

    def accepted_audiences(self) -> list[str]:
        return [a.rstrip("/") for a in (self.audiences or [self.resource])]


def metadata_urls(issuer: str) -> list[str]:
    """Where an issuer's metadata may live: RFC 8414 first, then OpenID Connect discovery (both forms)."""
    u = urlparse(issuer)
    base = f"{u.scheme}://{u.netloc}"
    path = u.path.rstrip("/")
    return [f"{base}/.well-known/oauth-authorization-server{path}",
            f"{base}/.well-known/openid-configuration{path}",
            f"{base}{path}/.well-known/openid-configuration"]


def _b64json(part: str) -> dict:
    pad = "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part + pad))


def looks_like_jwt(token: str) -> bool:
    parts = token.split(".")
    if len(parts) != 3:
        return False
    try:
        return isinstance(_b64json(parts[0]), dict)
    except (ValueError, json.JSONDecodeError):
        return False


def scopes_of(claims: dict) -> list[str]:
    raw = claims.get("scope", claims.get("scp", []))
    if isinstance(raw, str):
        return raw.split()
    return [str(s) for s in raw] if isinstance(raw, list) else []


class OAuthVerifier:
    """TokenVerifier for the MCP SDK: JWT against the issuer's keys, else introspection."""

    def __init__(self, cfg: OAuthConfig, http=None):
        self.cfg = cfg
        self._http = http
        self._meta: dict | None = None
        self._meta_at = 0.0
        self._jwks = None
        self._jwks_at = 0.0
        self._lock = asyncio.Lock()

    # -- discovery ------------------------------------------------------
    def _client(self):
        if self._http is None:
            import httpx2  # noqa: PLC0415 - the MCP SDK's own HTTP client
            self._http = httpx2.AsyncClient(timeout=10, follow_redirects=False)
        return self._http

    async def metadata(self) -> dict:
        if self._meta is not None and time.time() - self._meta_at < METADATA_TTL:
            return self._meta
        errors = []
        for url in metadata_urls(self.cfg.issuer):
            try:
                r = await self._client().get(url, headers={"Accept": "application/json"})
            except Exception as exc:  # noqa: BLE001 - try the next form
                errors.append(f"{url}: {exc}")
                continue
            if r.status_code != 200:
                errors.append(f"{url}: HTTP {r.status_code}")
                continue
            meta = r.json()
            if str(meta.get("issuer", "")).rstrip("/") != self.cfg.issuer.rstrip("/"):
                errors.append(f"{url}: issuer {meta.get('issuer')!r} is not {self.cfg.issuer!r}")
                continue
            self._meta, self._meta_at = meta, time.time()
            return meta
        raise RuntimeError("authorization server metadata not found: " + "; ".join(errors))

    async def _keys(self, refresh: bool = False):
        import jwt  # noqa: PLC0415
        max_age = JWKS_MIN_REFRESH if refresh else JWKS_TTL
        if self._jwks is not None and time.time() - self._jwks_at < max_age:
            return self._jwks
        try:
            uri = self.cfg.jwks_uri or (await self.metadata()).get("jwks_uri")
            if not uri:
                raise RuntimeError("the authorization server publishes no jwks_uri")
            r = await self._client().get(uri, headers={"Accept": "application/json"})
            r.raise_for_status()
            self._jwks, self._jwks_at = jwt.PyJWKSet.from_dict(r.json()), time.time()
        except Exception as exc:
            if self._jwks is None:
                raise
            # the issuer is unreachable for a moment: the keys it last published still sign valid tokens
            log.warning("could not refresh the issuer's keys, keeping the last ones: %s", exc)
        return self._jwks

    # -- verification ---------------------------------------------------
    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            if looks_like_jwt(token):
                claims = await self._verify_jwt(token)
            elif self.cfg.client_id and (self.cfg.introspection_endpoint or await self._has_introspection()):
                claims = await self._introspect(token)
            else:
                log.info("refused an opaque token: no introspection client configured")
                return None
        except Exception as exc:  # noqa: BLE001 - any failure is a refusal, logged
            log.info("token refused: %s", exc)
            return None
        if claims is None:
            return None
        return self._access(token, claims)

    async def _has_introspection(self) -> bool:
        try:
            return bool((await self.metadata()).get("introspection_endpoint"))
        except RuntimeError:
            return False

    async def _verify_jwt(self, token: str) -> dict | None:
        import jwt  # noqa: PLC0415
        header = jwt.get_unverified_header(token)
        alg = header.get("alg", "")
        if alg not in self.cfg.algorithms:
            log.info("token refused: algorithm %r not accepted", alg)
            return None
        async with self._lock:
            keys = await self._keys()
            kid = header.get("kid")
            key = next((k for k in keys.keys if kid is None or k.key_id == kid), None)
            if key is None:
                keys = await self._keys(refresh=True)
                key = next((k for k in keys.keys if kid is None or k.key_id == kid), None)
        if key is None:
            log.info("token refused: unknown key id %r", kid)
            return None
        claims = jwt.decode(token, key=key.key, algorithms=[alg], issuer=self.cfg.issuer, leeway=LEEWAY,
                            options={"require": ["exp", "iss", "aud"], "verify_aud": False})
        if not self._for_me(claims):
            return None
        return claims

    def _for_me(self, claims: dict) -> bool:
        """Issued for this server (RFC 8707): an audience equal to ours, a trailing slash aside."""
        aud = claims.get("aud")
        auds = [aud] if isinstance(aud, str) else list(aud or [])
        if any(str(a).rstrip("/") in self.cfg.accepted_audiences() for a in auds):
            return True
        log.info("token refused: audience %r is not this server", aud)
        return False

    async def _introspect(self, token: str) -> dict | None:
        url = self.cfg.introspection_endpoint or (await self.metadata())["introspection_endpoint"]
        r = await self._client().post(url, data={"token": token, "token_type_hint": "access_token"},
                                      auth=(self.cfg.client_id, self.cfg.client_secret or ""),
                                      headers={"Accept": "application/json"})
        r.raise_for_status()
        claims = r.json()
        if not claims.get("active"):
            return None
        now = time.time()
        if "exp" in claims and claims["exp"] + LEEWAY < now:
            return None
        if "iss" in claims and str(claims["iss"]).rstrip("/") != self.cfg.issuer.rstrip("/"):
            return None
        return claims if self._for_me(claims) else None

    def _access(self, token: str, claims: dict) -> AccessToken | None:
        aud = claims.get("aud")
        auds = [aud] if isinstance(aud, str) else list(aud or [])
        resource = next((a for a in auds if str(a).rstrip("/") in self.cfg.accepted_audiences()), None)
        return AccessToken(
            token=token,
            client_id=str(claims.get("client_id") or claims.get("azp") or claims.get("sub") or ""),
            scopes=scopes_of(claims),
            expires_at=int(claims["exp"]) if "exp" in claims else None,
            resource=str(resource) if resource else None,
            subject=str(claims["sub"]) if "sub" in claims else None,
            claims={k: v for k, v in claims.items() if k in ("iss", "act", "azp", "email", "name")},
        )


class ScopeChallenge:
    """Add the scopes to Bearer challenges (MCP 2025-11-25: 401/403 SHOULD name the scope needed)."""

    def __init__(self, app, scopes: list[str]):
        self.app = app
        self.scope_param = (', scope="' + " ".join(scopes) + '"').encode() if scopes else b""

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.scope_param:
            return await self.app(scope, receive, send)

        async def patched(msg):
            if msg["type"] == "http.response.start" and msg.get("status") in (401, 403):
                headers = []
                for k, v in msg.get("headers", []):
                    if k.lower() == b"www-authenticate" and b"scope=" not in v:
                        v = v + self.scope_param
                    headers.append((k, v))
                msg = {**msg, "headers": headers}
            await send(msg)

        return await self.app(scope, receive, patched)
