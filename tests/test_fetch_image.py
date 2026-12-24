"""SSRF and validation tests for remote pasted-image fetching (/api/fetch-image)."""

from __future__ import annotations

import asyncio
import io
import socket

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from openbus import fetch_image, server

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_V6 = "2606:2800:220:1:248:1893:25c8:1946"


def _img_bytes(fmt: str = "PNG", size: tuple[int, int] = (24, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (40, 120, 200)).save(buf, fmt)
    return buf.getvalue()


def _resolver(mapping: dict[str, list[str]]):
    def resolve(host, port, _family=0, _socktype=0):
        if host not in mapping:
            raise socket.gaierror(f"unknown host {host}")
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET,
             socket.SOCK_STREAM, 6, "", (ip, port))
            for ip in mapping[host]
        ]
    return resolve


@pytest.mark.parametrize(("fmt", "mime"), [
    ("PNG", "image/png"),
    ("JPEG", "image/jpeg"),
    ("WEBP", "image/webp"),
    ("GIF", "image/gif"),
])
def test_fetch_valid_raster_images_pins_ip_and_sni(fmt, mime):
    payload = _img_bytes(fmt, (32, 18))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=payload, headers={"content-type": mime})

    data, got_mime, width, height = asyncio.run(fetch_image.fetch(
        "https://images.example.com/charts/weather.img?v=1",
        resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
        transport=httpx.MockTransport(handler),
    ))
    assert data == payload
    assert (got_mime, width, height) == (mime, 32, 18)
    assert len(seen) == 1
    assert seen[0].url.host == PUBLIC_IP
    assert seen[0].headers["host"] == "images.example.com"
    assert seen[0].extensions["sni_hostname"] == "images.example.com"


def test_bmp_is_transcoded_to_png():
    bmp = _img_bytes("BMP", (12, 10))
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, content=bmp, headers={"content-type": "image/bmp"})
    )
    data, mime, width, height = asyncio.run(fetch_image.fetch(
        "https://images.example.com/icon.bmp",
        resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
        transport=transport,
    ))
    assert mime == "image/png"
    assert (width, height) == (12, 10)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.parametrize("bad_ips", [
    ["127.0.0.1"],
    ["::1"],
    ["10.0.0.1"],
    ["172.16.0.5"],
    ["192.168.1.10"],
    ["169.254.169.254"],
    ["fe80::1"],
    ["100.64.0.1"],
    ["224.0.0.1"],
    ["::ffff:127.0.0.1"],
    [PUBLIC_IP, "127.0.0.1"],  # split-horizon mix must fail closed
])
def test_non_public_addresses_are_refused(bad_ips):
    called = False

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=_img_bytes())

    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://internal.example.com/a.png",
            resolve=_resolver({"internal.example.com": bad_ips}),
            transport=httpx.MockTransport(handler),
        ))
    assert exc.value.status == 403
    assert not called


@pytest.mark.parametrize("bad_url", [
    "",
    "file:///etc/passwd",
    "ftp://images.example.com/a.png",
    "javascript:alert(1)",
    "https://user:pass@images.example.com/a.png",
    "https://images.example.com:8443/a.png",
    "https://images.example.com/a b.png",
    "https://images.example.com/a\n.png",
])
def test_invalid_urls_are_rejected(bad_url):
    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(bad_url))
    assert exc.value.status == 400


def test_redirects_follow_public_and_block_private():
    png = _img_bytes("PNG", (20, 20))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "short.example.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.com/pic.png"})
        if request.headers["host"] == "evil.example.com":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    resolver = _resolver({
        "short.example.com": [PUBLIC_IP],
        "cdn.example.com": [PUBLIC_IP_V6],
        "evil.example.com": [PUBLIC_IP],
        "169.254.169.254": ["169.254.169.254"],
    })
    data, mime, w, h = asyncio.run(fetch_image.fetch(
        "https://short.example.com/go", resolve=resolver, transport=httpx.MockTransport(handler),
    ))
    assert (data, mime, w, h) == (png, "image/png", 20, 20)

    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://evil.example.com/go", resolve=resolver, transport=httpx.MockTransport(handler),
        ))
    assert exc.value.status == 403


def test_redirect_loop_is_capped():
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"location": "/again"})
    )
    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://loop.example.com/start",
            resolve=_resolver({"loop.example.com": [PUBLIC_IP]}),
            transport=transport,
        ))
    assert exc.value.status == 502


@pytest.mark.parametrize(("ct", "body"), [
    ("text/html; charset=utf-8", b"<html><body>Sign in</body></html>"),
    ("image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
    ("image/png", b"not actually a png"),
    ("image/png", b""),
])
def test_non_raster_or_corrupt_responses_are_rejected(ct, body):
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(200, content=body, headers={"content-type": ct})
    )
    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://images.example.com/doc",
            resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
            transport=transport,
        ))
    assert exc.value.status == 415


def test_oversized_response_is_rejected_by_header_and_stream():
    png = _img_bytes("PNG", (64, 64))
    by_header = httpx.MockTransport(
        lambda _req: httpx.Response(
            200, content=b"x", headers={"content-type": "image/png", "content-length": "999999"}
        )
    )
    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://images.example.com/huge.png",
            max_bytes=100,
            resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
            transport=by_header,
        ))
    assert exc.value.status == 413

    by_stream = httpx.MockTransport(
        lambda _req: httpx.Response(200, content=png, headers={"content-type": "image/png"})
    )
    with pytest.raises(fetch_image.FetchImageError) as exc2:
        asyncio.run(fetch_image.fetch(
            "https://images.example.com/stream.png",
            max_bytes=len(png) - 1,
            resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
            transport=by_stream,
        ))
    assert exc2.value.status == 413


def test_server_route_returns_image_headers_and_enforces_origin(monkeypatch):
    png = _img_bytes("PNG", (48, 24))

    async def fake_fetch(url: str, *, max_bytes: int):
        assert url == "https://images.example.com/diagram.png"
        assert max_bytes == server.UPLOAD_MAX_BYTES
        return png, "image/png", 48, 24

    monkeypatch.setattr(fetch_image, "fetch", fake_fetch)
    client = TestClient(server.app)

    res = client.post("/api/fetch-image", json={"url": "https://images.example.com/diagram.png"})
    assert res.status_code == 200
    assert res.content == png
    assert res.headers["content-type"] == "image/png"
    assert res.headers["x-image-width"] == "48"
    assert res.headers["x-image-height"] == "24"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in res.headers["cache-control"]

    # Foreign browser origin is blocked before reaching the route.
    blocked = client.post(
        "/api/fetch-image",
        json={"url": "https://images.example.com/diagram.png"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert blocked.status_code == 403
