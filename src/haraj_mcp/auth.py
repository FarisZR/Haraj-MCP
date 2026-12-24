"""The Haraj account session.

Haraj has no OAuth or API keys. The server acts as one account, with the two
tokens Haraj issues at sign-in: an access token (about 10 days) and a refresh
token that renews it. sign_in.py gets them the way the website does, and they
are kept in the session file (mode 0600).

Tokens copied from a browser still work as an alternative, from the environment
or a .env file: HARAJ_JWT and, for renewal, HARAJ_REFRESH_TOKEN.

This is unrelated to the OAuth that MCP clients use to reach the HTTP
transport; see http_app.py for that.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

from haraj.auth import AuthError, HarajAuth, _decode_jwt_payload
from haraj.client import HarajClient
from haraj.errors import HarajError, HarajOutcomeUnknown

log = logging.getLogger("haraj_mcp.auth")

# Renew when less than this is left on the access token.
RENEW_BEFORE_SECONDS = 24 * 3600
# After a failed renewal, leave Haraj alone for this long.
RENEW_RETRY_SECONDS = 15 * 60
NOT_SIGNED_IN = "Not signed in to Haraj. check_auth says how to sign in."

_KEYS = ("HARAJ_JWT", "HARAJ_REFRESH_TOKEN", "LAST_REQUEST_ID", "HARAJ_SESSION_FILE")

_renew_lock = asyncio.Lock()
_renew_failed: dict[str, tuple[float, str, bool]] = {}  # refresh token -> (when, why, refused by Haraj)


@dataclass
class Credentials:
    jwt: str
    refresh_token: str
    last_request_id: str
    session_file: Path

    @property
    def seed(self) -> str:
        """Identifies the configured credentials without storing them."""
        return hashlib.sha256(f"{self.jwt}\n{self.refresh_token}".encode()).hexdigest()


def _read_settings(env_path: Path | str | None) -> dict[str, str]:
    """The .env file (explicit path, else cwd, package dir, home), then the
    process environment, which wins."""
    if env_path is None:
        candidates = [
            Path.cwd() / ".env",
            Path(__file__).resolve().parent.parent.parent / ".env",
            Path.home() / ".env",
        ]
    else:
        candidates = [Path(env_path)]
    raw: dict[str, str] = {}
    for path in candidates:
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                raw[key.strip()] = value.strip().strip('"').strip("'")
            break
    raw.update({key: os.environ[key] for key in _KEYS if os.environ.get(key)})
    return raw


def load_credentials(env_path: Path | str | None = None) -> Credentials:
    raw = _read_settings(env_path)
    jwt = raw.get("HARAJ_JWT", "").removeprefix("Bearer ").strip()
    if "....paste" in jwt:
        jwt = ""
    refresh = raw.get("HARAJ_REFRESH_TOKEN", "").strip()
    last_request_id = raw.get("LAST_REQUEST_ID", "")
    if last_request_id.startswith("0000000"):
        last_request_id = ""
    session = raw.get("HARAJ_SESSION_FILE", "")
    path = Path(session).expanduser() if session else state_dir() / "session.json"
    return Credentials(jwt, refresh, last_request_id, path)


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(base).expanduser() / "haraj-mcp"


def saved_session(creds: Credentials) -> dict:
    """The session file, if it still applies. It records which configured tokens
    were in place when it was written, so configuring new ones replaces it."""
    try:
        saved = json.loads(creds.session_file.read_text(encoding="utf-8"))
        return saved if saved.get("seed") == creds.seed and saved.get("access_token") else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError) as exc:
        raise AuthError(f"The Haraj session file is unreadable: {type(exc).__name__}") from exc


def session_tokens(creds: Credentials) -> tuple[str, str]:
    """The newest (access, refresh) pair."""
    saved = saved_session(creds)
    if saved:
        return saved["access_token"], saved.get("refresh_token") or creds.refresh_token
    return creds.jwt, creds.refresh_token


def check_writable(path: Path) -> None:
    """Called before spending a one-time token whose replacement must be kept."""
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        pass
    if not os.access(path.parent, os.W_OK):
        raise AuthError(f"Cannot write to {path.parent}, where the server keeps its state.")


def write_private_json(path: Path, value: dict) -> None:
    """Replace the file in one step, readable by its owner only."""
    check_writable(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".haraj-session-")  # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save_session(creds: Credentials, access: str, refresh: str, username: str | None) -> None:
    write_private_json(creds.session_file, {
        "seed": creds.seed, "access_token": access, "refresh_token": refresh,
        "username": username, "saved_at": int(time.time()),
    })


def seconds_left(jwt: str) -> float | None:
    """Time to expiry, 0 when there is no token, None when it has no `exp`."""
    if not jwt:
        return 0
    exp = _decode_jwt_payload(jwt).get("exp")
    return max(exp - time.time(), 0) if isinstance(exp, (int, float)) else None


def _needs_renewal(jwt: str) -> bool:
    left = seconds_left(jwt)
    return left is not None and left < RENEW_BEFORE_SECONDS


def load_auth_from_env(env_path: Path | str | None = None) -> HarajAuth:
    """The credentials as they are now, without renewing them."""
    creds = load_credentials(env_path)
    access, _ = session_tokens(creds)
    if not access:
        raise AuthError(NOT_SIGNED_IN)
    return HarajAuth(jwt=access, last_request_id=creds.last_request_id)


async def current_auth(env_path: Path | str | None = None) -> HarajAuth:
    """Credentials for a call, renewed first when they are about to expire."""
    creds = load_credentials(env_path)
    access, refresh = session_tokens(creds)
    if not access and not refresh:
        raise AuthError(NOT_SIGNED_IN)
    if refresh and _needs_renewal(access):
        async with _renew_lock:
            access, refresh = session_tokens(creds)  # another call may have renewed
            if _needs_renewal(access):
                access = await _renew(creds, access, refresh)
    if seconds_left(access) == 0:
        _, why, refused = _renew_failed.get(refresh, (0, "", True))
        if not refused:  # not signed out, so do not say so
            raise HarajError(f"The Haraj session could not be renewed yet: {why}")
        raise AuthError(
            "The Haraj session has ended. check_auth says how to sign in again."
            + (f" Renewal failed: {why}" if why else "")
        )
    return HarajAuth(jwt=access, last_request_id=creds.last_request_id)


async def _renew(creds: Credentials, access: str, refresh: str) -> str:
    failed_at = _renew_failed.get(refresh, (0.0,))[0]
    if time.time() - failed_at < RENEW_RETRY_SECONDS:
        return access
    try:
        check_writable(creds.session_file)
    except AuthError as exc:
        if seconds_left(access) == 0:
            raise
        log.warning("The Haraj session cannot be renewed: %s", exc)
        return access
    try:
        async with HarajClient(HarajAuth(jwt=access)) as client:
            result = await client.refresh_access_token(refresh)
        new_access = result.get("accessToken")
        if not new_access:
            raise HarajError(str(result.get("message") or "Haraj did not return a new token"))
        _decode_jwt_payload(new_access)
    except (HarajError, AuthError) as exc:
        newer, _ = session_tokens(creds)
        if newer != access:
            return newer  # another process sharing the session file got there first
        no_answer = isinstance(exc, HarajOutcomeUnknown) or isinstance(exc.__cause__, httpx.HTTPError)
        _renew_failed[refresh] = (time.time(), str(exc)[:200], not no_answer)
        log.warning("Haraj session renewal failed: %s", str(exc)[:200])
        return access
    newer = session_tokens(creds)
    if newer != (access, refresh):
        return newer[0]  # someone signed in meanwhile, maybe to another account
    username = saved_session(creds).get("username")
    save_session(creds, new_access, result.get("refreshToken") or refresh, username)
    _renew_failed.pop(refresh, None)
    log.info("Haraj session renewed")
    return new_access


def user_id(auth: HarajAuth) -> int:
    """The account's numeric id, which Haraj puts in the token's `id` claim."""
    try:
        return int(_decode_jwt_payload(auth.jwt)["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthError("The Haraj token does not say which account it belongs to.") from exc


def jwt_status(jwt: str) -> dict:
    """Return a small dict describing the JWT for `check_auth` tool."""
    try:
        payload = _decode_jwt_payload(jwt)
    except AuthError as exc:
        return {"ok": False, "error": str(exc)}

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        return {"ok": True, "warning": "no exp claim"}

    now = time.time()
    if exp < now:
        return {
            "ok": False,
            "expired_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(exp)),
            "error": "The Haraj session has expired.",
        }

    return {
        "ok": True,
        "expires_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(exp)),
        "seconds_remaining": int(exp - now),
        "user_id": payload.get("id"),
        "tc": payload.get("tc"),
    }
