"""Listing photo loading, checking and upload.

Photos come from a file inside one allowed directory or a public HTTPS URL. The
checks matter because in the remote setup the arguments come from an AI client:
without them `path` would read any file the server can, and `url` would reach
internal services.
"""

from __future__ import annotations

import io
from pathlib import Path
from urllib.parse import urljoin

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from haraj.constants import GRAPHQL_ORIGIN, GRAPHQL_REFERER, IMAGE_UPLOAD_ENDPOINT, USER_AGENT
from haraj.errors import HarajError, HarajOutcomeUnknown
from haraj.public_http import UnsafeURL, public_request

# Haraj accepts 100 MB; there is no reason to buffer that much here.
MAX_IMAGE_BYTES = 15 * 1024 * 1024
MAX_IMAGES = 100
MAX_PIXELS = 50_000_000
MAX_SIDE = 2400
MAX_REDIRECTS = 3


class ImageError(HarajError):
    """The image was refused before anything was sent to Haraj."""


def clean_image(data: bytes) -> bytes:
    """Decode a photo and re-encode it as a plain JPEG.

    The bytes decide the format, never the claimed type. Re-encoding applies
    the camera rotation and drops EXIF, which usually holds the GPS position
    of the seller's home. Haraj's web form also re-encodes to JPEG.
    """
    if not data:
        raise ImageError("Image is empty.")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageError(f"Image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB.")
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
            if source.width * source.height > MAX_PIXELS:
                raise ImageError("Image has too many pixels (limit 50 megapixels).")
            picture = ImageOps.exif_transpose(source)
            picture.thumbnail((MAX_SIDE, MAX_SIDE))
            if picture.mode in ("RGBA", "LA", "P"):
                picture = picture.convert("RGBA")
                flat = Image.new("RGB", picture.size, "white")
                flat.paste(picture, mask=picture.getchannel("A"))
                picture = flat
            out = io.BytesIO()
            clean = Image.new("RGB", picture.size)  # carries no metadata over
            clean.paste(picture.convert("RGB"))
            clean.save(out, "JPEG", quality=88, optimize=True)
            return out.getvalue()
    except ImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise ImageError("Not a readable JPEG, PNG or WebP image.") from exc


def image_from_path(path: str, root: Path | None) -> bytes:
    if root is None:
        raise ImageError(
            "Local image paths are disabled. Set HARAJ_MCP_IMAGE_DIR on the server "
            "to a directory of listing photos to allow them."
        )
    root = root.resolve()
    target = (root / path).resolve()  # resolves symlinks and '..'
    if not target.is_relative_to(root):
        raise ImageError("Image path is outside HARAJ_MCP_IMAGE_DIR.")
    if not target.is_file():
        raise ImageError("Image file not found in HARAJ_MCP_IMAGE_DIR.")
    with target.open("rb") as handle:
        return clean_image(handle.read(MAX_IMAGE_BYTES + 1))


async def image_from_url(
    url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> bytes:
    """Download a public HTTPS image. Every redirect is checked again."""
    for _ in range(MAX_REDIRECTS + 1):
        try:
            async with public_request(
                "GET", url, headers={"Accept": "image/jpeg,image/png,image/webp"},
                transport=transport,
            ) as resp:
                if resp.is_redirect:
                    url = urljoin(url, resp.headers.get("location", ""))
                    continue
                if resp.status_code != 200:
                    raise ImageError(f"Image URL returned HTTP {resp.status_code}.")
                data = bytearray()
                async for chunk in resp.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_IMAGE_BYTES:
                        break
                return clean_image(bytes(data))
        except UnsafeURL as exc:
            raise ImageError(f"Image refused. {exc}") from exc
        except httpx.HTTPError as exc:
            raise ImageError(f"Could not download the image: {type(exc).__name__}.") from exc
    raise ImageError("Image URL redirected too many times.")


async def upload_image(
    jpeg: bytes, *, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    """Upload one photo and return the URL to put in a listing.

    Haraj's web client sends no account token to this endpoint, so neither
    does this one. Not retried: a lost answer is reported instead.
    """
    async with httpx.AsyncClient(timeout=120.0, transport=transport) as client:
        try:
            resp = await client.post(
                IMAGE_UPLOAD_ENDPOINT,
                files=[("images[]", ("photo.jpg", jpeg, "image/jpeg"))],
                headers={
                    "Origin": GRAPHQL_ORIGIN,
                    "Referer": GRAPHQL_REFERER,
                    "User-Agent": USER_AGENT,
                },
            )
        except httpx.ConnectError as exc:
            raise HarajError("Could not connect to Haraj's image service.") from exc
        except httpx.HTTPError as exc:
            raise HarajOutcomeUnknown(
                "The image upload got no answer. It is safe to try again: an unused "
                "upload is not attached to any listing."
            ) from exc
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    url = payload.get("url") if isinstance(payload, dict) else None
    if resp.status_code != 200 or payload.get("status") not in (200, "200") or not url:
        reason = ""
        if isinstance(payload, dict):
            reason = str(payload.get("errorMessage") or payload.get("detail") or "")
        raise HarajError(f"Image upload failed (HTTP {resp.status_code}). {reason[:200]}".strip())
    return str(url)
