"""MCP Events: subscriptions, signed callbacks, and spotting new messages."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import stat
import time

import httpx
import pytest

from conftest import ME, OTHER, make_jwt
from haraj.errors import HarajError
from haraj_mcp import events, watch
from haraj_mcp.events import EventHub, RPCError
from test_http import TOKEN, post, running

URL = "https://receiver.test/callback_1"
KEY = b"k" * 32
SECRET = "whsec_" + base64.b64encode(KEY).decode()
TOPICS = f"users/{ME}/topics"


def verify(request: httpx.Request, key: bytes = KEY) -> None:
    """Standard Webhooks, written from the spec and not from the server's code."""
    h = request.headers
    signed = f"{h['webhook-id']}.{h['webhook-timestamp']}.".encode() + request.content
    good = "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    assert good in h["webhook-signature"].split(" ")
    assert abs(int(h["webhook-timestamp"]) - time.time()) < 5


class Receiver:
    """Plays ChatGPT's callback."""

    def __init__(self) -> None:
        self.events: list[httpx.Request] = []
        self.challenges = 0
        self.echo = True
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "93.184.215.14" and request.headers["host"] == "receiver.test"
        body = json.loads(request.content)
        if body.get("type") == "verification":
            verify(request)
            self.challenges += 1
            return httpx.Response(200, json={"challenge": body["challenge"] if self.echo else "no"})
        self.events.append(request)
        return httpx.Response(self.status)

    def data(self) -> list[dict]:
        return [json.loads(r.content)["data"] for r in self.events]


@pytest.fixture
def receiver(monkeypatch):
    real = asyncio.BaseEventLoop.getaddrinfo

    async def getaddrinfo(self, host, port, **kwargs):
        table = {"receiver.test": "93.184.215.14", "inside.test": "10.0.0.1"}
        if host in table:
            return [(2, 1, 6, "", (table[host], port))]
        return await real(self, host, port, **kwargs)

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    return Receiver()


def make_hub(tmp_path, receiver, **over) -> EventHub:
    return EventHub(**{"path": tmp_path / "events.json", "names": list(events.EVENTS),
                       "transport": httpx.MockTransport(receiver), **over})


def params(name="message.received", arguments=None, url=URL, secret=SECRET, **more) -> dict:
    return {"name": name, "arguments": arguments or {}, "cursor": None,
            "delivery": {"mode": "webhook", "url": url, "secret": secret}, **more}


def subscribe(hub, **kwargs) -> dict:
    return asyncio.run(hub.handle("events/subscribe", params(**kwargs)))


def message(**over) -> tuple:
    return ("message.received", "t1/4", time.time(), {
        "conversation_id": "t1", "message_id": "4", "from": "buyer", "from_user_id": "2002",
        "type": "text/plain", "text": "بكم؟", **over})


# ---- protocol

def test_subscribe_refresh_unsubscribe(tmp_path, receiver):
    hub = make_hub(tmp_path, receiver)
    first = subscribe(hub, ttlMs=3_600_000)
    again = subscribe(hub, ttlMs=None)
    assert first["id"] == again["id"] and first["cursor"] is None and first["truncated"] is False
    assert first["refreshBefore"].endswith("Z") and again["refreshBefore"] > first["refreshBefore"]
    assert receiver.challenges == 1
    assert subscribe(hub, arguments={"conversation_id": "t1"})["id"] != first["id"]
    assert receiver.challenges == 1  # same URL
    path = tmp_path / "events.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert set(make_hub(tmp_path, receiver).active()) == set(hub.active())  # after a restart
    for _ in range(2):
        assert asyncio.run(hub.handle("events/unsubscribe", params())) == {}
    assert len(hub.active()) == 1


@pytest.mark.parametrize("change, code", [
    ({"name": "nope"}, -32023),
    ({"arguments": {"other": "x"}}, -32602),
    ({"arguments": {"conversation_id": 5}}, -32602),
    ({"url": "http://receiver.test/x"}, -32602),
    ({"url": "https://u:p@receiver.test/x"}, -32602),
    ({"url": "https://inside.test/x"}, -32015),
    ({"secret": "whsec_c2hvcnQ="}, -32602),
    ({"secret": "k" * 40}, -32602),
    ({"ttlMs": 0}, -32602),
    ({"delivery": {"mode": "push", "url": URL}}, -32026),
])
def test_refused_subscriptions(tmp_path, receiver, change, code):
    hub = make_hub(tmp_path, receiver)
    with pytest.raises(RPCError) as info:
        subscribe(hub, **change)
    assert info.value.body["code"] == code and not hub.active()


def test_callback_must_echo_the_challenge(tmp_path, receiver):
    receiver.echo = False
    hub = make_hub(tmp_path, receiver)
    with pytest.raises(RPCError) as info:
        subscribe(hub)
    assert info.value.body["data"] == {"reason": "challenge_failed"} and not hub.active()


def test_filters_ids_and_payload_schema(tmp_path, receiver):
    hub = make_hub(tmp_path, receiver)
    everything = subscribe(hub)["id"]
    subscribe(hub, arguments={"conversation_id": "other"})
    hub.publish([message()], {})
    asyncio.run(hub.deliver_due())
    (request,) = receiver.events
    verify(request)
    body = json.loads(request.content)
    assert request.headers["x-mcp-subscription-id"] == everything
    assert body["eventId"] == request.headers["webhook-id"] and body["name"] == "message.received"
    schema = events.EVENTS["message.received"]["payloadSchema"]
    assert set(body["data"]) == set(schema["properties"]) == set(schema["required"])


def test_retries_survive_a_restart_and_end(tmp_path, receiver):
    hub = make_hub(tmp_path, receiver)
    subscribe(hub)
    receiver.status = 503
    hub.publish([message()], {})
    assert 0 < asyncio.run(hub.deliver_due()) <= 5
    hub = make_hub(tmp_path, receiver)
    for _ in range(10):
        for entry in hub._state["outbox"]:
            entry["due"] = 0
        asyncio.run(hub.deliver_due())
    assert len(receiver.events) == 5
    assert len({r.headers["webhook-id"] for r in receiver.events}) == 1


@pytest.mark.parametrize("status", [410, 413])
def test_permanent_refusal_is_not_retried(tmp_path, receiver, status):
    hub = make_hub(tmp_path, receiver)
    subscribe(hub)
    receiver.status = status
    hub.publish([message()], {})
    asyncio.run(hub.deliver_due())
    assert not hub._state["outbox"] and hub.active()


def test_new_secret_overlaps_with_the_old_one(tmp_path, receiver):
    hub = make_hub(tmp_path, receiver)
    subscribe(hub)
    newer = b"n" * 32
    subscribe(hub, secret="whsec_" + base64.b64encode(newer).decode())
    hub.publish([message()], {})
    asyncio.run(hub.deliver_due())
    verify(receiver.events[0])
    verify(receiver.events[0], newer)


def test_expired_subscription_gets_nothing(tmp_path, receiver):
    hub = make_hub(tmp_path, receiver)
    key = subscribe(hub)["id"]
    hub.publish([message()], {})
    hub._state["subscriptions"][key]["expires"] = 0
    asyncio.run(hub.deliver_due())
    assert not receiver.events


# ---- finding new messages

def topic(updated, unread=0, topic_id="t1", text="x") -> dict:
    return {"topic_id": topic_id, "title": "buyer", "with_id": OTHER, "unread": unread,
            "last_updated": updated, "last_message": {"short": text}}


def chat_message(number, sender=OTHER, text="بكم؟") -> dict:
    return {"seq_id": number, "from_id": sender, "ts": "2026-12-24T10:00:00Z",
            "content": {"type": "text/plain", "payload": {"text": text}}}


@pytest.fixture
def watching(tmp_path, receiver, haraj):
    hub = make_hub(tmp_path, receiver)
    subscribe(hub)
    watcher = watch.Watcher(hub, None)

    def look(topics, messages=()) -> list[dict]:
        haraj.chat[("GET", TOPICS)] = {"topics": topics}
        haraj.chat[("GET", f"{TOPICS}/t1/messages")] = {"messages": list(messages)}
        before = len(receiver.events)
        asyncio.run(watcher.check())
        asyncio.run(hub.deliver_due())
        return receiver.data()[before:]

    look.hub, look.watcher = hub, watcher
    return look


def test_only_new_incoming_messages_are_sent_once(watching, haraj, receiver):
    old = [chat_message(1), chat_message(2)]
    assert watching([topic("a", unread=2)], old) == []  # what was there before subscribing
    assert watching([topic("a", unread=2)], old) == []
    mine, theirs = chat_message(3, ME), chat_message(4, text="أقدر أشوفها اليوم؟")
    # Only the seller wrote. The two unread messages are not news.
    assert watching([topic("b", unread=2)], [*old, mine]) == []
    (event,) = watching([topic("c", unread=1)], [*old, mine, theirs])
    assert event["conversation_id"] == "t1" and event["message_id"] == "4"
    assert event["from"] == "buyer" and event["text"] == "أقدر أشوفها اليوم؟"
    # Read on the phone, then answered: nothing new from the other side.
    assert watching([topic("d")], [*old, mine, theirs, chat_message(5, ME)]) == []
    body = json.loads(receiver.events[-1].content)
    assert body["timestamp"] == "2026-12-24T10:00:00Z"
    assert not [name for name, _ in haraj.calls if not name.startswith("GET")]


def test_first_change_counts_only_what_was_added(watching):
    messages = [chat_message(n) for n in range(1, 5)]
    assert watching([topic("a", unread=2)], messages[:2]) == []
    assert [e["message_id"] for e in watching([topic("b", unread=3)], messages[:3])] == ["3"]


def test_new_token_drops_old_subscriptions(tmp_path, receiver):
    subscribe(make_hub(tmp_path, receiver, owner="old"))
    assert make_hub(tmp_path, receiver, owner="old").active()
    assert not make_hub(tmp_path, receiver, owner="new").active()


def test_failed_save_is_tried_again(watching, monkeypatch):
    messages = [chat_message(1), chat_message(2)]
    watching([topic("a")], messages[:1])
    with monkeypatch.context() as patch:
        patch.setattr(events, "write_private_json", lambda *_: (_ for _ in ()).throw(OSError("full")))
        with pytest.raises(OSError):
            watching([topic("b", 1)], messages)
    assert [e["message_id"] for e in watching([topic("b", 1)], messages)] == ["2"]


def test_new_and_reappearing_conversations(watching):
    assert watching([]) == []
    assert len(watching([topic("a", unread=1)], [chat_message(1)])) == 1
    # An old conversation where only the seller wrote is not news.
    history = [chat_message(1), chat_message(2, ME)]
    watching.hub.watch["messages"].clear()
    assert watching([topic("b")], history) == []


def test_messages_that_arrive_while_the_server_is_down(watching, tmp_path, receiver):
    watching([topic("a")], [chat_message(1)])
    watching([topic("b", 1)], [chat_message(1), chat_message(2)])
    hub = make_hub(tmp_path, receiver)
    watching.hub = hub
    asyncio.run(_check(hub, watching))
    assert receiver.data()[-1]["message_id"] == "2"


async def _check(hub, watching):
    await watch.Watcher(hub, None).check()
    await hub.deliver_due()


def test_haraj_trouble_keeps_the_place(watching, haraj):
    watching([topic("a")], [chat_message(1)])
    haraj.chat[("GET", TOPICS)] = httpx.Response(500)
    with pytest.raises(HarajError):
        asyncio.run(watching.watcher.check())
    assert len(watching([topic("b", 1)], [chat_message(1), chat_message(2)])) == 1


def test_sign_out_is_reported_once(watching, receiver, haraj, monkeypatch):
    subscribe(watching.hub, name="session.ended")
    watching([topic("a")])
    monkeypatch.setenv("HARAJ_JWT", make_jwt(exp=1))
    for _ in range(2):
        assert len(receiver.data()) <= 1
        asyncio.run(watching.watcher.check())
        asyncio.run(watching.hub.deliver_due())
    (event,) = receiver.data()
    assert "check_auth" in event["reason"]
    monkeypatch.setenv("HARAJ_JWT", make_jwt())
    assert len(watching([topic("b", 1)], [chat_message(1)])) == 1


def test_notifications(tmp_path, receiver, haraj):
    hub = make_hub(tmp_path, receiver)
    subscribe(hub, name="notification.received")
    note = {"type": "comment", "displayTitle": "رد جديد", "displayBody": "كم الحد؟",
            "related_ads_num": 555, "related_user": "buyer", "date": "قبل دقيقة"}

    def look(*items):
        haraj.answers["notes"] = {"items": list(items)}
        asyncio.run(_check(hub, None))
        return len(receiver.events)

    assert look(note) == 0
    assert look({**note, "date": "قبل دقيقتين"}) == 0  # same item, relative date moved on
    assert look(note, note) == 1  # the same words again are a second comment
    assert look({**note, "displayBody": "السلام عليكم"}, note, note) == 2
    assert receiver.data()[-1]["listing_id"] == "555"
    assert all(call["setRead"] is False for call in haraj.sent("notes"))


@pytest.mark.parametrize("value, expected", [
    ("2026-12-24T10:00:00Z", 1798106400), ("2026-12-24T10:00:00", 1798106400),
    (1798106400, 1798106400), ("1798106400000", 1798106400),
])
def test_timestamps(value, expected, monkeypatch):
    monkeypatch.setattr(watch.time, "time", lambda: 1798200000)
    assert watch.when(value) == expected
    assert watch.when("قبل دقيقة") == watch.when(None) == 1798200000


# ---- the whole path over HTTP

def rpc(method, parameters=None) -> dict:
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": parameters or {}}


def test_buyer_message_reaches_the_subscriber(haraj, receiver, monkeypatch):
    monkeypatch.setattr(watch, "MIN_SECONDS", 0.05)
    haraj.chat[("GET", TOPICS)] = {"topics": [topic("a")]}
    haraj.chat[("GET", f"{TOPICS}/t1/messages")] = {"messages": [chat_message(1), chat_message(2)]}

    async def scenario():
        async with running(poll_seconds=0.05, receiver=receiver) as url:
            hello = await post(url, TOKEN, rpc("initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"}}))
            listed = await post(url, TOKEN, rpc("events/list"))
            refused = await post(url, None, rpc("events/subscribe", params()))
            subscribed = await post(url, TOKEN, rpc("events/subscribe", params()))
            unknown = await post(url, TOKEN, rpc("events/poll"))
            await asyncio.sleep(0.3)
            assert not receiver.events
            haraj.chat[("GET", TOPICS)] = {"topics": [topic("b", unread=1)]}
            for _ in range(60):
                await asyncio.sleep(0.05)
                if receiver.events:
                    break
            stopped = await post(url, TOKEN, rpc("events/unsubscribe", params()))
            return [r.json() for r in (hello, listed, subscribed, unknown, stopped)], refused

    (hello, listed, subscribed, unknown, stopped), refused = asyncio.run(scenario())
    assert hello["result"]["capabilities"]["events"] == {} and "tools" in hello["result"]["capabilities"]
    assert [e["name"] for e in listed["result"]["events"]] == list(events.EVENTS)
    assert refused.status_code == 401
    assert subscribed["id"] == 7 and subscribed["result"]["id"].startswith("sub_")
    assert unknown["error"]["code"] == -32601
    assert [d["message_id"] for d in receiver.data()] == ["2"]
    verify(receiver.events[0])
    assert stopped["result"] == {}


def test_no_events_without_a_token_or_message_tools(haraj):
    from haraj_mcp.http_app import HTTPConfig, create_app

    assert not hasattr(create_app(HTTPConfig("127.0.0.1", 1, None)).state, "events")
    seller_only = create_app(HTTPConfig("127.0.0.1", 1, TOKEN), toolsets=["seller"])
    assert not hasattr(seller_only.state, "events")
    messages = create_app(HTTPConfig("127.0.0.1", 1, TOKEN), toolsets=["messages"])
    assert messages.state.events.names == ["message.received", "session.ended"]
