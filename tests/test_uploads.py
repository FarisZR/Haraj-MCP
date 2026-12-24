"""Photo sources, metadata removal and upload."""

from __future__ import annotations

import asyncio
import io

import httpx
import pytest
from PIL import Image

from haraj import uploads
from haraj.errors import HarajError
from haraj_mcp import seller


def photo(fmt="JPEG", size=(40, 20), **save) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, fmt, **save)
    return out.getvalue()


def test_exif_and_gps_are_removed_and_rotation_applied():
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees
    exif[0x010F] = "PhoneMaker"
    exif.get_ifd(0x8825)[2] = (24.0, 42.0, 0.0)
    dirty = photo(exif=exif)
    assert b"PhoneMaker" in dirty
    clean = uploads.clean_image(dirty)
    with Image.open(io.BytesIO(clean)) as result:
        assert result.format == "JPEG" and result.size == (20, 40)
        assert not dict(result.getexif())
    assert b"PhoneMaker" not in clean and b"Exif" not in clean


@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
def test_formats_become_jpeg(fmt):
    assert uploads.clean_image(photo(fmt)).startswith(b"\xff\xd8\xff")


@pytest.mark.parametrize("data", [b"", b"<svg/>", b"GIF89a....", photo()[:60]])
def test_bad_images(data):
    with pytest.raises(uploads.ImageError):
        uploads.clean_image(data)


def test_path_stays_inside_the_folder(tmp_path):
    root = tmp_path / "photos"
    root.mkdir()
    (root / "a.jpg").write_bytes(photo())
    (tmp_path / "secret.jpg").write_bytes(photo())
    (root / "link.jpg").symlink_to(tmp_path / "secret.jpg")
    assert uploads.image_from_path("a.jpg", root)
    for bad in ("../secret.jpg", str(tmp_path / "secret.jpg"), "link.jpg", "missing.jpg"):
        with pytest.raises(uploads.ImageError):
            uploads.image_from_path(bad, root)
    with pytest.raises(uploads.ImageError, match="disabled"):
        uploads.image_from_path("a.jpg", None)


def resolve(monkeypatch, table):
    async def getaddrinfo(self, host, port, **_kwargs):
        return [(2, 1, 6, "", (address, port)) for address in table[host]]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "::1", "fd00::1",
    "::ffff:127.0.0.1", "64:ff9b::7f00:1", "0.0.0.0",
])
def test_private_addresses_are_refused(monkeypatch, address):
    resolve(monkeypatch, {"evil.test": ["93.184.215.14", address]})
    with pytest.raises(uploads.ImageError, match="non-public"):
        asyncio.run(uploads.image_from_url("https://evil.test/a.jpg"))


@pytest.mark.parametrize("url", ["http://x.test/a", "file:///etc/passwd", "https://u:p@x.test/"])
def test_only_plain_https(url):
    with pytest.raises(uploads.ImageError, match="https"):
        asyncio.run(uploads.image_from_url(url))


def test_download_is_pinned_and_redirects_are_rechecked(monkeypatch):
    resolve(monkeypatch, {"cdn.test": ["93.184.215.14"], "inside.test": ["10.0.0.1"]})
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/bad":
            return httpx.Response(302, headers={"location": "https://inside.test/x"})
        return httpx.Response(200, content=photo())

    transport = httpx.MockTransport(handler)
    assert asyncio.run(uploads.image_from_url("https://cdn.test/ok", transport=transport))
    assert seen[0].url.host == "93.184.215.14" and seen[0].headers["host"] == "cdn.test"
    assert seen[0].extensions["sni_hostname"] == "cdn.test"
    with pytest.raises(uploads.ImageError, match="non-public"):
        asyncio.run(uploads.image_from_url("https://cdn.test/bad", transport=transport))
    assert len(seen) == 2
    resolve(monkeypatch, {"xn--bcher-kva.test": ["93.184.215.14"]})
    assert asyncio.run(uploads.image_from_url("https://bücher.test:8443/ok", transport=transport))
    assert seen[2].headers["host"] == "xn--bcher-kva.test:8443"


def test_upload_contract():
    def handler(request):
        assert str(request.url) == uploads.IMAGE_UPLOAD_ENDPOINT
        assert b'name="images[]"' in request.content and "authorization" not in request.headers
        return httpx.Response(200, json={"status": 200, "url": "https://cdn/x.jpg"})

    transport = httpx.MockTransport(handler)
    assert asyncio.run(uploads.upload_image(photo(), transport=transport)) == "https://cdn/x.jpg"
    failed = httpx.MockTransport(lambda _r: httpx.Response(200, json={"status": 400, "errorMessage": "big"}))
    with pytest.raises(HarajError, match="big"):
        asyncio.run(uploads.upload_image(photo(), transport=failed))


def test_tool_wants_exactly_one_source():
    for kwargs in ({}, {"url": "https://x.test/a", "path": "b"}):
        assert "exactly one" in asyncio.run(seller.upload_listing_photo(**kwargs))["error"]


@pytest.mark.parametrize("payload", [None, 5, ["x"], []])
def test_odd_upload_answers_are_errors(payload):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    with pytest.raises(HarajError, match="Image upload failed"):
        asyncio.run(uploads.upload_image(b"x", transport=transport))
