"""Looks for new Haraj messages and notifications while someone is subscribed.

Haraj's site gets these over a websocket. This asks the same inbox the
conversations tool reads, once a minute, because that also catches whatever
arrived while the server was down. It only reads: nothing is marked as read.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from haraj.auth import AuthError
from haraj.chat import HarajChat
from haraj.client import HarajClient
from haraj.errors import HarajAuthError, HarajError
from haraj_mcp.auth import current_auth, user_id
from haraj_mcp.events import EventHub

log = logging.getLogger("haraj_mcp.watch")

DEFAULT_SECONDS, MIN_SECONDS, MAX_SECONDS = 60, 15, 15 * 60
TEXT_PREVIEW = 500
MAX_PAGES = 5
MAX_NOTIFICATIONS = 10
SIGNED_OUT_AFTER = 3  # refusals in a row, so one hiccup is not a sign-out

Found = list[tuple[str, str, float, dict]]


def when(value: Any) -> float:
    """Haraj's timestamp as Unix time, or now if it is not understood."""
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            number = number / 1000 if number > 1e11 else number
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            number = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
        return number if 1e9 < number < time.time() + 60 else time.time()
    except (ValueError, OverflowError):
        return time.time()


def _number(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class Watcher:
    def __init__(self, hub: EventHub, env_path: Path | None, seconds: float = DEFAULT_SECONDS) -> None:
        self._hub, self._env_path = hub, env_path
        self._seconds = max(seconds, MIN_SECONDS)
        self._refused = 0

    async def check(self) -> None:
        """One look at Haraj. Raises HarajError if it could not be completed."""
        seen = copy.deepcopy(self._hub.watch)
        found: Found = []
        try:
            auth = await current_auth(self._env_path)
            uid = user_id(auth)
            if seen.get("account") != uid:
                seen = {"account": uid}  # first look, or another account signed in
            if self._hub.active("message.received"):
                async with HarajChat(auth, uid) as chat:
                    found += await self._messages(chat, uid, seen)
            else:
                seen.pop("messages", None)
            if self._hub.active("notification.received"):
                async with HarajClient(auth) as client:
                    found += self._notifications(await client.notes(), seen)
            else:
                seen.pop("notes", None)
            self._refused = 0
            seen.pop("signed_out", None)
        except (AuthError, HarajAuthError) as exc:
            self._refused += 1
            gone = isinstance(exc, AuthError) or self._refused >= SIGNED_OUT_AFTER
            if gone and not self._hub.watch.get("signed_out"):
                log.warning("Not signed in to Haraj, so no events: %s", exc)
                now = time.time()
                self._hub.publish([("session.ended", str(now), now, {"reason": str(exc)[:300]})],
                                  {**self._hub.watch, "signed_out": True})
            return
        self._hub.publish(found, seen)

    async def _messages(self, chat: HarajChat, uid: int, seen: dict) -> Found:
        first = "messages" not in seen
        topics: dict[str, dict] = seen.setdefault("messages", {})
        found: Found = []
        cursor = None
        for _ in range(MAX_PAGES):
            page = await chat.topics(cursor)
            changed = False
            for row in page.get("topics") or []:
                topic_id = str(row.get("topic_id") or "")
                last = row.get("last_message") or {}
                mark = str([row.get("last_updated"), row.get("unread"), last.get("short")])
                known = topics.get(topic_id, {})
                if not topic_id or known.get("mark") == mark:
                    continue
                changed = True
                number = known.get("number")
                if not first:
                    new, number = await self._new_messages(
                        chat, uid, row, topic_id, number, known.get("unread") or 0)
                    found += new
                topics[topic_id] = {"mark": mark, "number": number,
                                    "unread": _number(row.get("unread")) or 0}
            cursor = page.get("last_key")
            # Newest first: once a whole page is unchanged, so is the rest.
            if first or not changed or not cursor:
                break
        return found

    async def _new_messages(
        self, chat: HarajChat, uid: int, row: dict, topic_id: str, number: int | None,
        unread_before: int,
    ) -> tuple[Found, int | None]:
        """The messages after `number`, and the highest number there is now."""
        data = await chat.messages(topic_id, limit=50)
        messages = [m for m in data.get("messages") or [] if _number(m.get("seq_id")) is not None]
        messages.sort(key=lambda m: int(m["seq_id"]))
        incoming = [m for m in messages if m.get("from_id") != uid]
        if number is not None:
            incoming = [m for m in incoming if int(m["seq_id"]) > number]
        else:
            # First change here since the watch began. The conversation may be
            # old, and its unread count tells which messages are new.
            unread = _number(row.get("unread")) or 0
            if unread > unread_before:
                unread -= unread_before
            elif unread == unread_before and messages and messages[-1].get("from_id") == uid:
                unread = 0  # only the seller wrote
            incoming = incoming[-unread:] if unread > 0 else []
        incoming = [m for m in incoming if not m.get("is_deleted")]
        highest = max([int(m["seq_id"]) for m in messages] + [number or 0]) or None
        found: Found = []
        for message in incoming:
            content = message.get("content") or {}
            payload = content.get("payload")
            text = payload.get("text") if isinstance(payload, dict) else None
            found.append((
                "message.received", f"{topic_id}/{message['seq_id']}", when(message.get("ts")), {
                    "conversation_id": topic_id, "message_id": str(message["seq_id"]),
                    "from": str(row.get("title") or ""),
                    "from_user_id": str(message.get("from_id") or ""),
                    "type": str(content.get("type") or "unknown"),
                    "text": text[:TEXT_PREVIEW] if isinstance(text, str) else "",
                },
            ))
        return found, highest

    def _notifications(self, answer: dict, seen: dict) -> Found:
        """Notifications have no id, and `date` may be relative ("5 minutes ago"),
        so they are told apart by content and counted."""
        first = "notes" not in seen
        before = Counter(seen.get("notes") or {})
        now: Counter[str] = Counter()
        found: Found = []
        for item in answer.get("items") or []:
            data = {
                "type": str(item.get("type") or ""),
                "title": str(item.get("displayTitle") or item.get("related_title") or "")[:TEXT_PREVIEW],
                "body": str(item.get("displayBody") or "")[:TEXT_PREVIEW],
                "listing_id": str(item.get("related_ads_num") or ""),
                "from": str(item.get("related_user") or ""),
            }
            key = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:24]
            now[key] += 1
            if not first and now[key] > before[key]:
                found.append((
                    "notification.received", f"{key}/{time.time()}/{now[key]}",
                    when(item.get("date")), data,
                ))
        seen["notes"] = dict(now)
        if len(found) > MAX_NOTIFICATIONS:
            log.warning("%d new notifications at once, sending %d", len(found), MAX_NOTIFICATIONS)
        return found[:MAX_NOTIFICATIONS]

    async def run_forever(self) -> None:
        wait = self._seconds
        while True:
            self._hub.changed.clear()
            if self._hub.active():
                try:
                    await self.check()
                    wait = self._seconds
                except HarajError as exc:
                    wait = min(wait * 2, MAX_SECONDS)
                    log.warning("Could not check Haraj, next try in %d s: %s", wait, exc)
                except Exception:
                    wait = MAX_SECONDS
                    log.exception("Checking Haraj failed")
            try:
                await asyncio.wait_for(self._hub.changed.wait(), wait if self._hub.active() else 3600)
            except asyncio.TimeoutError:
                pass
