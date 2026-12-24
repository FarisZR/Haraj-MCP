"""Shared fakes. No test may reach the real Haraj: anything that is not
loopback or an explicit fake raises."""

from __future__ import annotations

import base64
import functools
import json
import time
from typing import Any, Callable

import httpx
import pytest

ME, OTHER = 1001, 2002
EXPIRES = int(time.time()) + 9 * 86400  # one value, so equal claims make equal tokens


def make_jwt(**claims: Any) -> str:
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    claims = {"id": ME, "exp": EXPIRES, **claims}
    return f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part(claims)}.c2ln"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    import os

    for name in list(os.environ):
        if name.startswith(("HARAJ_", "LAST_REQUEST_ID")):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").touch()  # found first, so a developer's real one is never read
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    real = httpx.AsyncHTTPTransport.handle_async_request

    async def guarded(self, request):
        if request.url.host not in ("127.0.0.1", "localhost"):
            raise AssertionError(f"test tried to reach {request.url.host}")
        return await real(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded)


def raw_post(post_id: int = 555, author: int = ME, **over: Any) -> dict:
    return {
        "id": post_id, "title": "شاشة للبيع", "postDate": 1, "updateDate": 2,
        "authorUsername": "seller", "authorId": author, "URL": f"11{post_id}/x/",
        "bodyTEXT": "شاشة نظيفة جدا للبيع", "tags": ["حراج الأجهزة"], "geoCity": "الرياض",
        "imagesList": ["https://cdn.haraj.com.sa/a.jpg"], "status": True,
        "price": {"formattedPrice": "650", "inputPrice": "650"}, **over,
    }


class FakeHaraj:
    """Answers GraphQL and chat calls and records every request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.answers: dict[str, Any] = {
            "userRoles": {"canPost": True, "canNotPostReason": None},
            "validatePost": {"status": True, "notValidReason": None},
            "submitPost": {"postId": 777, "notValidReason": None},
            "editPost": {"status": True, "notValidReason": None, "notValidReasonCode": None},
            "deletePost": {"status": True, "notValidReason": None},
            "updatePost": {"status": True, "notValidReason": None, "notValidReasonCode": None},
            "user": {"id": ME, "username": "seller"},
            "posts": {"items": [raw_post()], "pageInfo": {"hasNextPage": False}},
            "ListCities": [{"id": 21, "name": "الرياض", "enName": "Riyadh", "lat": 24.7, "lon": 46.6}],
            "ListNeighborhoods": [{"id": 26, "name": "الورود", "enName": "", "lat": 24.72, "lon": 46.67}],
            "tagSuggest": {"model": 2015, "tags": [{"id": 5, "name": "تويوتا"}]},
        }
        self.chat: dict[tuple[str, str], Any] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        if request.url.host == "api-chat.haraj.com.sa":
            key = (request.method, request.url.path.removeprefix("/chat/"))
            self.calls.append((" ".join(key), body))
            answer = self.chat.get(key, httpx.Response(404, json={"err": "ERR_NOT_PEER"}))
        else:
            assert request.url.host == "graphql.haraj.com.sa", request.url
            name = request.url.params["queryName"]
            self.calls.append((name, body["variables"]))
            answer = self.answers[name]
            if not isinstance(answer, (Exception, httpx.Response)) and not callable(answer):
                answer = httpx.Response(200, json={"data": {name: answer}})
        if callable(answer):
            answer = answer(request)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json={"data": answer})

    def sent(self, name: str) -> list[dict]:
        return [variables for called, variables in self.calls if called == name]


@pytest.fixture
def haraj(monkeypatch) -> FakeHaraj:
    from haraj.chat import HarajChat
    from haraj.client import HarajClient
    from haraj_mcp import auth, seller, sign_in, tools, watch

    fake = FakeHaraj()
    transport = httpx.MockTransport(fake)
    client: Callable = functools.partial(HarajClient, transport=transport)
    for module in (seller, tools, auth, sign_in, watch):
        monkeypatch.setattr(module, "HarajClient", client)
    for module in (seller, watch):
        monkeypatch.setattr(module, "HarajChat", functools.partial(HarajChat, transport=transport))
    monkeypatch.setenv("HARAJ_JWT", make_jwt())
    seller._usernames.clear()
    auth._renew_failed.clear()
    return fake
