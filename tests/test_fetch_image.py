"""SSRF, validation, timeout, and cancellation tests for /api/fetch-image."""

from __future__ import annotations

import asyncio
import gzip
import io
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from starlette.requests import Request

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


def _every_slot_comes_back():
    for _ in range(fetch_image.MAX_ACTIVE):
        assert fetch_image._SLOTS.acquire(timeout=5)
    fetch_image._SLOTS.release(fetch_image.MAX_ACTIVE)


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
    assert seen[0].headers["accept-encoding"] == "identity"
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
    ["fec0::1"],  # deprecated IPv6 site-local
    ["2002:7f00:1::1"],  # 6to4 encapsulating loopback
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


def test_redirects_follow_public_block_private_and_drop_cookies_on_shared_ip():
    png = _img_bytes("PNG", (20, 20))
    seen_cookies: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.headers["host"]
        seen_cookies[host] = request.headers.get("cookie")
        if host == "short.example.com":
            return httpx.Response(
                302,
                headers={
                    "location": "https://cdn.example.com/pic.png",
                    "set-cookie": "session=secret; Path=/",
                },
            )
        if host == "evil.example.com":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    # Both short.example.com and cdn.example.com share PUBLIC_IP: cookies must never leak.
    resolver = _resolver({
        "short.example.com": [PUBLIC_IP],
        "cdn.example.com": [PUBLIC_IP],
        "evil.example.com": [PUBLIC_IP],
        "169.254.169.254": ["169.254.169.254"],
    })
    data, mime, w, h = asyncio.run(fetch_image.fetch(
        "https://short.example.com/go", resolve=resolver, transport=httpx.MockTransport(handler),
    ))
    assert (data, mime, w, h) == (png, "image/png", 20, 20)
    assert seen_cookies["cdn.example.com"] is None

    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://evil.example.com/go", resolve=resolver, transport=httpx.MockTransport(handler),
        ))
    assert exc.value.status == 403


def test_redirect_loop_and_malformed_location_are_rejected():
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

    bad_redirect = httpx.MockTransport(
        lambda _req: httpx.Response(302, headers={"location": "https://foo[bar]/"})
    )
    with pytest.raises(fetch_image.FetchImageError) as exc2:
        asyncio.run(fetch_image.fetch(
            "https://loop.example.com/start",
            resolve=_resolver({"loop.example.com": [PUBLIC_IP]}),
            transport=bad_redirect,
        ))
    assert exc2.value.status == 502
    assert "invalid redirect location" in exc2.value.detail


def test_corrupt_and_compressed_and_non_raster_responses_are_rejected():
    # Build a textured 64x64 JPEG so truncating inside its scan data keeps the header intact:
    # Pillow can open and verify() it, and only full pixel decode (load()) rejects it.
    img = Image.new("RGB", (64, 64))
    img.putdata([((x * 17 + y * 31) % 256, (x * 7) % 256, (y * 13) % 256)
                 for y in range(64) for x in range(64)])
    jpeg_buf = io.BytesIO()
    img.save(jpeg_buf, "JPEG", quality=95)
    valid_jpeg = jpeg_buf.getvalue()
    truncated_jpeg = valid_jpeg[:-25]
    with Image.open(io.BytesIO(truncated_jpeg)) as check:
        check.verify()
    with Image.open(io.BytesIO(truncated_jpeg)) as check, pytest.raises(OSError):
        check.load()

    valid_png = _img_bytes("PNG", (32, 32))
    # Flip a byte inside the PNG IDAT data/CRC region to corrupt checksum/payload.
    corrupt_png = bytearray(valid_png)
    corrupt_png[-16] ^= 0xFF

    cases = [
        ({"content-type": "text/html; charset=utf-8"}, b"<html><body>Sign in</body></html>"),
        ({"content-type": "image/svg+xml"}, b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
        ({"content-type": "image/png", "content-encoding": "gzip"}, gzip.compress(valid_png)),
        ({"content-type": "image/png"}, b"not actually a png"),
        ({"content-type": "image/png"}, b""),
        ({"content-type": "image/jpeg"}, truncated_jpeg),
        ({"content-type": "image/png"}, bytes(corrupt_png)),
    ]
    for headers, body in cases:
        transport = httpx.MockTransport(
            lambda _req, h=headers, b=body: httpx.Response(200, content=b, headers=h)
        )
        with pytest.raises(fetch_image.FetchImageError) as exc:
            asyncio.run(fetch_image.fetch(
                "https://images.example.com/doc",
                resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
                transport=transport,
            ))
        assert exc.value.status == 415


def test_oversized_response_is_rejected_by_header_and_chunked_stream():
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

    # Real chunked stream with NO Content-Length: must abort early without reading all chunks.
    yielded = 0

    class ChunkedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal yielded
            for _ in range(10):
                yielded += 1
                yield b"a" * 40

    by_stream = httpx.MockTransport(
        lambda _req: httpx.Response(
            200, stream=ChunkedStream(), headers={"content-type": "image/png"}
        )
    )
    with pytest.raises(fetch_image.FetchImageError) as exc2:
        asyncio.run(fetch_image.fetch(
            "https://images.example.com/stream.png",
            max_bytes=100,
            resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
            transport=by_stream,
        ))
    assert exc2.value.status == 413
    assert yielded == 3  # 40 + 40 + 40 = 120 > 100, stopped well before 10 chunks


def test_overall_deadline_bounds_slow_dns():
    def slow_resolve(_host, _port, _family=0, _socktype=0):
        time.sleep(0.5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 443))]

    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(
            "https://slow.example.com/a.png",
            budget=0.05,
            resolve=slow_resolve,
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, content=_img_bytes())),
        ))
    assert exc.value.status == 504
    _every_slot_comes_back()  # once the abandoned lookup ends


def test_abandoned_decodes_hold_their_slots_until_they_end(monkeypatch):
    release, started = threading.Event(), []

    def slow_decode(data, _cap):
        started.append(data)
        release.wait(10)
        return data, "image/png", 24, 16

    monkeypatch.setattr(fetch_image, "_validate_image", slow_decode)
    payload = _img_bytes()

    def fetch(budget):
        return fetch_image.fetch(
            "https://images.example.com/chart.png",
            budget=budget,
            resolve=_resolver({"images.example.com": [PUBLIC_IP]}),
            transport=httpx.MockTransport(lambda _request: httpx.Response(
                200, content=payload, headers={"content-type": "image/png"})),
        )

    async def scenario():
        timed_out = await asyncio.gather(
            *(fetch(0.5) for _ in range(fetch_image.MAX_ACTIVE)), return_exceptions=True)
        assert [error.status for error in timed_out] == [504] * fetch_image.MAX_ACTIVE
        assert len(started) == 2
        with pytest.raises(fetch_image.FetchImageError) as refused:
            await fetch(5)  # before downloading: the abandoned ones still hold their bytes
        assert refused.value.status == 503
        release.set()
        await asyncio.to_thread(_every_slot_comes_back)
        assert (await fetch(5))[1] == "image/png"

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_abandoned_lookups_hold_their_slots_until_they_end():
    release, threads = threading.Event(), []

    def slow_resolve(*_args):
        threads.append(threading.current_thread().name)
        release.wait(10)
        raise socket.gaierror("unknown host")

    def fetch(budget):
        return fetch_image.fetch(
            "https://images.example.com/chart.png", budget=budget, resolve=slow_resolve)

    async def scenario():
        timed_out = await asyncio.gather(
            *(fetch(0.3) for _ in range(fetch_image.MAX_ACTIVE)), return_exceptions=True)
        assert [error.status for error in timed_out] == [504] * fetch_image.MAX_ACTIVE
        assert all(name.startswith("image-dns") for name in threads)  # not the shared executor
        with pytest.raises(fetch_image.FetchImageError) as refused:
            await fetch(5)
        assert refused.value.status == 503
        release.set()
        await asyncio.to_thread(_every_slot_comes_back)

    try:
        asyncio.run(scenario())
    finally:
        release.set()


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

    blocked = client.post(
        "/api/fetch-image",
        json={"url": "https://images.example.com/diagram.png"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert blocked.status_code == 403


def test_client_disconnect_cancels_in_progress_server_fetch(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_fetch(_url: str, *, max_bytes: int):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(fetch_image, "fetch", slow_fetch)

    async def run():
        queue: asyncio.Queue[dict] = asyncio.Queue()
        req = Request({"type": "http", "method": "POST", "headers": []}, queue.get)
        task = asyncio.create_task(
            server.fetch_remote_image(
                server.FetchImageBody(url="https://images.example.com/slow.png"), req
            )
        )
        await started.wait()
        await queue.put({"type": "http.disconnect"})
        resp = await task
        assert resp.status_code == 499
        assert cancelled.is_set()

    asyncio.run(run())
