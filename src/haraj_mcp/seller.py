"""Seller-side tools: the account's listings and private messages.

Every tool returns a plain dict. Failures are {"ok": False, "error": ...};
the server turns those into MCP tool errors.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from haraj.chat import HarajChat
from haraj.client import HarajClient
from haraj.constants import CATEGORY_TAGS, PROVINCES
from haraj.errors import HarajError, HarajOutcomeUnknown
from haraj.models import Post
from haraj.uploads import MAX_IMAGES, image_from_path, image_from_url, upload_image
from haraj_mcp.auth import AuthError, current_auth, user_id
from haraj_mcp.confirm import CODE_LIFETIME_SECONDS, Confirmations

Category = Literal[
    "car", "motorcycle", "car_parts", "truck", "animal", "device", "furniture", "service", "other"
]
Outcome = Literal["sold_on_haraj", "sold_elsewhere", "not_sold"]

# Limits enforced by Haraj's own forms.
TITLE_MIN, TITLE_MAX = 4, 59
BODY_MIN, BODY_MAX = 11, 2999
CONTACT_MAX = 60
NOTE_MAX = 300
MESSAGE_MAX = 2000

PLEDGES = [
    "Pay Haraj its 1% commission within 10 days of the sale (real estate excepted).",
    "The listing is accurate and filed in the right category.",
    "The photos show the actual item for sale.",
]

# deletePost needs a reason of at least 10 characters.
CLOSE_REASONS: dict[str, str] = {
    "sold_on_haraj": "تم بيع السلعة عن طريق حراج",
    "sold_elsewhere": "تم بيع السلعة خارج حراج",
    "not_sold": "لم أعد أرغب في بيع السلعة",
}

confirmations = Confirmations()
_usernames: dict[int, str] = {}


class CarDetails(BaseModel):
    """Vehicle facts for category 'car'."""

    model_config = ConfigDict(extra="forbid")

    model_year: Optional[int] = Field(None, ge=1950, le=2100)
    mileage_thousand_km: Optional[int] = Field(
        None, ge=1, le=300, description="Thousands of km: 85 means 85,000 km. 300 = 300,000 or more."
    )
    condition: Optional[Literal["new", "used", "scrap"]] = None
    gear: Optional[Literal["automatic", "manual"]] = None
    fuel: Optional[Literal["gasoline", "diesel", "hybrid"]] = None
    four_wheel_drive: Optional[bool] = None

    def to_haraj(self) -> dict[str, Any]:
        # Haraj's enum values, including its own spelling of "damaged".
        values = {
            "sellOrWaiver": "SELL",
            "model": self.model_year,
            "mileage": self.mileage_thousand_km,
            "condition": {"new": "NEW", "used": "USED", "scrap": "DAMGED"}.get(self.condition or ""),
            "gear": {"automatic": "AUTO", "manual": "MANUAL"}.get(self.gear or ""),
            "fuel": self.fuel.upper() if self.fuel else None,
            "is4DW": self.four_wheel_drive,
        }
        return {key: value for key, value in values.items() if value is not None}


class ChatGPTFile(BaseModel):
    """File reference ChatGPT passes to tools (openai/fileParams)."""

    download_url: str
    file_id: str
    mime_type: str = ""
    file_name: str = ""


def _guard(check_first: str = "") -> Callable:
    """Turn expected failures into error results.

    `check_first` tells the agent how to find out whether a write whose
    answer was lost took effect.
    """
    def wrap(func: Callable[..., Awaitable[dict]]) -> Callable[..., Awaitable[dict]]:
        @functools.wraps(func)
        async def inner(*args: Any, **kwargs: Any) -> dict:
            try:
                return await func(*args, **kwargs)
            except HarajOutcomeUnknown as exc:
                return {
                    "ok": False, "outcome": "unknown",
                    "error": f"{exc} It may or may not have taken effect. {check_first}".strip(),
                }
            except (AuthError, HarajError, ValueError) as exc:
                return {"ok": False, "error": str(exc)}
        return inner
    return wrap


def _preview(action: str, payload: dict, preview: dict) -> dict:
    return {
        "ok": True,
        "status": "preview",
        "done": False,
        "preview": preview,
        "confirmation_code": confirmations.issue(action, payload),
        "next_step": (
            "Nothing has happened yet. Show this preview to the user. Only after they agree, "
            "repeat the call with the same arguments plus confirmation_code (valid "
            f"{CODE_LIFETIME_SECONDS // 60} minutes, one use)."
        ),
    }


def _drop_empty(value: dict) -> dict:
    return {k: v for k, v in value.items() if v not in (None, "", [])}


def listing_summary(raw: dict, *, detail: bool = False) -> dict:
    post = Post.model_validate(raw)
    out = {
        "id": post.id,
        "title": post.title,
        "active": post.status,
        "price": post.price.formattedPrice if post.price else None,
        "url": post.web_url,
        "city": post.geoCity or post.city,
        "updated_at": post.updateDate,
        "comments": post.commentCount,
        "photos": len(post.imagesList),
    }
    if detail:
        out.update(
            description=post.bodyTEXT,
            neighborhood=post.geoNeighborhood,
            tags=post.tags,
            image_urls=post.imagesList,
            seller=post.authorUsername,
            seller_id=post.authorId,
            posted_at=post.postDate,
            car=post.carInfo.model_dump(exclude_none=True) if post.carInfo else None,
        )
    return _drop_empty(out)


async def _own_username(client: HarajClient, uid: int) -> str:
    if uid not in _usernames:
        name = (await client.user(id=uid)).get("username")
        if not name:
            raise HarajError("Could not look up this account's username.")
        _usernames[uid] = name
    return _usernames[uid]


async def _own_listing(client: HarajClient, uid: int, post_id: int) -> dict:
    raw = await client.post_by_id(post_id)
    if raw is None:
        raise HarajError(f"Listing {post_id} was not found. It may be deleted.")
    if int(raw.get("authorId") or 0) != uid:
        raise HarajError(f"Listing {post_id} belongs to another account.")
    return raw


# ---------------------------------------------------------------- validation

def _check_title(title: str) -> str:
    title = title.strip()
    if not TITLE_MIN <= len(title) <= TITLE_MAX:
        raise ValueError(f"title must be {TITLE_MIN}-{TITLE_MAX} characters, got {len(title)}.")
    return title


def _check_body(body: str) -> str:
    body = body.strip()
    if not BODY_MIN <= len(body) <= BODY_MAX:
        raise ValueError(
            f"description must be {BODY_MIN}-{BODY_MAX} characters, got {len(body)}."
        )
    if _HIDDEN_PHONE in body:
        raise ValueError(
            "description contains Haraj's placeholder for a hidden phone number, so it was "
            "copied from a displayed listing. Remove it, or ask the seller for the number."
        )
    return body


# Haraj replaces phone numbers in the text it returns with this notice.
_HIDDEN_PHONE = "رقم الجوال يظهر عند الضغط"


def _check_contact(contact: str) -> str:
    contact = contact.strip()
    if not contact or len(contact) > CONTACT_MAX:
        raise ValueError(f"contact must be 1-{CONTACT_MAX} characters.")
    return contact


def _check_images(urls: list[str]) -> list[str]:
    if len(urls) > MAX_IMAGES:
        raise ValueError(f"A listing can have at most {MAX_IMAGES} photos.")
    if len(set(urls)) != len(urls):
        raise ValueError("image_urls contains the same photo twice.")
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError("image_urls must be URLs returned by upload_listing_photo.")
    return urls


def _tags(category: str, extra: Optional[list[str]]) -> list[str]:
    tags = [CATEGORY_TAGS[category], *(t.strip() for t in extra or [])]
    return list(dict.fromkeys(t for t in tags if t))


async def _location(
    client: HarajClient, province_id: int, city_id: int, neighborhood_id: Optional[int]
) -> tuple[dict, str]:
    """Haraj wants coordinates and ids; look them up so they always agree."""
    if province_id not in PROVINCES:
        raise ValueError("Unknown province_id. Call listing_options for the list.")
    cities = await client.list_cities(province_id)
    city = next((c for c in cities if c.get("id") == city_id), None)
    if city is None:
        raise ValueError(f"city_id {city_id} is not in province {province_id}.")
    place, label = city, city["name"]
    fields: dict[str, Any] = {"cityId": city_id}
    if neighborhood_id is not None:
        areas = await client.list_neighborhoods(city_id)
        area = next((a for a in areas if a.get("id") == neighborhood_id), None)
        if area is None:
            raise ValueError(f"neighborhood_id {neighborhood_id} is not in city {city_id}.")
        place, label = area, f"{city['name']} - {area['name']}"
        fields["neighborhoodId"] = neighborhood_id
    return {
        **fields,
        "lat": float(place["lat"]),
        "lon": float(place["lon"]),
        "locationInfoSource": "API",
    }, label


# ------------------------------------------------------------ listing: reads

@_guard()
async def my_listings(
    post_id: Optional[int] = None, page: int = 0, limit: int = 20, auth_path: Any = None
) -> dict:
    auth = await current_auth(auth_path)
    uid = user_id(auth)
    async with HarajClient(auth) as client:
        if post_id is not None:
            raw = await _own_listing(client, uid, post_id)
            return {"ok": True, "listing": listing_summary(raw, detail=True)}
        data = await client.own_posts(
            await _own_username(client, uid), page=max(page, 0), limit=min(max(limit, 1), 50)
        )
    items = [i for i in data.get("items") or [] if i and int(i.get("authorId") or 0) == uid]
    return {
        "ok": True,
        "page": page,
        "has_next_page": bool((data.get("pageInfo") or {}).get("hasNextPage")),
        "listings": [listing_summary(i) for i in items],
    }


@_guard()
async def listing_options(
    province_id: Optional[int] = None,
    city_id: Optional[int] = None,
    tag_keyword: Optional[str] = None,
    auth_path: Any = None,
) -> dict:
    if province_id is None and city_id is None and not tag_keyword:
        return {
            "ok": True,
            "categories": CATEGORY_TAGS,
            "provinces": {str(i): f"{ar} ({en})" for i, (ar, en) in PROVINCES.items()},
            "limits": {
                "title": f"{TITLE_MIN}-{TITLE_MAX} characters",
                "description": f"{BODY_MIN}-{BODY_MAX} characters",
                "photos": MAX_IMAGES,
            },
            "seller_pledges": PLEDGES,
            "not_supported": "Real estate and jobs: they need licence details. Use haraj.com.sa.",
        }
    auth = await current_auth(auth_path)
    out: dict[str, Any] = {"ok": True}

    def places(rows: list[dict]) -> dict:
        return {str(r["id"]): " / ".join(filter(None, (r.get("name"), r.get("enName")))) for r in rows}

    async with HarajClient(auth) as client:
        if province_id is not None:
            out["cities"] = places(await client.list_cities(province_id))
        if city_id is not None:
            out["neighborhoods"] = places(await client.list_neighborhoods(city_id))
        if tag_keyword:
            found = await client.tag_suggest(tag_keyword)
            out["suggested_tags"] = [t["name"] for t in found.get("tags") or [] if t.get("name")]
    return out


# ----------------------------------------------------------- listing: writes

@_guard("Uploading again is safe: an unused photo is not attached to any listing.")
async def upload_listing_photo(
    file: Optional[ChatGPTFile] = None,
    url: Optional[str] = None,
    path: Optional[str] = None,
) -> dict:
    if sum(x is not None for x in (file, url, path)) != 1:
        raise ValueError("Give exactly one of file, url or path.")
    if path is not None:
        root = os.environ.get("HARAJ_MCP_IMAGE_DIR")
        jpeg = image_from_path(path, Path(root) if root else None)
    else:
        jpeg = await image_from_url(file.download_url if file else str(url))
    return {"ok": True, "image_url": await upload_image(jpeg), "bytes": len(jpeg)}


@_guard("Check my_listings before trying again, or the listing may be published twice.")
async def create_listing(
    category: Category,
    title: str,
    description: str,
    province_id: int,
    city_id: int,
    neighborhood_id: Optional[int] = None,
    price: Optional[int] = None,
    image_urls: Optional[list[str]] = None,
    contact: Optional[str] = None,
    extra_tags: Optional[list[str]] = None,
    car: Optional[CarDetails] = None,
    seller_accepts_pledges: bool = False,
    confirmation_code: Optional[str] = None,
    auth_path: Any = None,
) -> dict:
    if car is not None and category != "car":
        raise ValueError("car details only apply to category 'car'.")
    if price is not None and price <= 0:
        raise ValueError("price must be a positive whole number of SAR, or left out.")
    listing: dict[str, Any] = {
        "title": _check_title(title),
        "bodyTEXT": _check_body(description),
        "tags": _tags(category, extra_tags),
        "imagesList": _check_images(image_urls or []),
        # Haraj asks how much of the text was typed. None of it was.
        "didCopyPaste": True,
        "countTypedChars": 0,
    }
    if price is not None:
        listing["price"] = str(price)
    if contact is not None:
        listing["contact"] = _check_contact(contact)
    if category == "car":
        listing["CarExtraInfo"] = (car or CarDetails()).to_haraj()

    auth = await current_auth(auth_path)
    async with HarajClient(auth) as client:
        place, place_label = await _location(client, province_id, city_id, neighborhood_id)
        listing.update(place)
        if confirmation_code is None:
            roles = await client.user_roles()
            if not roles.get("canPost"):
                reason = roles.get("canNotPostReason") or "no reason given"
                raise HarajError(f"Haraj does not let this account post now: {reason}")
            check = await client.validate_post(listing)
            if not check.get("status"):
                reason = check.get("notValidReason") or "no reason given"
                raise HarajError(f"Haraj would reject this listing: {reason}")
            return _preview("create", {"account": user_id(auth), "listing": listing}, _drop_empty({
                "title": listing["title"],
                "description": listing["bodyTEXT"],
                "price_sar": price,
                "location": place_label,
                "tags": listing["tags"],
                "photos": listing["imagesList"],
                "public_contact": listing.get("contact"),
                "car": listing.get("CarExtraInfo"),
                "seller_must_pledge": PLEDGES,
                "haraj_validation": "passed",
            }))
        if not seller_accepts_pledges:
            raise ValueError(
                "The seller has to accept seller_must_pledge from the preview. Ask them, then "
                "set seller_accepts_pledges=true."
            )
        confirmations.redeem(
            "create", {"account": user_id(auth), "listing": listing}, confirmation_code)
        result = await client.submit_post(listing)

    new_id, reason = result.get("postId"), result.get("notValidReason")
    if not new_id:
        raise HarajError(f"Haraj did not create the listing: {reason or 'no reason given'}")
    out = {"ok": True, "status": "published", "post_id": new_id}
    if reason:
        # An id together with a reason means created, but with a condition.
        out.update(status="created_with_warning", haraj_message=reason)
    return out


@_guard("Check my_listings(post_id) before trying again.")
async def edit_listing(
    post_id: int,
    title: Optional[str] = None,
    description: Optional[str] = None,
    price: Optional[int] = None,
    contact: Optional[str] = None,
    image_urls: Optional[list[str]] = None,
    province_id: Optional[int] = None,
    city_id: Optional[int] = None,
    neighborhood_id: Optional[int] = None,
    confirmation_code: Optional[str] = None,
    auth_path: Any = None,
) -> dict:
    changes: dict[str, Any] = {}
    if title is not None:
        changes["title"] = _check_title(title)
    if description is not None:
        changes["body"] = _check_body(description)
    if price is not None:
        if price <= 0:
            raise ValueError("price must be a positive whole number of SAR.")
        changes["price"] = str(price)
    if contact is not None:
        changes["contact"] = _check_contact(contact)
    if image_urls is not None:
        changes["imagesList"] = _check_images(image_urls)
    moving = province_id is not None or city_id is not None or neighborhood_id is not None
    if moving and (province_id is None or city_id is None):
        raise ValueError("To change the location give both province_id and city_id.")

    auth = await current_auth(auth_path)
    async with HarajClient(auth) as client:
        raw = await _own_listing(client, user_id(auth), post_id)
        before = {
            "title": raw.get("title"),
            "body": raw.get("bodyTEXT"),
            "price": (raw.get("price") or {}).get("inputPrice"),
            "contact": "(not shown by Haraj)",
            "imagesList": raw.get("imagesList") or [],
        }
        changes = {k: v for k, v in changes.items() if before[k] != v}
        diff = {k: {"from": before[k], "to": v} for k, v in changes.items()}
        if moving:
            place, label = await _location(client, province_id, city_id, neighborhood_id)
            changes.update(place)
            old = " - ".join(filter(None, (raw.get("geoCity"), raw.get("geoNeighborhood"))))
            diff["location"] = {"from": old, "to": label}
        if not changes:
            raise ValueError("Nothing to change: the listing already has these values.")
        payload = {"id": post_id, **changes}
        if confirmation_code is None:
            return _preview("edit", payload, {"post_id": post_id, "changes": diff})
        confirmations.redeem("edit", payload, confirmation_code)
        result = await client.edit_post(post_id, changes)
    _require_status(result, "change the listing")
    return {"ok": True, "status": "updated", "post_id": post_id, "changed": list(diff)}


@_guard("Check my_listings before trying again.")
async def close_listing(
    post_id: int,
    outcome: Outcome,
    note: Optional[str] = None,
    confirmation_code: Optional[str] = None,
    auth_path: Any = None,
) -> dict:
    reason = CLOSE_REASONS[outcome]
    if note and note.strip():
        reason = f"{reason}. {note.strip()[:NOTE_MAX]}"
    auth = await current_auth(auth_path)
    payload = {"id": post_id, "reason": reason}
    async with HarajClient(auth) as client:
        raw = await _own_listing(client, user_id(auth), post_id)
        if confirmation_code is None:
            return _preview("close", payload, {
                "listing": listing_summary(raw),
                "effect": (
                    "Permanently deletes the listing. Haraj has no 'sold' state; the outcome "
                    "is sent as the deletion reason. Haraj says a new listing cannot be "
                    "published for 6 hours after deleting one."
                ),
                "reason_sent": reason,
            })
        confirmations.redeem("close", payload, confirmation_code)
        result = await client.delete_post(post_id, reason)
    _require_status(result, "delete the listing")
    out = {"ok": True, "status": "deleted", "post_id": post_id}
    if outcome != "not_sold":
        out["reminder"] = "The seller owes Haraj its commission on this sale."
    return out


@_guard("Check updated_at in my_listings(post_id) before trying again.")
async def bump_listing(post_id: int, auth_path: Any = None) -> dict:
    auth = await current_auth(auth_path)
    async with HarajClient(auth) as client:
        await _own_listing(client, user_id(auth), post_id)
        result = await client.bump_post(post_id)
    _require_status(result, "refresh the listing")
    return {"ok": True, "status": "bumped", "post_id": post_id}


def _require_status(result: dict, action: str) -> None:
    if not result.get("status"):
        why = result.get("notValidReason") or result.get("notValidReasonCode") or "no reason given"
        raise HarajError(f"Haraj did not {action}: {why}")


# ------------------------------------------------------------------ messages

def _message(raw: dict, uid: int) -> dict:
    content = raw.get("content") or {}
    payload = content.get("payload")
    kind = content.get("type") or "unknown"
    text = payload.get("text") if isinstance(payload, dict) else None
    return _drop_empty({
        "id": raw.get("seq_id"),
        "from": "me" if raw.get("from_id") == uid else "them",
        "text": text if isinstance(text, str) else None,
        "type": None if kind == "text/plain" else kind,
        "at": raw.get("ts"),
        "deleted": raw.get("is_deleted") or None,
    })


def _conversation(raw: dict) -> dict:
    last = raw.get("last_message") or {}
    return _drop_empty({
        "conversation_id": raw.get("topic_id"),
        "with": raw.get("title"),
        "with_user_id": raw.get("with_id"),
        "unread": raw.get("unread") or None,
        "last_message": last.get("short"),
        "updated_at": raw.get("last_updated"),
    })


@_guard()
async def conversations(
    conversation_id: Optional[str] = None,
    unread_only: bool = False,
    limit: int = 20,
    cursor: Optional[str] = None,
    auth_path: Any = None,
) -> dict:
    auth = await current_auth(auth_path)
    uid = user_id(auth)
    async with HarajChat(auth, uid) as chat:
        if conversation_id is None:
            data = await chat.topics(cursor)
            rows = [_conversation(t) for t in data.get("topics") or []]
            if unread_only:
                rows = [r for r in rows if r.get("unread")]
            key, value = "conversations", rows
        else:
            data = await chat.messages(
                conversation_id, limit=min(max(limit, 1), 50), cursor=cursor
            )
            key, value = "messages", [_message(m, uid) for m in data.get("messages") or []]
    return {"ok": True, key: value, "next_cursor": data.get("last_key") or None}


@_guard("Read the conversation before trying again, or the message may be sent twice.")
async def send_message(
    text: str,
    conversation_id: Optional[str] = None,
    to_user_id: Optional[int] = None,
    confirmation_code: Optional[str] = None,
    auth_path: Any = None,
) -> dict:
    text = text.strip()
    if not 1 <= len(text) <= MESSAGE_MAX:
        raise ValueError(f"text must be 1-{MESSAGE_MAX} characters.")
    if (conversation_id is None) == (to_user_id is None):
        raise ValueError("Give exactly one of conversation_id or to_user_id.")
    auth = await current_auth(auth_path)
    uid = user_id(auth)
    if to_user_id == uid:
        raise ValueError("to_user_id is this account.")
    payload = {"account": uid, "to": conversation_id or to_user_id, "text": text}
    if confirmation_code is None:
        return _preview("message", payload, {
            "to": await _recipient(auth, uid, conversation_id, to_user_id), "text": text,
        })
    confirmations.redeem("message", payload, confirmation_code)
    async with HarajChat(auth, uid) as chat:
        if conversation_id is None:
            topic = (await chat.open_topic(int(to_user_id or 0))).get("topic") or {}
            conversation_id = topic.get("topic_id")
            if not conversation_id:
                raise HarajError("Haraj did not open the conversation. No message was sent.")
        data = await chat.send_text(conversation_id, text)
    return {
        "ok": True, "status": "sent", "conversation_id": conversation_id,
        "message_id": (data.get("message") or {}).get("seq_id"),
    }


async def _recipient(
    auth: Any, uid: int, conversation_id: Optional[str], to_user_id: Optional[int]
) -> str:
    """Name the recipient, so the user can see who the message goes to."""
    if to_user_id is not None:
        async with HarajClient(auth) as client:
            name = (await client.user(id=to_user_id)).get("username")
        if not name:
            raise HarajError(f"User {to_user_id} was not found.")
        return f"{name} (user {to_user_id})"
    async with HarajChat(auth, uid) as chat:
        for topic in (await chat.topics()).get("topics") or []:
            if topic.get("topic_id") == conversation_id:
                return f"{topic.get('title')} (user {topic.get('with_id')})"
    return f"conversation {conversation_id} (not among the most recent, name unknown)"


@_guard("It is safe to try again.")
async def mark_conversation_read(
    conversation_id: str, last_message_id: int, auth_path: Any = None
) -> dict:
    auth = await current_auth(auth_path)
    async with HarajChat(auth, user_id(auth)) as chat:
        await chat.mark_read(conversation_id, last_message_id)
    return {"ok": True, "status": "marked_read"}
