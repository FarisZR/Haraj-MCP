"""Streamable HTTP transport for one owner, protected by one secret.

Every request must carry HARAJ_MCP_TOKEN as its bearer token, or an access token
that oauth.py gave to someone who knew it. The Haraj account's own token never
leaves the server.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import logging
import os
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

import anyio
import httpx
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from haraj_mcp.auth import load_credentials
from haraj_mcp.events import EventHub, EventsEndpoint
from haraj_mcp.oauth import OAuth
from haraj_mcp.server import HarajMCP, build_server, env_flag
from haraj_mcp.sign_in import LINK_SECONDS, SignInPages
from haraj_mcp.watch import DEFAULT_SECONDS, Watcher

log = logging.getLogger("haraj_mcp.http")

PATH = "/mcp"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
MIN_TOKEN = 32


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class HTTPConfig:
    host: str
    port: int
    token: str | None  # None: no checks at all, loopback only
    public_url: str | None = None  # origin only; turns OAuth and the web sign-in page on
    poll_seconds: float = DEFAULT_SECONDS

    @classmethod
    def from_env(cls) -> "HTTPConfig":
        host = os.environ.get("HARAJ_MCP_HOST", "127.0.0.1")
        try:
            port = int(os.environ.get("HARAJ_MCP_PORT", "8000"))
        except ValueError as exc:
            raise ConfigError("HARAJ_MCP_PORT must be a number.") from exc
        try:
            poll = float(os.environ.get("HARAJ_MCP_POLL_SECONDS") or DEFAULT_SECONDS)
        except ValueError as exc:
            raise ConfigError("HARAJ_MCP_POLL_SECONDS must be a number.") from exc
        if env_flag("HARAJ_MCP_NO_AUTH"):
            if host not in LOOPBACK:
                raise ConfigError("HARAJ_MCP_NO_AUTH only works on a loopback HARAJ_MCP_HOST.")
            return cls(host, port, None, None, poll)
        token = os.environ.get("HARAJ_MCP_TOKEN", "").strip()
        if len(token) < MIN_TOKEN or not token.isascii() or any(c.isspace() for c in token):
            raise ConfigError(
                f"Set HARAJ_MCP_TOKEN to a random secret of at least {MIN_TOKEN} characters, for "
                "example from: openssl rand -hex 32. Whoever has it can act on your Haraj account."
            )
        return cls(host, port, token, _origin(os.environ.get("HARAJ_MCP_PUBLIC_URL", "")), poll)


def _origin(value: str) -> str | None:
    value = value.strip().rstrip("/").removesuffix(PATH)
    if not value:
        return None
    parts = urlsplit(value)
    local = parts.scheme == "http" and parts.hostname in LOOPBACK
    if not parts.hostname or value != f"{parts.scheme}://{parts.netloc}" or parts.username:
        raise ConfigError("HARAJ_MCP_PUBLIC_URL must look like https://haraj.example.com")
    if parts.scheme != "https" and not local:
        raise ConfigError("HARAJ_MCP_PUBLIC_URL must use https.")
    return value


class TokenGate:
    """Nothing reaches the MCP path without the owner's token."""

    def __init__(self, app: ASGIApp, token: str, oauth: OAuth | None, metadata_url: str | None) -> None:
        self.app, self.token, self.oauth = app, token.encode(), oauth
        self.challenge = "Bearer" + (f' resource_metadata="{metadata_url}"' if metadata_url else "")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != PATH or self._allowed(scope):
            await self.app(scope, receive, send)
            return
        await JSONResponse({"error": "unauthorized"}, status_code=401,
                           headers={"WWW-Authenticate": self.challenge})(scope, receive, send)

    def _allowed(self, scope: Scope) -> bool:
        sent = [value for name, value in scope["headers"] if name == b"authorization"]
        if len(sent) != 1:
            return False
        kind, _, given = sent[0].partition(b" ")
        given = given.strip()
        if kind.lower() == b"bearer" and (
            hmac.compare_digest(given, self.token)
            or (self.oauth is not None and self.oauth.valid(given.decode("latin-1")))
        ):
            return True
        log.warning("Refused a wrong token")
        return False


def create_app(
    config: HTTPConfig, *, transport: httpx.AsyncBaseTransport | None = None, **server_options: Any
) -> Starlette:
    server = build_server(
        host=config.host, port=config.port, streamable_http_path=PATH,
        # Each request stands alone, so a restart does not break connected clients.
        stateless_http=True, json_response=True,
        # Host and Origin checks keep web pages away from an open local server.
        # With a token they add nothing, and the tunnel uses an internal host name.
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=config.token is None,
            allowed_hosts=[f"{h}:{config.port}" for h in ("127.0.0.1", "localhost", "[::1]")],
        ),
        **server_options,
    )
    app = server.streamable_http_app()

    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    app.router.routes.append(Route("/healthz", health))
    base_url = config.public_url
    if base_url is None and config.host in LOOPBACK:
        base_url = f"http://{'[::1]' if config.host == '::1' else config.host}:{config.port}"
    if base_url:
        pages = SignInPages(base_url, server.env_path)
        server.sign_in_help = lambda: {
            "sign_in_url": pages.new_link(), "valid_minutes": LINK_SECONDS // 60,
            "next_step": "Give the user this link to sign in to Haraj. Never ask for the password here.",
        }
        app.router.routes.append(Route("/connect/{token}", pages.handle, methods=["GET", "POST"]))
    if config.token:
        oauth = metadata_url = None
        if config.public_url:
            oauth = OAuth(config.token, config.public_url)
            metadata_url = f"{config.public_url}/.well-known/oauth-protected-resource{PATH}"
            app.router.routes += oauth.routes()
        app.user_middleware.append(Middleware(
            TokenGate, token=config.token, oauth=oauth, metadata_url=metadata_url))
        _add_events(app, server, config, transport)
    return app


def _add_events(
    app: Starlette, server: HarajMCP, config: HTTPConfig, transport: httpx.AsyncBaseTransport | None
) -> None:
    """Offer events for the toolsets in use. Only behind the token, as the events spec requires."""
    names = [event for tool, event in (
        ("conversations", "message.received"), ("notes", "notification.received"),
    ) if server.has_tool(tool)]
    if not names:
        return
    hub = EventHub(
        load_credentials(server.env_path).session_file.with_name("events.json"),
        names=[*names, "session.ended"], transport=transport,
        owner=hashlib.sha256(f"haraj-mcp events\0{config.token}".encode()).hexdigest(),
    )
    watcher = Watcher(hub, server.env_path, config.poll_seconds)
    server.advertise_events()
    app.state.events = hub
    app.user_middleware.append(Middleware(EventsEndpoint, path=PATH, hub=hub))
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(running: Starlette) -> AsyncIterator[Any]:
        async with inner(running) as state, anyio.create_task_group() as tasks:
            tasks.start_soon(hub.deliver_forever)
            tasks.start_soon(watcher.run_forever)
            yield state
            tasks.cancel_scope.cancel()

    app.router.lifespan_context = lifespan


def run() -> None:
    import uvicorn

    try:
        config = HTTPConfig.from_env()
        app = create_app(config)
    except (ConfigError, ValueError) as exc:
        raise SystemExit(f"haraj-mcp: {exc}") from None
    log.info(
        "haraj-mcp starting (Streamable HTTP on %s:%d, %s)", config.host, config.port,
        "no token, loopback only" if not config.token
        else f"token and OAuth at {config.public_url}" if config.public_url else "token only",
    )
    # One worker on purpose: confirmation codes, sign-in links and the session
    # lock are in memory, and events must be sent once.
    uvicorn.run(app, host=config.host, port=config.port, log_level="warning")
