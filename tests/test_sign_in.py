"""Signing in to Haraj from the terminal and from the one-time page."""

from __future__ import annotations

import asyncio
import json
import re
import stat

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from conftest import make_jwt
from haraj_mcp import auth, sign_in, tools
from haraj_mcp.http_app import HTTPConfig, create_app


@pytest.fixture
def signed_out(haraj, monkeypatch):
    monkeypatch.delenv("HARAJ_JWT")

    def login(request):
        assert "authorization" not in request.headers
        given = json.loads(request.content)["variables"]
        good = given["password"] in ("right horse", "4321")
        answer = {"accessToken": make_jwt() if good else None, "refreshToken": "r1",
                  "username": "seller", "status": 200 if good else 400,
                  "message": None if good else "كلمة المرور خاطئة"}
        return httpx.Response(200, json={"data": {"login": answer}})

    haraj.answers["login"] = login
    haraj.answers["resetPassword"] = {"status": True}
    return haraj


def answers(monkeypatch, *typed, password=""):
    replies = iter(typed)
    monkeypatch.setattr("builtins.input", lambda _prompt: next(replies))
    monkeypatch.setattr(sign_in.getpass, "getpass", lambda _prompt: password)


def test_terminal_with_password(signed_out, monkeypatch, capsys):
    out = asyncio.run(tools.check_auth())
    assert not out["ok"] and "Not signed in" in out["error"]
    answers(monkeypatch, " seller ", password="right horse")
    assert sign_in.login_command() == 0
    assert signed_out.sent("login") == [
        {"username": "seller", "password": "right horse", "oldToken": ""}]
    path = auth.load_credentials().session_file
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert "right horse" not in path.read_text() + capsys.readouterr().out
    out = asyncio.run(tools.check_auth())
    assert out["ok"] and out["username"] == "seller" and out["automatic_renewal"]


def test_terminal_with_sms_code(signed_out, monkeypatch):
    answers(monkeypatch, "0500000000", "4321")
    assert sign_in.login_command() == 0
    assert signed_out.sent("resetPassword") == [{"mobile": "0500000000"}]


def test_wrong_password_saves_nothing(signed_out, monkeypatch, capsys):
    answers(monkeypatch, "seller", password="wrong")
    assert sign_in.login_command() == 1
    assert "كلمة المرور خاطئة" in capsys.readouterr().out
    assert not auth.load_credentials().session_file.exists()


def test_error_text_never_repeats_the_password(signed_out, monkeypatch, capsys):
    signed_out.answers["login"] = httpx.Response(200, json={"errors": ["bad right horse"]})
    answers(monkeypatch, "seller", password="right horse")
    assert sign_in.login_command() == 1
    assert "right horse" not in capsys.readouterr().out


def test_signing_in_replaces_configured_tokens_until_they_change(signed_out, monkeypatch):
    monkeypatch.setenv("HARAJ_JWT", make_jwt(old=1))
    asyncio.run(sign_in.sign_in("seller", "right horse"))
    assert asyncio.run(auth.current_auth()).jwt == make_jwt()
    monkeypatch.setenv("HARAJ_JWT", make_jwt(new=1))
    assert asyncio.run(auth.current_auth()).jwt == make_jwt(new=1)


# ---- the page

def page(scenario):
    pages = sign_in.SignInPages("http://test")
    app = Starlette(routes=[Route("/connect/{token}", pages.handle, methods=["GET", "POST"])])

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as browser:
            return await scenario(pages, browser)

    return asyncio.run(run())


def test_page_with_password_works_once(signed_out):
    async def scenario(pages, browser):
        link = pages.new_link()
        opened = [await browser.get(link) for _ in range(2)]  # a link preview does not use it up
        wrong = await browser.post(link, data={
            "username": "<b>x", "secret": "wrong", "action": "login"})
        done = await browser.post(link, data={
            "username": "seller", "secret": "right horse", "action": "login"})
        return opened, wrong, done, await browser.get(link)

    opened, wrong, done, again = page(scenario)
    assert [r.status_code for r in opened] == [200, 200]
    headers = opened[0].headers
    assert "default-src 'none'" in headers["content-security-policy"]
    assert headers["cache-control"] == "no-store" and headers["referrer-policy"] == "no-referrer"
    assert "كلمة المرور خاطئة" in wrong.text and "wrong" not in wrong.text
    assert "Signed in as seller" in done.text
    assert again.status_code == 404


def test_page_with_sms_code(signed_out):
    async def scenario(pages, browser):
        link = pages.new_link()
        asked = await browser.post(link, data={"username": "<i>me", "secret": "", "action": "code"})
        soon = await browser.post(link, data={"action": "code"})
        done = await browser.post(link, data={"secret": " 4321 ", "action": "login"})
        return asked, soon, done

    asked, soon, done = page(scenario)
    assert "Enter the code" in asked.text and "&lt;i&gt;me" in asked.text
    assert re.search(r"Wait \d+ seconds", soon.text)
    assert len(signed_out.sent("resetPassword")) == 1
    assert "Signed in as seller" in done.text
    assert signed_out.sent("login")[0]["username"] == "<i>me"


def test_page_stops_guessing_and_other_accounts(signed_out):
    async def scenario(pages, browser):
        link = pages.new_link()
        wrong = {"username": "seller", "secret": "wrong", "action": "login"}
        statuses = [(await browser.post(link, data=wrong)).status_code for _ in range(6)]
        unknown = await browser.get("http://test/connect/nope")
        await sign_in.sign_in("seller", "right horse")
        signed_out.answers["login"] = {"accessToken": make_jwt(id=9999), "refreshToken": "x"}
        other = await browser.post(pages.new_link(), data={**wrong, "secret": "theirs"})
        return statuses, unknown, other

    statuses, unknown, other = page(scenario)
    assert statuses == [200] * 5 + [404] and unknown.status_code == 404
    assert "different Haraj account" in other.text
    assert asyncio.run(auth.current_auth()).jwt == make_jwt()


def test_parallel_guesses_do_not_get_extra_tries(signed_out):
    async def scenario(pages, browser):
        link = pages.new_link()
        wrong = {"username": "seller", "secret": "wrong", "action": "login"}
        return await asyncio.gather(*(browser.post(link, data=wrong) for _ in range(9)))

    answers = page(scenario)
    assert sorted(a.status_code for a in answers) == [200] * 5 + [404] * 4
    assert len(signed_out.sent("login")) == 5


def test_http_server_hands_out_the_link(signed_out):
    app = create_app(HTTPConfig("127.0.0.1", 8123, None))

    async def scenario():
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as http:
                answer = await http.post(
                    "http://127.0.0.1:8123/mcp", headers={"Accept": "application/json"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "check_auth", "arguments": {}}})
                result = json.loads(answer.json()["result"]["content"][0]["text"])
                return result, await http.get(result["sign_in_url"])

    result, opened = asyncio.run(scenario())
    assert result["ok"] is False and result["sign_in_url"].startswith("http://127.0.0.1:8123/connect/")
    assert opened.status_code == 200
