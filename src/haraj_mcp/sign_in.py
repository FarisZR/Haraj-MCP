"""Signing in to the Haraj account.

Two ways, both ending in the same session file:

  haraj-mcp login      asks in the terminal
  /connect/<token>     a page on the HTTP server, opened from a one-time link
                       that check_auth hands out

Both send the password or SMS code to Haraj's own sign-in and keep only the
tokens that come back. Neither ever goes through the AI client.
"""

from __future__ import annotations

import asyncio
import base64
import getpass
import hashlib
import html
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from haraj.auth import AuthError, HarajAuth
from haraj.client import HarajClient
from haraj.errors import HarajAuthError, HarajError
from haraj_mcp.auth import (
    check_writable, load_credentials, save_session, session_tokens, user_id,
)

log = logging.getLogger("haraj_mcp.sign_in")

LINK_SECONDS = 15 * 60
MAX_ATTEMPTS = 5
MAX_CODES = 3
CODE_WAIT_SECONDS = 90  # what the site makes people wait
MAX_FORM_BYTES = 8 * 1024


async def sign_in(
    username: str, secret: str, env_path: Path | str | None = None, *, same_account: bool = False
) -> str:
    """Sign in with a password or SMS code, save the session, return the username."""
    creds = load_credentials(env_path)
    check_writable(creds.session_file)
    try:
        async with HarajClient(HarajAuth(jwt="")) as client:
            result = await client.login(username.strip(), secret)
    except HarajAuthError as exc:
        raise HarajError("Haraj refused the sign-in.") from exc
    except HarajError as exc:
        raise type(exc)(str(exc).replace(secret, "***")) from None
    access = result.get("accessToken")
    if not access:
        raise HarajError(str(result.get("message") or "Haraj refused the sign-in."))
    account = user_id(HarajAuth(jwt=access))
    current, _ = session_tokens(creds)
    if same_account and current and user_id(HarajAuth(jwt=current)) != account:
        raise HarajError(
            "This server is set up for a different Haraj account. To switch accounts, run "
            "`haraj-mcp login` on the server."
        )
    name = str(result.get("username") or username.strip())
    save_session(creds, access, result.get("refreshToken") or "", name)
    log.info("Signed in to Haraj")
    return name


async def send_code(username: str) -> None:
    async with HarajClient(HarajAuth(jwt="")) as client:
        result = await client.send_sms_code(username.strip())
    if not result.get("status"):
        raise HarajError(str(result.get("notValidReason") or "Haraj did not send a code."))


# ------------------------------------------------------------------ terminal

def login_command(env_path: Path | str | None = None) -> int:
    print("Sign in to Haraj. This goes straight to Haraj; your password is not saved.")
    try:
        username = input("Username or mobile number: ").strip()
        secret = getpass.getpass("Password (leave empty to get a code by SMS): ")
        if not secret:
            asyncio.run(send_code(username))
            secret = input("Code from the SMS: ").strip()
        name = asyncio.run(sign_in(username, secret, env_path))
    except (HarajError, AuthError) as exc:
        print(f"Not signed in: {exc}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 1
    print(f"Signed in as {name}. The session is saved in {load_credentials(env_path).session_file}")
    return 0


# ------------------------------------------------------------------ web page

@dataclass
class _Link:
    expires: float
    attempts: int = 0
    codes: int = 0
    username: str = ""  # set once a code was sent
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_CSS = """
:root{color-scheme:light dark}
body{font:16px/1.5 system-ui,sans-serif;max-width:24rem;margin:12vh auto;padding:0 1.25rem}
h1{font-size:1.4rem;margin:0 0 .5rem}
label{display:block;margin:1rem 0 .25rem}
input{font:inherit;width:100%;box-sizing:border-box;padding:.6rem;border:1px solid #888;border-radius:.4rem}
button{font:inherit;width:100%;margin-top:1rem;padding:.65rem;border-radius:.4rem;cursor:pointer;
border:1px solid #1a6b3c;background:#1a6b3c;color:#fff}
button.other{background:none;color:inherit;border-color:#888}
.error{color:#c0271d;font-weight:600}
small{display:block;margin-top:1.5rem;opacity:.8}
@media (prefers-color-scheme:dark){.error{color:#ff8a80}}
"""
_CSS_HASH = base64.b64encode(hashlib.sha256(_CSS.encode()).digest()).decode()
_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex",
}


def page(title: str, body: str, status: int = 200, form_action: str = "") -> Response:
    policy = (
        f"default-src 'none'; style-src 'sha256-{_CSS_HASH}'; frame-ancestors 'none'; "
        f"base-uri 'none'; form-action 'self' {form_action}".rstrip()
    )
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(title)}</title><style>{_CSS}</style>{body}</html>",
        status_code=status, headers={**_HEADERS, "Content-Security-Policy": policy},
    )


def _page(body: str, status: int = 200) -> Response:
    return page("Sign in to Haraj", body, status)


async def read_limited(request: Request, limit: int) -> bytes | None:
    """The request body, or None if it is longer than `limit`."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return body


class SignInPages:
    """Serves the page behind the one-time links. One process, so in memory."""

    def __init__(self, base_url: str, env_path: Path | str | None = None) -> None:
        self._base = base_url.rstrip("/")
        self._env_path = env_path
        self._links: dict[str, _Link] = {}
        self._last_code = float("-inf")

    def new_link(self) -> str:
        now = time.monotonic()
        self._links = {k: v for k, v in self._links.items() if v.expires > now}
        while len(self._links) >= 20:
            self._links.pop(next(iter(self._links)))
        token = secrets.token_urlsafe(32)
        self._links[token] = _Link(now + LINK_SECONDS)
        return f"{self._base}/connect/{token}"

    async def handle(self, request: Request) -> Response:
        token = request.path_params["token"]
        link = self._live(token)
        if link and request.method != "POST":
            return self._form(link)
        body = await read_limited(request, MAX_FORM_BYTES) if link else b""
        if link and body is None:
            return self._form(link, "That was too long.")
        if link:
            async with link.lock:  # one try at a time, and only while the link still counts
                if self._live(token):
                    return await self._submit(token, link, body or b"")
        return _page(
            "<h1>This link has expired</h1><p>Ask your assistant to check the Haraj "
            "sign-in again to get a new one.</p>", 404)

    def _live(self, token: str) -> _Link | None:
        link = self._links.get(token)
        return link if link and link.expires > time.monotonic() else None

    async def _submit(self, token: str, link: _Link, body: bytes) -> Response:
        fields = parse_qs(body.decode("utf-8", "replace"))
        username = fields.get("username", [""])[0].strip()
        secret = fields.get("secret", [""])[0]
        action = fields.get("action", [""])[0]
        try:
            if action == "restart":
                link.username = ""
                return self._form(link)
            if action == "code":
                return await self._send_code(link, username or link.username)
            if not secret or not (link.username or username):
                return self._form(link, "Fill in both fields.")
            link.attempts += 1
            if link.attempts >= MAX_ATTEMPTS:
                self._links.pop(token, None)  # this try still counts, but it is the last
            name = await sign_in(
                link.username or username, secret.strip() if link.username else secret,
                self._env_path, same_account=True,
            )
        except (HarajError, AuthError) as exc:
            return self._form(link, str(exc))
        self._links.pop(token, None)
        return _page(
            f"<h1>Signed in as {html.escape(name)}</h1>"
            "<p>You can close this page and go back to your assistant.</p>")

    async def _send_code(self, link: _Link, username: str) -> Response:
        if not username:
            return self._form(link, "Enter your username or mobile number first.")
        wait = self._last_code + CODE_WAIT_SECONDS - time.monotonic()
        if wait > 0:
            return self._form(link, f"Wait {int(wait) + 1} seconds before asking for another code.")
        if link.codes >= MAX_CODES:
            return self._form(link, "Too many codes. Get a new link from your assistant.")
        link.codes += 1
        self._last_code = time.monotonic()
        await send_code(username)
        link.username = username
        return self._form(link)

    def _form(self, link: _Link, error: str = "") -> Response:
        problem = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
        if link.username:
            return _page(
                f"<h1>Enter the code</h1><p>Haraj sent an SMS to the phone of "
                f"<b>{html.escape(link.username)}</b>.</p>{problem}"
                '<form method="post"><label for="s">Code</label>'
                '<input id="s" name="secret" inputmode="numeric" autocomplete="one-time-code" '
                'maxlength="8" required autofocus>'
                '<button name="action" value="login">Sign in</button></form>'
                '<form method="post"><button class="other" name="action" value="code">Send another '
                'code</button><button class="other" name="action" value="restart">Start over'
                "</button></form>")
        return _page(
            "<h1>Sign in to Haraj</h1><p>This connects your Haraj account to your own server.</p>"
            f'{problem}<form method="post">'
            '<label for="u">Username or mobile number</label>'
            '<input id="u" name="username" autocomplete="username" required autofocus>'
            '<label for="s">Password</label>'
            '<input id="s" name="secret" type="password" autocomplete="current-password">'
            '<button name="action" value="login">Sign in</button>'
            '<button class="other" name="action" value="code">Text me a code instead</button></form>'
            "<small>Your password goes to Haraj and is not saved here. The SMS code is the one "
            "Haraj sends for a forgotten password.</small>")
