"""The HTTP transport end to end: a real server on a loopback port and the MCP
SDK's own OAuth client. Nothing here implements the client side of OAuth."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientMetadata
from pydantic import AnyUrl

from haraj_mcp.http_app import ConfigError, HTTPConfig, create_app
from haraj_mcp.oauth import OAuth

TOKEN = "0123456789abcdef" * 4
CALLBACK = "http://127.0.0.1:9/callback"


@contextlib.asynccontextmanager
async def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        server.should_exit = True
        await task


@contextlib.asynccontextmanager
async def running(poll_seconds=60, receiver=None, oauth=True):
    """Yields the server's origin."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    app = create_app(HTTPConfig("127.0.0.1", port, TOKEN, base if oauth else None, poll_seconds),
                     toolsets=["all"], read_only=False)
    if receiver:
        app.state.events._transport = httpx.MockTransport(receiver)
    async with serve(app, port):
        yield base


def call(name="my_listings", arguments=None) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}}}


async def post(base, token=TOKEN, body=None, **headers):
    if token:
        headers["Authorization"] = f"Bearer {token}"
    headers.setdefault("Accept", "application/json, text/event-stream")
    async with httpx.AsyncClient() as http:
        return await http.post(f"{base}/mcp", json=body or call(), headers=headers)


class Storage:
    tokens = client = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.client

    async def set_client_info(self, client):
        self.client = client


@contextlib.asynccontextmanager
async def mcp_client(base, storage, **metadata):
    answer: dict = {}

    async def browser(url):
        """The person: opens the page, pastes the token, is sent back."""
        async with httpx.AsyncClient(follow_redirects=True) as http:
            shown = await http.get(url)
            assert shown.status_code == 200 and "Connect test?" in shown.text
        async with httpx.AsyncClient() as http:
            sent_back = await http.post(shown.url, data={"token": TOKEN})
        assert sent_back.headers["location"].startswith(CALLBACK)
        query = parse_qs(urlsplit(sent_back.headers["location"]).query)
        answer["value"] = query["code"][0], query["state"][0]

    async def callback():
        return answer["value"]

    provider = OAuthClientProvider(
        server_url=f"{base}/mcp", storage=storage, redirect_handler=browser, callback_handler=callback,
        client_metadata=OAuthClientMetadata(
            client_name="test", redirect_uris=[AnyUrl(CALLBACK)], **metadata))
    async with httpx.AsyncClient(auth=provider, timeout=20) as http:
        async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                yield session


@pytest.mark.parametrize("metadata", [
    {}, {"token_endpoint_auth_method": "none"}, {"token_endpoint_auth_method": "client_secret_basic"},
    {"scope": "openid offline_access"},
])
def test_standard_oauth_client_connects_and_uses_tools(haraj, metadata):
    async def scenario():
        async with running() as base:
            storage = Storage()
            async with mcp_client(base, storage, **metadata) as session:
                await session.initialize()
                listings = await session.call_tool("my_listings", {})
                args = {"post_id": 555, "outcome": "not_sold"}
                preview = json.loads((await session.call_tool("close_listing", args)).content[0].text)
                # A separate stateless request: the code must survive between them.
                done = await session.call_tool(
                    "close_listing", {**args, "confirmation_code": preview["confirmation_code"]})
            return storage, listings, done

    storage, listings, done = asyncio.run(scenario())
    assert not listings.isError and json.loads(listings.content[0].text)["listings"]
    assert json.loads(done.content[0].text)["status"] == "deleted"
    assert len(haraj.sent("deletePost")) == 1
    assert TOKEN not in storage.tokens.access_token + storage.client.model_dump_json()


def test_fixed_token_works_as_the_tunnel_sends_it(haraj):
    async def scenario():
        async with running(oauth=False) as base:
            async with httpx.AsyncClient() as http:
                pages = [(await http.get(base + path)).status_code for path in (
                    "/healthz", "/oauth/authorize", "/.well-known/oauth-protected-resource/mcp")]
            return await post(base, Host="haraj-mcp:8000"), await post(base, None), pages

    good, refused, pages = asyncio.run(scenario())
    assert good.status_code == 200 and not good.json()["result"]["isError"]
    assert refused.status_code == 401 and refused.headers["www-authenticate"] == "Bearer"
    assert pages == [200, 404, 404]


def test_wrong_tokens_get_401(haraj):
    async def scenario():
        async with running() as base:
            ours, other = OAuth(TOKEN, base), OAuth("x" * 64, base)
            tokens = {
                "none": None, "garbage": "abc", "almost": TOKEN[:-1], "not ascii": "\u00e9" * 64,
                "older HARAJ_MCP_TOKEN": other._sign("access"),
                "other server": OAuth(TOKEN, "https://other.example")._sign("access"),
                "client id": ours._sign("client"), "ticket": ours._sign("ticket"),
                "unsigned": jwt.encode({"kind": "access", "iss": base}, None, algorithm="none"),
            }
            answers = {}
            for name, token in tokens.items():
                headers = {"Authorization": f"Bearer {token}".encode("latin-1")} if token else {}
                async with httpx.AsyncClient() as http:
                    answers[name] = await http.post(f"{base}/mcp", json=call(), headers=headers)
            return base, answers, await post(base, ours._sign("access"))

    base, answers, good = asyncio.run(scenario())
    assert {name: a.status_code for name, a in answers.items()} == dict.fromkeys(answers, 401)
    for answer in answers.values():
        assert answer.headers["www-authenticate"] == (
            f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"')
    assert good.status_code == 200
    assert len(haraj.calls) == len(haraj.sent("posts")) + len(haraj.sent("user"))


def oauth_page(scenario):
    """Runs scenario(http, open_page) with a registered client named <Evil>."""
    async def main():
        async with running() as base:
            async with httpx.AsyncClient(base_url=base) as http:
                client = (await http.post("/oauth/register", json={
                    "client_name": "<Evil>", "redirect_uris": ["https://app.example/cb?x=1"],
                    "token_endpoint_auth_method": "none"})).json()
                query = {"client_id": client["client_id"], "redirect_uri": "https://app.example/cb?x=1",
                         "response_type": "code", "code_challenge": "c" * 43,
                         "code_challenge_method": "S256", "state": "s&1"}

                async def open_page(**over):
                    return await http.get("/oauth/authorize", params={**query, **over})

                return await scenario(http, open_page)
    return asyncio.run(main())


def test_the_page_needs_the_token_and_says_who_asks(haraj):
    async def scenario(http, open_page):
        url = (await open_page()).headers["location"]
        shown = await http.get(url)
        wrong = await http.post(url, data={"token": "wrong"})
        cancelled = await http.post(url, data={"cancel": "1", "token": TOKEN})
        right = await http.post(url, data={"token": f" {TOKEN}\n"})
        forged = await http.get(re.sub(r"\.[^.]+$", ".AAAA", url))
        return shown, wrong, cancelled, right, forged

    shown, wrong, cancelled, right, forged = oauth_page(scenario)
    assert "Connect &lt;Evil&gt;?" in shown.text and "<b>app.example</b>" in shown.text
    assert "form-action 'self' https://app.example" in shown.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in shown.headers["content-security-policy"]
    assert wrong.status_code == 200 and "not the token" in wrong.text
    refused = parse_qs(urlsplit(cancelled.headers["location"]).query)
    assert refused == {"x": ["1"], "state": ["s&1"], "error": ["access_denied"]}
    query = parse_qs(urlsplit(right.headers["location"]).query)
    assert query["state"] == ["s&1"] and query["x"] == ["1"] and query["code"]
    assert forged.status_code == 400


def test_codes_work_once_and_only_with_the_verifier(haraj):
    import base64
    import hashlib

    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    async def scenario(http, open_page):
        url = (await open_page(code_challenge=challenge)).headers["location"]
        client = parse_qs(urlsplit(url).query)["ticket"][0]
        client = jwt.decode(client, options={"verify_signature": False})["client"]
        back = await http.post(url, data={"token": TOKEN})
        form = {"grant_type": "authorization_code", "client_id": client,
                "code": parse_qs(urlsplit(back.headers["location"]).query)["code"][0],
                "redirect_uri": "https://app.example/cb?x=1", "code_verifier": verifier}
        return [
            await http.post("/oauth/token", data={**form, **change})
            for change in ({"code_verifier": "w" * 50}, {"redirect_uri": "https://app.example/"},
                           {"client_id": "nope"}, {}, {})
        ]

    answers = oauth_page(scenario)
    assert [a.status_code for a in answers] == [400, 400, 401, 200, 400]
    assert answers[3].json()["token_type"] == "Bearer"


def test_unregistered_callback_and_missing_pkce_are_refused(haraj):
    async def scenario(http, open_page):
        return [await open_page(redirect_uri="https://evil.example/"),
                await open_page(client_id="nope"), await open_page(code_challenge_method="plain")]

    stranger, unknown, plain = oauth_page(scenario)
    assert stranger.status_code == unknown.status_code == 400
    assert plain.headers["location"].startswith("https://app.example/cb") and "error=" in plain.headers["location"]


@pytest.mark.parametrize("redirect, allowed", [
    ("https://chatgpt.com/connector_platform_oauth_redirect", True),
    ("http://127.0.0.1:5000/cb", True), ("http://localhost/cb", True), ("http://[::1]:5/cb", True),
    ("cursor://anysphere.cursor-mcp/oauth/callback", True),
    ("http://evil.example/cb", False), ("javascript:alert(1)", False), ("data:text/html,x", False),
    ("https://u:p@a.example/", False), ("https://a.example/#x", False), ("nonsense", False), (5, False),
])
def test_registration_checks_callbacks(haraj, redirect, allowed):
    async def scenario():
        async with running() as base, httpx.AsyncClient(base_url=base) as http:
            return await http.post("/oauth/register", json={"redirect_uris": [redirect]})

    assert asyncio.run(scenario()).status_code == (201 if allowed else 400)


def test_metadata(haraj):
    async def scenario():
        async with running() as base, httpx.AsyncClient(base_url=base) as http:
            big = await http.post("/oauth/register", content=b"[" * 20_000)
            return base, big, [(await http.get(f"/.well-known/{p}")).json() for p in (
                "oauth-protected-resource/mcp", "oauth-protected-resource",
                "oauth-authorization-server", "openid-configuration")]

    base, big, (resource, resource2, server, server2) = asyncio.run(scenario())
    assert resource == resource2 and server == server2 and big.status_code == 400
    assert resource["resource"] == f"{base}/mcp" and resource["authorization_servers"] == [base]
    assert server["issuer"] == base and server["code_challenge_methods_supported"] == ["S256"]


def test_unsafe_configuration_does_not_start(monkeypatch):
    for token in ("", "short", "with a space in the middle of the token"):
        monkeypatch.setenv("HARAJ_MCP_TOKEN", token)
        with pytest.raises(ConfigError, match="HARAJ_MCP_TOKEN"):
            HTTPConfig.from_env()
    monkeypatch.setenv("HARAJ_MCP_TOKEN", TOKEN)
    assert HTTPConfig.from_env().public_url is None
    for url in ("http://haraj.example", "haraj.example", "https://haraj.example/other"):
        monkeypatch.setenv("HARAJ_MCP_PUBLIC_URL", url)
        with pytest.raises(ConfigError, match="HARAJ_MCP_PUBLIC_URL"):
            HTTPConfig.from_env()
    for url in ("https://haraj.example", "https://haraj.example/", "https://haraj.example/mcp"):
        monkeypatch.setenv("HARAJ_MCP_PUBLIC_URL", url)
        assert HTTPConfig.from_env().public_url == "https://haraj.example"
    monkeypatch.setenv("HARAJ_MCP_NO_AUTH", "1")
    assert HTTPConfig.from_env().token is None
    monkeypatch.setenv("HARAJ_MCP_HOST", "0.0.0.0")
    with pytest.raises(ConfigError, match="loopback"):
        HTTPConfig.from_env()


def test_open_local_server_checks_host_and_origin(haraj):
    async def scenario():
        app = create_app(HTTPConfig("127.0.0.1", 8123, None))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as http:
                return [(await http.post(
                    "http://127.0.0.1:8123/mcp", json=call(),
                    headers={"Accept": "application/json", **headers})).status_code
                    for headers in ({}, {"Host": "evil.example"}, {"Origin": "https://evil.example"})]

    assert asyncio.run(scenario()) == [200, 421, 403]


def test_read_only_mode_hides_every_write():
    from haraj_mcp.server import build_server

    tools = asyncio.run(build_server(["all"], read_only=True).list_tools())
    assert tools and all(t.annotations.readOnlyHint for t in tools)
