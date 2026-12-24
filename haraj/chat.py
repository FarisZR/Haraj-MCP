"""Client for Haraj private messages (a REST API, separate from GraphQL).

Paths and bodies were read from both the web client and the Android app.
None of it has been exercised against a live account; see docs/HARAJ_API.md.
"""

from __future__ import annotations

from typing import Any, Optional
from urllib.parse import quote

import httpx

from haraj.auth import HarajAuth
from haraj.constants import CHAT_API_BASE, GRAPHQL_ORIGIN, GRAPHQL_REFERER, USER_AGENT
from haraj.errors import HarajAuthError, HarajError, HarajOutcomeUnknown

_ERRORS = {
    "ERR_BLOCKED": "One of the two accounts has blocked the other.",
    "ERR_NOT_PEER": "This account is not part of that conversation.",
    "ERR_UNSUPPORTED_TYPE": "Haraj does not support this message type.",
}


class HarajChat:
    def __init__(
        self,
        auth: HarajAuth,
        user_id: int,
        *,
        timeout: float = 30.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._auth = auth
        self._user = f"users/{int(user_id)}"
        self._client = httpx.AsyncClient(
            base_url=CHAT_API_BASE,
            timeout=timeout,
            transport=transport,
            headers={
                "Accept": "application/json",
                "Authorization": auth.authorization_header(),
                "Origin": GRAPHQL_ORIGIN,
                "Referer": GRAPHQL_REFERER,
                "User-Agent": USER_AGENT,
            },
        )

    async def __aenter__(self) -> "HarajChat":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    async def _call(self, method: str, path: str, **kwargs: Any) -> dict:
        """One request, never retried."""
        write = method != "GET"
        try:
            resp = await self._client.request(method, path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise HarajError("Could not connect to Haraj messages. Nothing was sent.") from exc
        except httpx.HTTPError as exc:
            if write:
                raise HarajOutcomeUnknown("Haraj messages did not answer.") from exc
            raise HarajError("Haraj messages did not answer.") from exc
        try:
            body = resp.json() if resp.content.strip() else {}
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        code = str(body.get("err") or "")
        if resp.status_code in (401, 403) and code not in _ERRORS or code == "ERR_INVALID_ACCESS_TOKEN":
            raise HarajAuthError("Haraj messages rejected the account token. It may be expired.")
        if write and resp.status_code >= 500:
            raise HarajOutcomeUnknown(f"Haraj messages answered with HTTP {resp.status_code}.")
        if not resp.is_success or code:
            detail = _ERRORS.get(code) or code or f"HTTP {resp.status_code}"
            raise HarajError(f"Haraj messages refused the request: {detail}")
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def _topic(self, topic_id: str) -> str:
        return f"{self._user}/topics/{quote(topic_id, safe='')}"

    async def topics(self, cursor: Optional[str] = None) -> dict:
        params = {"last_key": cursor} if cursor else {}
        return await self._call("GET", f"{self._user}/topics", params=params)

    async def messages(
        self, topic_id: str, *, limit: int = 20, cursor: Optional[str] = None
    ) -> dict:
        params: dict[str, Any] = {"limit": limit}
        if cursor:
            params["last_key"] = cursor
        return await self._call("GET", f"{self._topic(topic_id)}/messages", params=params)

    async def open_topic(self, with_user_id: int) -> dict:
        """Get or create the one-to-one conversation with a user."""
        return await self._call(
            "POST", f"{self._user}/topics", json={"type": "p2p", "with_id": with_user_id}
        )

    async def send_text(self, topic_id: str, text: str) -> dict:
        # The web client sends an empty session id until its websocket opens.
        data = await self._call("POST", f"{self._topic(topic_id)}/messages", json={
            "content": {"type": "text/plain", "payload": {"text": text}},
            "session_id": "",
        })
        if not data.get("message") or not isinstance(data["message"], dict):
            raise HarajOutcomeUnknown("Haraj's answer does not show the sent message.")
        return data

    async def mark_read(self, topic_id: str, last_seq_id: int) -> None:
        await self._call(
            "PUT", f"{self._topic(topic_id)}/messages", json={"last_read": last_seq_id}
        )
