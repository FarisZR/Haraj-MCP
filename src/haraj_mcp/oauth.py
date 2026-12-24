"""OAuth for clients that will not connect without it.

There are no accounts here. The client goes through the normal OAuth steps, and
the person connecting it pastes HARAJ_MCP_TOKEN on one page. Whoever has that
token is the owner. The idea is that of
https://github.com/FarisZR/oauth-to-bearer-mcp-proxy, inside this server.

Nothing is stored: client ids and access tokens are signed with a key made from
HARAJ_MCP_TOKEN. They survive a restart, and a new HARAJ_MCP_TOKEN ends them all.
Parameter checks, PKCE and client secrets are handled by the MCP SDK.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import ClientAuthenticator
from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams, construct_redirect_uri
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from haraj_mcp.sign_in import MAX_FORM_BYTES, page, read_limited

log = logging.getLogger("haraj_mcp.oauth")

TICKET_SECONDS = 600
CODE_SECONDS = 120
MAX_REGISTRATION = 16 * 1024
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")
# Schemes a browser would run or open itself instead of handing to an app.
NOT_AN_APP = ("http", "javascript", "data", "vbscript", "file", "blob", "about", "view-source")


class _Client(OAuthClientInformationFull):
    def validate_scope(self, requested_scope: str | None) -> list[str]:
        return []  # there are none; asking for some must not stop the sign-in


def _safe_redirect(value: Any) -> bool:
    try:
        url = AnyUrl(value)
    except ValidationError:
        return False
    if url.fragment is not None or url.username or url.password:
        return False
    if url.scheme == "https" or (url.scheme == "http" and url.host in LOOPBACK):
        return bool(url.host)
    return url.scheme not in NOT_AN_APP  # e.g. cursor://


class OAuth:
    def __init__(self, token: str, base_url: str) -> None:
        self._token = token.encode()
        self._key = hashlib.sha256(b"haraj-mcp oauth\0" + self._token).digest()
        self._base = base_url
        self._codes: dict[str, AuthorizationCode] = {}

    # ---- signed values

    def _sign(self, kind: str, **claims: Any) -> str:
        return jwt.encode({"kind": kind, "iss": self._base, **claims}, self._key, algorithm="HS256")

    def _read(self, kind: str, value: str) -> dict | None:
        try:
            claims = jwt.decode(value, self._key, algorithms=["HS256"], issuer=self._base,
                                options={"require": ["iss"]})
        except (jwt.PyJWTError, ValueError):
            return None
        return claims if claims.get("kind") == kind else None

    def valid(self, access_token: str) -> bool:
        return self._read("access", access_token) is not None

    # ---- what the SDK's handlers ask for

    async def get_client(self, client_id: str) -> _Client | None:
        found = self._read("client", client_id)
        if found is None:
            return None
        secret = None
        if found["method"] != "none":
            secret = hmac.new(self._key, client_id.encode(), hashlib.sha256).hexdigest()
        return _Client(
            client_id=client_id, client_secret=secret, client_name=found["name"],
            redirect_uris=found["redirects"], token_endpoint_auth_method=found["method"],
            grant_types=["authorization_code"],
        )

    async def authorize(self, client: _Client, params: AuthorizationParams) -> str:
        ticket = self._sign(
            "ticket", exp=int(time.time()) + TICKET_SECONDS, client=client.client_id,
            redirect=str(params.redirect_uri), explicit=params.redirect_uri_provided_explicitly,
            state=params.state, challenge=params.code_challenge,
        )
        return f"{self._base}/oauth/connect?ticket={ticket}"

    async def load_authorization_code(self, client: _Client, code: str) -> AuthorizationCode | None:
        return self._codes.get(code)

    async def exchange_authorization_code(self, client: _Client, code: AuthorizationCode) -> OAuthToken:
        del self._codes[code.code]
        return OAuthToken(access_token=self._sign("access", iat=int(time.time()),
                                                  jti=secrets.token_hex(8)))

    # ---- routes

    def routes(self) -> list[Route]:
        async def metadata(_: Request) -> Response:
            return JSONResponse({
                "issuer": self._base,
                "authorization_endpoint": f"{self._base}/oauth/authorize",
                "token_endpoint": f"{self._base}/oauth/token",
                "registration_endpoint": f"{self._base}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
                "code_challenge_methods_supported": ["S256"],
            })

        async def resource(_: Request) -> Response:
            return JSONResponse({
                "resource": f"{self._base}/mcp", "resource_name": "Haraj",
                "authorization_servers": [self._base], "bearer_methods_supported": ["header"],
            })

        return [
            Route("/.well-known/oauth-protected-resource", resource),
            Route("/.well-known/oauth-protected-resource/mcp", resource),
            Route("/.well-known/oauth-authorization-server", metadata),
            Route("/.well-known/openid-configuration", metadata),
            Route("/oauth/register", self._register, methods=["POST"]),
            Route("/oauth/authorize", AuthorizationHandler(self).handle),
            Route("/oauth/connect", self._connect, methods=["GET", "POST"]),
            Route("/oauth/token", TokenHandler(self, ClientAuthenticator(self)).handle,
                  methods=["POST"]),
        ]

    async def _register(self, request: Request) -> Response:
        def refuse(error: str, why: str) -> Response:
            return JSONResponse({"error": error, "error_description": why}, status_code=400)

        body = await read_limited(request, MAX_REGISTRATION)
        try:
            asked = json.loads(body or b"")
        except ValueError:
            asked = None
        if not isinstance(asked, dict):
            return refuse("invalid_client_metadata", "Send a JSON object of at most 16 KB")
        redirects = asked.get("redirect_uris")
        if not isinstance(redirects, list) or not redirects or not all(map(_safe_redirect, redirects)):
            return refuse("invalid_redirect_uri", "Use https, a loopback address or an app's own scheme")
        # client_secret_basic is answered with client_secret_post, which RFC 7591 allows.
        method = "none" if asked.get("token_endpoint_auth_method") == "none" else "client_secret_post"
        name = str(asked.get("client_name") or "An MCP client")[:80]
        now = int(time.time())
        client = await self.get_client(
            self._sign("client", iat=now, name=name, method=method, redirects=redirects))
        assert client is not None
        answer = {
            "client_id": client.client_id, "client_id_issued_at": now, "client_name": name,
            "redirect_uris": redirects, "token_endpoint_auth_method": method,
            "grant_types": ["authorization_code"], "response_types": ["code"],
        }
        if client.client_secret:
            answer.update(client_secret=client.client_secret, client_secret_expires_at=0)
        return JSONResponse(answer, status_code=201, headers={"Cache-Control": "no-store"})

    async def _connect(self, request: Request) -> Response:
        """The one page a person sees."""
        ticket = self._read("ticket", request.query_params.get("ticket", ""))
        client = await self.get_client(ticket["client"]) if ticket else None
        if ticket is None or client is None:
            return page("Connect", "<h1>This page has expired</h1><p>Start again in the app you "
                        "want to connect.</p>", 400)
        problem = ""
        if request.method == "POST":
            fields = parse_qs((await read_limited(request, MAX_FORM_BYTES) or b"").decode("utf-8", "replace"))
            if "cancel" in fields:
                return self._back(ticket, error="access_denied")
            given = fields.get("token", [""])[0].strip().encode()
            if hmac.compare_digest(given, self._token):
                log.info("Connected %r", client.client_name)
                return self._back(ticket, code=self._new_code(ticket))
            log.warning("Wrong token on the connect page")
            problem = '<p class="error" role="alert">That is not the token.</p>'

        parts = urlsplit(ticket["redirect"])
        target = parts.netloc if parts.scheme in ("https", "http") else f"the {parts.scheme} app"
        origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("https", "http") else f"{parts.scheme}:"
        return page(
            "Connect to Haraj",
            f"<h1>Connect {html.escape(client.client_name or '')}?</h1>"
            f"<p>It will be able to use your Haraj account through this server. Access goes to "
            f"<b>{html.escape(target)}</b>. Continue only if you just started this yourself.</p>"
            f'{problem}<form method="post"><label for="t">HARAJ_MCP_TOKEN</label>'
            '<input id="t" name="token" type="password" autocomplete="current-password" required '
            'autofocus><button>Connect</button>'
            '<button class="other" name="cancel" value="1" formnovalidate>Cancel</button></form>'
            "<small>The token is in the server's .env file.</small>",
            200, form_action=origin,  # browsers apply form-action to the redirect as well
        )

    def _new_code(self, ticket: dict) -> str:
        now = time.time()
        self._codes = {k: v for k, v in self._codes.items() if v.expires_at > now}
        code = secrets.token_urlsafe(32)
        self._codes[code] = AuthorizationCode(
            code=code, client_id=ticket["client"], expires_at=now + CODE_SECONDS, scopes=[],
            code_challenge=ticket["challenge"], redirect_uri=AnyUrl(ticket["redirect"]),
            redirect_uri_provided_explicitly=ticket["explicit"],
        )
        return code

    def _back(self, ticket: dict, **answer: str) -> Response:
        url = construct_redirect_uri(ticket["redirect"], state=ticket["state"], **answer)
        return RedirectResponse(url, 303, headers={"Cache-Control": "no-store",
                                                   "Referrer-Policy": "no-referrer"})
