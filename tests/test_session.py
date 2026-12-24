"""Credential loading and Haraj session renewal."""

from __future__ import annotations

import asyncio
import json
import stat
import time

import httpx
import pytest

from conftest import ME, make_jwt
from haraj.auth import AuthError, HarajAuth
from haraj.client import HarajClient
from haraj.errors import HarajError, HarajOutcomeUnknown
from haraj_mcp import auth, tools

SOON = int(time.time()) + 3600


@pytest.fixture
def renewable(haraj, monkeypatch, tmp_path):
    session = tmp_path / "session.json"
    monkeypatch.setenv("HARAJ_JWT", make_jwt(exp=SOON))
    monkeypatch.setenv("HARAJ_REFRESH_TOKEN", "refresh-1")
    monkeypatch.setenv("HARAJ_SESSION_FILE", str(session))
    haraj.answers["refreshAccessToken"] = {
        "accessToken": make_jwt(n=2), "refreshToken": "refresh-2", "status": True}
    return haraj, session


def test_only_the_access_token_is_needed(monkeypatch):
    monkeypatch.setenv("HARAJ_JWT", "Bearer " + make_jwt())
    loaded = auth.load_auth_from_env()
    assert loaded.jwt == make_jwt() and loaded.last_request_id == ""
    assert auth.user_id(loaded) == ME


def test_env_file_still_works(tmp_path):
    (tmp_path / "x.env").write_text(f"HARAJ_JWT={make_jwt()}\nLAST_REQUEST_ID=1:2:3\n")
    assert auth.load_auth_from_env(tmp_path / "x.env").last_request_id == "1:2:3"


def test_fresh_token_is_not_renewed(renewable, monkeypatch):
    haraj, _ = renewable
    monkeypatch.setenv("HARAJ_JWT", make_jwt())
    asyncio.run(auth.current_auth())
    assert not haraj.sent("refreshAccessToken")


def test_renewal_is_saved_privately_and_shared(renewable):
    haraj, session = renewable

    async def many():
        return await asyncio.gather(*(auth.current_auth() for _ in range(5)))

    results = asyncio.run(many())
    assert {r.jwt for r in results} == {make_jwt(n=2)}
    assert haraj.sent("refreshAccessToken") == [{"refreshToken": "refresh-1"}]
    assert stat.S_IMODE(session.stat().st_mode) == 0o600
    assert json.loads(session.read_text())["refresh_token"] == "refresh-2"


def test_new_configured_tokens_replace_a_saved_session(renewable, monkeypatch):
    asyncio.run(auth.current_auth())
    newer = make_jwt(n=3)
    monkeypatch.setenv("HARAJ_JWT", newer)
    assert asyncio.run(auth.current_auth()).jwt == newer


def test_refresh_token_alone_is_enough(renewable, monkeypatch):
    haraj, _ = renewable
    monkeypatch.delenv("HARAJ_JWT")
    answer = haraj.answers["refreshAccessToken"]

    def check(request):
        assert "authorization" not in request.headers  # "Bearer " is not valid HTTP
        return httpx.Response(200, json={"data": {"refreshAccessToken": answer}})

    haraj.answers["refreshAccessToken"] = check
    assert asyncio.run(auth.current_auth()).jwt == make_jwt(n=2)


def test_unreturned_refresh_token_is_kept(renewable):
    haraj, session = renewable
    haraj.answers["refreshAccessToken"] = {"accessToken": make_jwt(n=2), "refreshToken": None}
    asyncio.run(auth.current_auth())
    assert json.loads(session.read_text())["refresh_token"] == "refresh-1"


def test_failed_renewal_keeps_a_valid_token_and_backs_off(renewable):
    haraj, _ = renewable
    haraj.answers["refreshAccessToken"] = httpx.ReadTimeout("late")
    for _ in range(3):
        assert asyncio.run(auth.current_auth()).jwt == make_jwt(exp=SOON)
    assert len(haraj.sent("refreshAccessToken")) == 1


def test_expired_and_unrenewable(renewable, monkeypatch):
    haraj, _ = renewable
    monkeypatch.setenv("HARAJ_JWT", make_jwt(exp=1))
    haraj.answers["refreshAccessToken"] = {"accessToken": None, "message": "انتهت"}
    with pytest.raises(AuthError, match="انتهت"):
        asyncio.run(auth.current_auth())


def test_unwritable_place_does_not_spend_the_refresh_token(renewable, monkeypatch):
    haraj, _ = renewable
    monkeypatch.setenv("HARAJ_SESSION_FILE", "/proc/haraj/session.json")
    assert asyncio.run(auth.current_auth()).jwt == make_jwt(exp=SOON)  # still good for a while
    monkeypatch.setenv("HARAJ_JWT", make_jwt(exp=1))
    with pytest.raises(AuthError, match="Cannot write"):
        asyncio.run(auth.current_auth())
    assert not haraj.sent("refreshAccessToken")


def test_expired_while_haraj_is_unreachable_is_not_a_sign_out(renewable, monkeypatch):
    haraj, _ = renewable
    monkeypatch.setenv("HARAJ_JWT", make_jwt(exp=1))
    for failure in (httpx.ConnectError("down"), httpx.Response(502)):
        auth._renew_failed.clear()
        haraj.answers["refreshAccessToken"] = failure
        with pytest.raises(HarajError, match="could not be renewed yet"):
            asyncio.run(auth.current_auth())


def test_signing_in_during_a_renewal_wins(renewable):
    haraj, session = renewable
    creds = auth.load_credentials()

    def slow(_request):
        auth.save_session(creds, make_jwt(id=7), "refresh-7", "other")  # haraj-mcp login
        return httpx.Response(200, json={"data": {"refreshAccessToken": {
            "accessToken": make_jwt(n=2), "refreshToken": "refresh-2"}}})

    haraj.answers["refreshAccessToken"] = slow
    assert auth.user_id(asyncio.run(auth.current_auth())) == 7
    assert json.loads(session.read_text())["refresh_token"] == "refresh-7"


def test_another_process_renewed_first(renewable):
    """The refresh was refused because it was just used; take what it produced."""
    haraj, _ = renewable
    creds = auth.load_credentials()

    def refused(_request):
        auth.save_session(creds, make_jwt(n=9), "refresh-9", None)
        return httpx.Response(200, json={"data": {"refreshAccessToken": {"message": "used"}}})

    haraj.answers["refreshAccessToken"] = refused
    assert asyncio.run(auth.current_auth()).jwt == make_jwt(n=9)


def test_check_auth_never_shows_tokens(renewable):
    out = asyncio.run(tools.check_auth())
    assert out["ok"] and out["automatic_renewal"] is True
    assert "refresh-1" not in str(out) and make_jwt(exp=SOON) not in str(out)


# ---- client transport rules

def client(handler) -> HarajClient:
    return HarajClient(HarajAuth("a.b.c"), transport=httpx.MockTransport(handler))


def test_reads_retry_and_writes_do_not(monkeypatch):
    calls = []

    async def no_wait(*_args, **_kwargs):
        return None

    monkeypatch.setattr(HarajClient, "_sleep_backoff", no_wait)

    def handler(request):
        calls.append(request)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": {"userRoles": {"canPost": True}}},
                              headers={"requestId": f"id-{len(calls)}"})

    async def read():
        async with client(handler) as c:
            await c.user_roles()
            await c.user_roles()

    asyncio.run(read())
    assert len(calls) == 4
    assert calls[-1].headers["lastRequestId"] == "id-3"  # chained like the site

    calls.clear()

    async def write():
        async with client(handler) as c:
            await c.follow_user("x")

    with pytest.raises(HarajOutcomeUnknown):
        asyncio.run(write())
    assert len(calls) == 1


def test_refused_connection_means_nothing_happened():
    def handler(_request):
        raise httpx.ConnectError("no")

    async def write():
        async with client(handler) as c:
            await c.bump_post(1)

    with pytest.raises(HarajError, match="Nothing was changed") as info:
        asyncio.run(write())
    assert not isinstance(info.value, HarajOutcomeUnknown)


def test_empty_200_is_an_error():
    async def read():
        async with client(lambda _r: httpx.Response(200)) as c:
            await c.user_roles()

    with pytest.raises(HarajError, match="empty answer"):
        asyncio.run(read())
