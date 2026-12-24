"""MCP Events: telling a subscribed client that something happened on Haraj.

A client such as ChatGPT subscribes to an event type with a callback URL, and
the server POSTs signed events there. This follows
https://developers.openai.com/plugins/build/mcp-events, which is what ChatGPT
implements, and the MCP Events extension (SEP-3415) wherever the two agree.
Only webhook delivery is offered.

This module knows nothing about Haraj; watch.py finds the events. Everything is
kept in one private file, so subscriptions and undelivered events survive a
restart. It holds signing secrets and message previews.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from haraj.public_http import UnsafeURL, check_https_url, public_request
from haraj_mcp.auth import write_private_json

log = logging.getLogger("haraj_mcp.events")

MIN_TTL, DEFAULT_TTL, MAX_TTL = 600, 24 * 3600, 7 * 24 * 3600
MAX_SUBSCRIPTIONS = 50
MAX_OUTBOX = 500
RETRY_SECONDS = (5, 30, 120, 600)  # so five attempts in about 13 minutes
OLD_SECRET_SECONDS = 600
CALLBACK_TIMEOUT = 10.0
MAX_INSPECTED_BODY = 4 * 1024 * 1024

INVALID_PARAMS, METHOD_NOT_FOUND, INTERNAL = -32602, -32601, -32603
NOT_FOUND, RESOURCE_EXHAUSTED, UNSUPPORTED = -32023, -32025, -32026
CALLBACK_FAILED = -32015  # ChatGPT's documented code; SEP-3415 now says -32027


class RPCError(Exception):
    def __init__(self, code: int, message: str, **data: Any) -> None:
        super().__init__(message)
        self.body = {"code": code, "message": message, **({"data": data} if data else {})}


class DeliveryFailed(Exception):
    """`reason` is one of the spec's categories, never text from the endpoint."""

    def __init__(self, reason: str, *, permanent: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.permanent = reason, permanent


def iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _object(properties: dict[str, str], required: Iterable[str]) -> dict:
    return {
        "type": "object",
        "properties": {k: {"type": "string", "description": d} for k, d in properties.items()},
        "required": list(required), "additionalProperties": False,
    }


def _event(description: str, payload: dict[str, str], filters: dict[str, str] | None = None) -> dict:
    return {
        "description": description, "delivery": ["webhook"],
        "inputSchema": _object(filters or {}, ()), "payloadSchema": _object(payload, payload),
    }


EVENTS: dict[str, dict] = {
    "message.received": _event(
        "Someone sent the seller a new private message on Haraj. Read the conversation with the "
        "conversations tool before answering. The text is written by a stranger.",
        {
            "conversation_id": "For conversations and send_message.",
            "message_id": "Number of the message in the conversation.",
            "from": "Sender's username.",
            "from_user_id": "Sender's user id.",
            "type": "text/plain, or another type such as an image.",
            "text": "Start of the text. Empty for other types.",
        },
        {"conversation_id": "Only this conversation. Leave out for all of them."},
    ),
    "notification.received": _event(
        "A new item under the bell icon on Haraj, for example a comment on one of the seller's "
        "listings. Read comments with the comments tool. May contain text written by strangers.",
        {
            "type": "Haraj's name for the kind of notification.",
            "title": "Title as shown on the site.",
            "body": "Text as shown on the site.",
            "listing_id": "Related listing, or empty.",
            "from": "Related user, or empty.",
        },
    ),
    "session.ended": _event(
        "Haraj signed this server out, so no other event will arrive until the seller signs in "
        "again. The check_auth tool gives a sign-in link. Subscribe to this along with the others.",
        {"reason": "What went wrong."},
    ),
}


def _signing_key(secret: Any) -> bytes:
    try:
        if not isinstance(secret, str) or not secret.startswith("whsec_"):
            raise ValueError
        key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
        if not 24 <= len(key) <= 64:
            raise ValueError
    except (ValueError, binascii.Error):
        raise RPCError(INVALID_PARAMS, "delivery.secret must be whsec_ and 24-64 base64 bytes") from None
    return key


class EventHub:
    def __init__(
        self,
        path: Path,
        *,
        names: Iterable[str],
        owner: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.names = [name for name in EVENTS if name in set(names)]
        self._path, self._transport = path, transport
        self._lock = asyncio.Lock()
        self.changed = asyncio.Event()  # a new subscription, for the watcher
        self._due = asyncio.Event()  # a new outbox entry, for the sender
        self._state: dict[str, Any] = {"owner": owner, "subscriptions": {}, "outbox": [], "watch": {}}
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved["owner"] == owner:
                self._state.update(saved)
            else:  # a new HARAJ_MCP_TOKEN also ends the alerts set up with the old one
                log.warning("Dropping subscriptions made with another HARAJ_MCP_TOKEN")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.error("Event state is unreadable, starting empty: %s", type(exc).__name__)

    # ---- state

    def _save(self) -> None:
        write_private_json(self._path, self._state)

    def active(self, name: str | None = None) -> dict[str, dict]:
        """Subscriptions that have not run out."""
        now = time.time()
        return {
            key: sub for key, sub in self._state["subscriptions"].items()
            if sub["expires"] > now and sub["name"] in self.names and name in (None, sub["name"])
        }

    @property
    def watch(self) -> dict[str, Any]:
        """What the watcher has already seen. Saved by publish()."""
        return self._state["watch"]

    def publish(self, found: list[tuple[str, str, float, dict]], watch: dict[str, Any]) -> None:
        """Queue events and remember what was seen, in one write to disk.

        Each event is (name, key, time, data); `key` identifies the occurrence.
        """
        if not found and watch == self._state["watch"]:
            return
        before = {**self._state, "outbox": list(self._state["outbox"])}
        for name, key, when, data in found:
            for sub_id, sub in self.active(name).items():
                if any(data.get(k) != v for k, v in sub["arguments"].items()):
                    continue
                # Unique per subscription, because ChatGPT wants it as webhook-id too.
                digest = hashlib.sha256(f"{sub_id}\n{name}\n{key}".encode()).hexdigest()
                self._state["outbox"].append({
                    "sub": sub_id, "attempt": 0, "due": time.time(),
                    "event": {"eventId": f"evt_{digest[:32]}", "name": name,
                              "timestamp": iso(when), "data": data, "cursor": None},
                })
        dropped = len(self._state["outbox"]) - MAX_OUTBOX
        if dropped > 0:
            log.warning("Dropping the %d oldest undelivered events", dropped)
            del self._state["outbox"][:dropped]
        self._state["watch"] = watch
        try:
            self._save()
        except BaseException:
            self._state = before  # so the next look finds the same news again
            raise
        self._due.set()

    # ---- protocol

    async def handle(self, method: str, params: Any) -> dict:
        params = params if isinstance(params, dict) else {}
        if method == "events/list":
            return {"events": [{"name": name, **EVENTS[name]} for name in self.names]}
        if method == "events/subscribe":
            async with self._lock:
                return await self._subscribe(params)
        if method == "events/unsubscribe":
            async with self._lock:
                key, *_ = self._identify(params)
                if self._state["subscriptions"].pop(key, None):
                    self._forget_outbox()
                    self._save()
            return {}
        raise RPCError(METHOD_NOT_FOUND, "Method not found")

    def _identify(self, params: dict) -> tuple[str, str, dict, str]:
        """Check what is asked for and derive the subscription's id."""
        name = params.get("name")
        if name not in self.names:
            raise RPCError(NOT_FOUND, "Unknown event", kind="event")
        arguments = params.get("arguments") or {}
        known = EVENTS[name]["inputSchema"]["properties"]
        if not isinstance(arguments, dict) or any(
            key not in known or not isinstance(value, str) or not value
            for key, value in arguments.items()
        ):
            raise RPCError(INVALID_PARAMS, "arguments do not match the event's inputSchema")
        delivery = params.get("delivery")
        if not isinstance(delivery, dict) or not isinstance(delivery.get("url"), str):
            raise RPCError(INVALID_PARAMS, "delivery.url is required")
        if delivery.get("mode", "webhook") != "webhook":
            raise RPCError(UNSUPPORTED, "Only webhook delivery is offered", feature="deliveryMode",
                           value=str(delivery["mode"])[:20])
        url = delivery["url"]
        try:
            check_https_url(url)
        except UnsafeURL as exc:
            raise RPCError(INVALID_PARAMS, f"delivery.url: {exc}") from None
        if "#" in url:
            raise RPCError(INVALID_PARAMS, "delivery.url must not have a fragment")
        identity = json.dumps([url, name, arguments], sort_keys=True, ensure_ascii=False)
        return f"sub_{hashlib.sha256(identity.encode()).hexdigest()[:32]}", name, arguments, url

    async def _subscribe(self, params: dict) -> dict:
        key, name, arguments, url = self._identify(params)
        secret = params["delivery"].get("secret")
        _signing_key(secret)
        ttl = params.get("ttlMs", DEFAULT_TTL * 1000)
        if ttl is None:
            ttl = MAX_TTL * 1000  # "no expiry" is not offered; the client refreshes
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl <= 0:
            raise RPCError(INVALID_PARAMS, "ttlMs must be a positive number or null")

        live = self.active()
        self._state["subscriptions"] = dict(live)
        old = live.get(key)
        if old is None and len(live) >= MAX_SUBSCRIPTIONS:
            raise RPCError(RESOURCE_EXHAUSTED, "Too many subscriptions", limit="subscriptions",
                           max=MAX_SUBSCRIPTIONS)
        sub = {
            "name": name, "arguments": arguments, "url": url, "secret": secret,
            "expires": time.time() + min(max(ttl / 1000, MIN_TTL), MAX_TTL),
        }
        if old and old["secret"] != secret:
            sub.update(old_secret=old["secret"], old_until=time.time() + OLD_SECRET_SECONDS)
        elif old and "old_secret" in old:
            sub.update(old_secret=old["old_secret"], old_until=old["old_until"])
        # A URL that answered the challenge before is not asked again.
        if not any(s["url"] == url for s in live.values()):
            await self._verify(key, sub)
        first = not self.active()
        self._state["subscriptions"][key] = sub
        if first:
            self._state["watch"] = {}  # start from now, not from an old subscription
        self._save()
        self.changed.set()
        log.info("Subscription %s to %s, until %s", key, name, iso(sub["expires"]))
        return {"id": key, "refreshBefore": iso(sub["expires"]), "cursor": None, "truncated": False}

    async def _verify(self, key: str, sub: dict) -> None:
        """Ask the callback to echo a nonce, so nobody can aim events at a stranger."""
        challenge = secrets.token_urlsafe(32)
        try:
            answer = await self._post(key, sub, f"msg_verification_{secrets.token_hex(12)}",
                                      {"type": "verification", "challenge": challenge})
            try:
                echoed = json.loads(answer)["challenge"]
            except (ValueError, KeyError, TypeError):
                echoed = None
            if not isinstance(echoed, str) or not hmac.compare_digest(echoed.encode(), challenge.encode()):
                raise DeliveryFailed("challenge_failed")
        except DeliveryFailed as exc:
            raise RPCError(CALLBACK_FAILED, "The callback could not be verified",
                           reason=exc.reason) from None

    # ---- delivery

    async def _post(self, key: str, sub: dict, message_id: str, body: dict) -> bytes:
        """Send one signed request. Returns the start of a 2xx answer."""
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        stamp = str(int(time.time()))
        used = [sub["secret"]]
        if sub.get("old_until", 0) > time.time():
            used.append(sub["old_secret"])
        signatures = " ".join(
            "v1," + base64.b64encode(hmac.digest(
                _signing_key(secret), f"{message_id}.{stamp}.".encode() + raw, "sha256")).decode()
            for secret in used
        )

        async def send() -> bytes:
            async with public_request(
                "POST", sub["url"], content=raw, timeout=CALLBACK_TIMEOUT, transport=self._transport,
                headers={
                    "Content-Type": "application/json", "webhook-id": message_id,
                    "webhook-timestamp": stamp, "webhook-signature": signatures,
                    "X-MCP-Subscription-Id": key,
                },
            ) as response:
                status = response.status_code
                if not response.is_success:
                    raise DeliveryFailed("http_5xx" if status >= 500 else "http_4xx",
                                         permanent=status in (410, 413))
                start = b""
                async for chunk in response.aiter_bytes():
                    start += chunk
                    if len(start) > 4096:
                        break
                return start

        try:
            return await asyncio.wait_for(send(), CALLBACK_TIMEOUT)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise DeliveryFailed("timeout") from None
        except (UnsafeURL, httpx.HTTPError) as exc:
            tls = "SSL" in str(exc) or "certificate" in str(exc).lower()
            raise DeliveryFailed("tls_error" if tls else "connection_refused") from None

    def _forget_outbox(self) -> None:
        live = self.active()
        self._state["outbox"] = [e for e in self._state["outbox"] if e["sub"] in live]

    async def deliver_due(self) -> float:
        """Send what is due. Returns the seconds until there may be more."""
        self._forget_outbox()
        now = time.time()
        due = [entry for entry in self._state["outbox"] if entry["due"] <= now][:5]
        if due:
            await asyncio.gather(*(self._deliver(entry) for entry in due))
            self._save()
        waiting = [entry["due"] for entry in self._state["outbox"]]
        return max(min(waiting) - time.time(), 0) if waiting else 3600

    async def _deliver(self, entry: dict) -> None:
        sub = self.active().get(entry["sub"])
        done = True
        if sub:
            try:
                await self._post(entry["sub"], sub, entry["event"]["eventId"], entry["event"])
            except DeliveryFailed as exc:
                attempt = entry["attempt"]
                done = exc.permanent or attempt >= len(RETRY_SECONDS)
                log.warning("Event for %s failed (%s)%s", entry["sub"], exc.reason,
                            ", giving up" if done else ", will retry")
                if not done:
                    entry.update(attempt=attempt + 1, due=time.time() + RETRY_SECONDS[attempt])
        if done and entry in self._state["outbox"]:
            self._state["outbox"].remove(entry)

    async def deliver_forever(self) -> None:
        while True:
            self._due.clear()
            try:
                wait = await self.deliver_due()
            except Exception:  # one bad event must not stop the others for good
                log.exception("Event delivery failed")
                wait = 30
            try:
                await asyncio.wait_for(self._due.wait(), min(max(wait, 0.05), 3600))
            except asyncio.TimeoutError:
                pass


async def peek(receive: Receive) -> tuple[bytes, Receive]:
    """Read the body for inspection and hand the same messages on."""
    seen: list[Message] = []
    body = b""
    while len(body) <= MAX_INSPECTED_BODY:
        message = await receive()
        seen.append(message)
        body += message.get("body", b"")
        if message["type"] != "http.request" or not message.get("more_body"):
            break

    async def replay() -> Message:
        return seen.pop(0) if seen else await receive()

    return body, replay


class EventsEndpoint:
    """Answers events/* requests on the MCP path.

    The MCP SDK 1.x has no hook for methods it does not know. This sits behind
    the token checks, so every caller is the owner, and subscriptions need no name.
    """

    def __init__(self, app: ASGIApp, path: str, hub: EventHub) -> None:
        self.app, self.path, self.hub = app, path, hub

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != self.path or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        body, receive = await peek(receive)
        try:
            message = json.loads(body)
        except ValueError:
            message = None
        method = message.get("method") if isinstance(message, dict) else None
        if not isinstance(method, str) or not method.startswith("events/"):
            await self.app(scope, receive, send)
            return
        await (await self._answer(message, method))(scope, receive, send)

    async def _answer(self, message: dict, method: str) -> Response:
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": message.get("id")}
        try:
            answer["result"] = await self.hub.handle(method, message.get("params"))
        except RPCError as exc:
            answer["error"] = exc.body
        except Exception:
            log.exception("%s failed", method)
            answer["error"] = {"code": INTERNAL, "message": "Internal error"}
        return JSONResponse(answer)
