"""Listing and message tools against a fake Haraj."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from conftest import ME, OTHER, make_jwt, raw_post
from haraj_mcp import seller
from haraj_mcp.confirm import ConfirmationError, Confirmations

LISTING = dict(
    category="device", title="شاشة للبيع", description="شاشة نظيفة جدا للبيع",
    province_id=6, city_id=21, neighborhood_id=26, price=650,
    image_urls=["https://cdn.haraj.com.sa/a.jpg"], extra_tags=["شاشات"],
)


def run(coro):
    return asyncio.run(coro)


def confirm(func, **kwargs):
    preview = run(func(**kwargs))
    assert preview["status"] == "preview" and preview["done"] is False, preview
    return run(func(**kwargs, confirmation_code=preview["confirmation_code"]))


# ---- create

def test_create_previews_without_publishing(haraj):
    out = run(seller.create_listing(**LISTING))
    assert out["status"] == "preview"
    assert out["preview"]["location"] == "الرياض - الورود"
    assert out["preview"]["seller_must_pledge"]
    assert haraj.sent("validatePost") and not haraj.sent("submitPost")


def test_create_sends_the_verified_contract_once(haraj):
    out = confirm(seller.create_listing, **LISTING, seller_accepts_pledges=True)
    assert out == {"ok": True, "status": "published", "post_id": 777}
    (sent,) = haraj.sent("submitPost")
    token = sent.pop("token")
    assert token.count(".") == 2
    assert sent == {
        "title": "شاشة للبيع", "bodyTEXT": "شاشة نظيفة جدا للبيع",
        "tags": ["حراج الأجهزة", "شاشات"], "imagesList": ["https://cdn.haraj.com.sa/a.jpg"],
        "didCopyPaste": True, "countTypedChars": 0, "price": "650",
        "cityId": 21, "neighborhoodId": 26, "lat": 24.72, "lon": 46.67,
        "locationInfoSource": "API",
    }


def test_create_needs_pledges_and_keeps_the_code(haraj):
    code = run(seller.create_listing(**LISTING))["confirmation_code"]
    out = run(seller.create_listing(**LISTING, confirmation_code=code))
    assert not out["ok"] and "seller_accepts_pledges" in out["error"]
    out = run(seller.create_listing(**LISTING, confirmation_code=code, seller_accepts_pledges=True))
    assert out["status"] == "published"


def test_code_is_bound_to_content_and_single_use(haraj):
    code = run(seller.create_listing(**LISTING))["confirmation_code"]
    yes = dict(confirmation_code=code, seller_accepts_pledges=True)
    changed = run(seller.create_listing(**{**LISTING, "price": 1}, **yes))
    assert not changed["ok"] and "differ" in changed["error"]
    assert run(seller.create_listing(**LISTING, **yes))["ok"]
    replay = run(seller.create_listing(**LISTING, **yes))
    assert not replay["ok"] and "already used" in replay["error"]
    assert len(haraj.sent("submitPost")) == 1


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("late"), httpx.Response(502), httpx.Response(200, json={"data": {}}),
    httpx.Response(200, text="<html>"), httpx.Response(200, json=[]),
])
def test_lost_answer_is_reported_and_never_retried(haraj, failure):
    haraj.answers["submitPost"] = failure
    out = confirm(seller.create_listing, **LISTING, seller_accepts_pledges=True)
    assert out["outcome"] == "unknown" and "my_listings" in out["error"]
    assert len(haraj.sent("submitPost")) == 1


def test_haraj_rejections_are_surfaced(haraj):
    haraj.answers["validatePost"] = {"status": False, "notValidReason": "الوصف قصير جدا"}
    out = run(seller.create_listing(**LISTING))
    assert not out["ok"] and "الوصف قصير جدا" in out["error"]
    haraj.answers["userRoles"] = {"canPost": False, "canNotPostReason": "موقوف"}
    assert "موقوف" in run(seller.create_listing(**LISTING))["error"]


def test_created_with_warning(haraj):
    haraj.answers["submitPost"] = {"postId": 9, "notValidReason": "يجب توثيق هويتك عبر ابشر"}
    out = confirm(seller.create_listing, **LISTING, seller_accepts_pledges=True)
    assert out["status"] == "created_with_warning" and out["post_id"] == 9


@pytest.mark.parametrize("bad, message", [
    ({"title": "abc"}, "title"), ({"title": "x" * 60}, "title"),
    ({"description": "short"}, "description"), ({"price": 0}, "price"),
    ({"province_id": 999}, "province_id"), ({"city_id": 5}, "city_id"),
    ({"neighborhood_id": 5}, "neighborhood_id"),
    ({"image_urls": ["http://x/a.jpg"]}, "image_urls"),
    ({"car": seller.CarDetails(model_year=2015)}, "car"),
    ({"description": "تواصل ( رقم الجوال يظهر عند الضغط على زر تواصل )"}, "phone"),
])
def test_create_validation(haraj, bad, message):
    out = run(seller.create_listing(**{**LISTING, **bad}))
    assert not out["ok"] and message in out["error"]
    assert not haraj.sent("validatePost")


def test_car_details_use_haraj_enums(haraj):
    car = seller.CarDetails(
        model_year=2015, mileage_thousand_km=85, condition="scrap", gear="automatic", fuel="gasoline",
        four_wheel_drive=False,
    )
    out = run(seller.create_listing(**{**LISTING, "category": "car", "car": car}))
    assert out["ok"], out
    assert haraj.sent("validatePost")[0]["carExtraInfo"] == {
        "sellOrWaiver": "SELL", "model": 2015, "mileage": 85, "condition": "DAMGED",
        "gear": "AUTO", "fuel": "GASOLINE", "is4DW": False,
    }


# ---- own listings, edit, close, bump

def test_my_listings_hides_other_sellers(haraj):
    haraj.answers["posts"]["items"].append(raw_post(556, author=OTHER))
    out = run(seller.my_listings())
    assert [x["id"] for x in out["listings"]] == [555]
    assert haraj.sent("posts")[0]["authorUsername"] == "seller"


def test_edit_sends_only_changes(haraj):
    out = run(seller.edit_listing(555, title="شاشة للبيع", price=600))
    assert out["preview"]["changes"] == {"price": {"from": "650", "to": "600"}}
    out = confirm(seller.edit_listing, post_id=555, title="شاشة للبيع", price=600)
    assert out["changed"] == ["price"]
    (sent,) = haraj.sent("editPost")
    assert {k: v for k, v in sent.items() if k != "token"} == {"id": 555, "price": "600"}


def test_edit_nothing_or_half_a_location(haraj):
    assert "Nothing to change" in run(seller.edit_listing(555, price=650))["error"]
    assert "both" in run(seller.edit_listing(555, city_id=21))["error"]


@pytest.mark.parametrize("call", [
    lambda: seller.my_listings(556),
    lambda: seller.edit_listing(556, price=1),
    lambda: seller.close_listing(556, "not_sold"),
    lambda: seller.bump_listing(556),
])
def test_other_peoples_listings_are_refused(haraj, call):
    haraj.answers["posts"] = {"items": [raw_post(556, author=OTHER)]}
    out = run(call())
    assert not out["ok"] and "another account" in out["error"]
    assert not {"editPost", "deletePost", "updatePost"} & {name for name, _ in haraj.calls}


def test_close_warns_then_deletes_with_reason(haraj):
    preview = run(seller.close_listing(555, "sold_on_haraj"))
    assert "6 hours" in preview["preview"]["effect"] and not haraj.sent("deletePost")
    out = confirm(seller.close_listing, post_id=555, outcome="sold_on_haraj")
    assert out["status"] == "deleted" and "commission" in out["reminder"]
    (sent,) = haraj.sent("deletePost")
    assert sent["id"] == 555 and len(sent["reason"]) >= 10


def test_bump(haraj):
    assert run(seller.bump_listing(555))["status"] == "bumped"
    haraj.answers["updatePost"] = {"status": False, "notValidReason": "انتظر"}
    assert "انتظر" in run(seller.bump_listing(555))["error"]


def test_listing_options(haraj):
    out = run(seller.listing_options())
    assert out["provinces"]["6"] == "الرياض (Riyadh)" and not haraj.calls
    out = run(seller.listing_options(6, 21, "تويوتا"))
    assert out["cities"] == {"21": "الرياض / Riyadh"}
    assert out["neighborhoods"] == {"26": "الورود"} and out["suggested_tags"] == ["تويوتا"]


# ---- messages

TOPIC = {"topic_id": "t1", "title": "buyer", "with_id": OTHER, "unread": 2,
         "last_message": {"short": "بكم؟", "type": "text/plain"}}


def test_inbox_and_messages(haraj):
    haraj.chat[("GET", f"users/{ME}/topics")] = {
        "topics": [TOPIC, {**TOPIC, "topic_id": "t2", "unread": 0}], "last_key": "k"}
    out = run(seller.conversations(unread_only=True))
    assert [c["conversation_id"] for c in out["conversations"]] == ["t1"]
    assert out["next_cursor"] == "k"
    haraj.chat[("GET", f"users/{ME}/topics/t1/messages")] = {"messages": [
        {"seq_id": 4, "from_id": OTHER, "ts": "t", "content": {"type": "text/plain", "payload": {"text": "بكم؟"}}},
        {"seq_id": 5, "from_id": ME, "ts": "t", "content": {"type": "image/jpeg", "payload": {}}},
    ]}
    out = run(seller.conversations("t1"))
    assert out["messages"] == [
        {"id": 4, "from": "them", "text": "بكم؟", "at": "t"},
        {"id": 5, "from": "me", "type": "image/jpeg", "at": "t"},
    ]


def test_reply_previews_recipient_then_sends_once(haraj):
    haraj.chat[("GET", f"users/{ME}/topics")] = {"topics": [TOPIC]}
    path = f"users/{ME}/topics/t1/messages"
    haraj.chat[("POST", path)] = {"message": {"seq_id": 6}}
    preview = run(seller.send_message("600 نهائي", "t1"))
    assert preview["preview"]["to"] == f"buyer (user {OTHER})" and not haraj.sent(f"POST {path}")
    out = confirm(seller.send_message, text="600 نهائي", conversation_id="t1")
    assert out["message_id"] == 6
    assert haraj.sent(f"POST {path}") == [
        {"content": {"type": "text/plain", "payload": {"text": "600 نهائي"}}, "session_id": ""}]


def test_new_conversation_opens_only_after_confirmation(haraj):
    haraj.answers["user"] = {"id": OTHER, "username": "buyer"}
    haraj.chat[("POST", f"users/{ME}/topics")] = {"topic": {"topic_id": "t9"}, "with_id": OTHER}
    haraj.chat[("POST", f"users/{ME}/topics/t9/messages")] = {"message": {"seq_id": 1}}
    run(seller.send_message("مرحبا", to_user_id=OTHER))
    assert not haraj.sent(f"POST users/{ME}/topics")
    out = confirm(seller.send_message, text="مرحبا", to_user_id=OTHER)
    assert out["conversation_id"] == "t9"
    assert haraj.sent(f"POST users/{ME}/topics") == [{"type": "p2p", "with_id": OTHER}]


def test_message_with_lost_answer(haraj):
    haraj.chat[("GET", f"users/{ME}/topics")] = {"topics": [TOPIC]}
    path = f"users/{ME}/topics/t1/messages"
    haraj.chat[("POST", path)] = httpx.ReadTimeout("late")
    out = confirm(seller.send_message, text="hello", conversation_id="t1")
    assert out["outcome"] == "unknown" and len(haraj.sent(f"POST {path}")) == 1
    for unclear in (httpx.Response(200), httpx.Response(200, text="<html>"), {}):
        haraj.chat[("POST", path)] = unclear
        out = confirm(seller.send_message, text="hello", conversation_id="t1")
        assert out["outcome"] == "unknown" and "status" not in out


def test_code_does_not_survive_an_account_switch(haraj, monkeypatch):
    haraj.chat[("GET", f"users/{ME}/topics")] = {"topics": [TOPIC]}
    message = {"text": "hello", "conversation_id": "t1"}
    codes = [run(seller.send_message(**message))["confirmation_code"],
             run(seller.create_listing(**LISTING))["confirmation_code"]]
    monkeypatch.setenv("HARAJ_JWT", make_jwt(n=2))  # the same account, renewed
    seller.confirmations.redeem("message", {"account": ME, "to": "t1", "text": "hello"}, codes[0])
    codes[0] = run(seller.send_message(**message))["confirmation_code"]
    monkeypatch.setenv("HARAJ_JWT", make_jwt(id=3003))
    refused = [
        run(seller.send_message(**message, confirmation_code=codes[0])),
        run(seller.create_listing(**LISTING, confirmation_code=codes[1], seller_accepts_pledges=True)),
    ]
    assert all("differ from the preview" in out["error"] for out in refused)
    assert not haraj.sent("submitPost") and not [c for c, _ in haraj.calls if c.startswith("POST")]


def test_chat_errors_are_readable(haraj):
    haraj.chat[("GET", f"users/{ME}/topics/t1/messages")] = httpx.Response(403, json={"err": "ERR_NOT_PEER"})
    assert "not part of" in run(seller.conversations("t1"))["error"]
    haraj.chat[("GET", f"users/{ME}/topics/t1/messages")] = httpx.Response(401)
    assert "expired" in run(seller.conversations("t1"))["error"]


def test_mark_read(haraj):
    path = f"users/{ME}/topics/t1/messages"
    haraj.chat[("PUT", path)] = httpx.Response(200, json={"data": {}})
    assert run(seller.mark_conversation_read("t1", 6))["ok"]
    assert haraj.sent(f"PUT {path}") == [{"last_read": 6}]


def test_confirmation_expiry(monkeypatch):
    from haraj_mcp import confirm as module

    codes = Confirmations()
    code = codes.issue("a", {"x": 1})
    later = module.time.monotonic() + module.CODE_LIFETIME_SECONDS + 1
    monkeypatch.setattr(module.time, "monotonic", lambda: later)
    with pytest.raises(ConfirmationError):
        codes.redeem("a", {"x": 1}, code)
