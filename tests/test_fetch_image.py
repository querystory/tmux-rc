"""SSRF, validation, timeout, cancellation, and HTML-paste tests for /api/fetch-image."""

from __future__ import annotations

import asyncio
import gc
import gzip
import io
import socket
import threading
import weakref

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from starlette.requests import Request

from openbus import fetch_image, server

PUBLIC_IP = "93.184.216.34"


def _img(fmt: str = "PNG", size: tuple[int, int] = (24, 16)) -> bytes:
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


def _run(url: str, handler, *, ips: dict[str, list[str]] | None = None, **kw):
    mapping = ips or {"images.example.com": [PUBLIC_IP]}
    return asyncio.run(fetch_image.fetch(
        url, resolve=_resolver(mapping), transport=httpx.MockTransport(handler), **kw,
    ))


@pytest.mark.parametrize(("fmt", "mime"), [
    ("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp"), ("GIF", "image/gif"),
])
def test_fetch_valid_raster_images_pins_ip_and_sni(fmt, mime):
    payload, seen = _img(fmt, (32, 18)), []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, content=payload, headers={"content-type": mime})

    got = _run("https://images.example.com/charts/weather.img?v=1", handler)
    assert got == (payload, mime, 32, 18)
    assert seen[0].url.host == PUBLIC_IP
    assert seen[0].headers["host"] == "images.example.com"
    assert seen[0].headers["accept-encoding"] == "identity"
    assert seen[0].extensions["sni_hostname"] == "images.example.com"


@pytest.mark.parametrize("fmt", ["bmp", "avif"])
def test_bmp_and_avif_are_transcoded_to_png(fmt):
    raw = _img(fmt, (12, 10))
    data, mime, w, h = _run(
        "https://images.example.com/icon",
        lambda _r: httpx.Response(200, content=raw, headers={"content-type": f"image/{fmt}"}),
    )
    assert (mime, w, h) == ("image/png", 12, 10)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.parametrize("bad_ips", [
    ["127.0.0.1"], ["::1"], ["10.0.0.1"], ["172.16.0.5"], ["192.168.1.10"], ["169.254.169.254"],
    ["fe80::1"], ["fec0::1"], ["2002:7f00:1::1"], ["100.64.0.1"], ["224.0.0.1"],
    ["::ffff:127.0.0.1"], [PUBLIC_IP, "127.0.0.1"],
])
def test_non_public_addresses_are_refused(bad_ips):
    called = False

    def handler(_r: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=_img())

    with pytest.raises(fetch_image.FetchImageError) as exc:
        _run("https://internal.example.com/a.png", handler, ips={"internal.example.com": bad_ips})
    assert exc.value.status == 403 and not called


@pytest.mark.parametrize("bad_url", [
    "", "file:///etc/passwd", "ftp://images.example.com/a.png", "javascript:alert(1)",
    "https://user:pass@images.example.com/a.png", "https://images.example.com:8443/a.png",
    "https://images.example.com/a b.png", "https://images.example.com/a\n.png",
    "https://images.example.com/a\x7f.png",
])
def test_invalid_urls_are_rejected(bad_url):
    with pytest.raises(fetch_image.FetchImageError) as exc:
        asyncio.run(fetch_image.fetch(bad_url))
    assert exc.value.status == 400


@pytest.mark.parametrize("path", ["/a\U0001f469\u200d\U0001f4bb.png", "/a\u00a0b.png"])
def test_unicode_image_paths_are_allowed(path):  # httpx percent-encodes them, as a browser does
    assert fetch_image._parse_url(f"https://images.example.com{path}")[3] == path


def test_redirects_follow_public_block_private_and_drop_cookies_on_shared_ip():
    png, seen_cookies = _img("PNG", (20, 20)), {}

    def handler(req: httpx.Request) -> httpx.Response:
        host = req.headers["host"]
        seen_cookies[host] = req.headers.get("cookie")
        if host == "short.example.com":
            return httpx.Response(302, headers={
                "location": "https://cdn.example.com/pic.png",
                "set-cookie": "session=secret; Path=/",
            })
        if host == "evil.example.com":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    ips = {
        "short.example.com": [PUBLIC_IP], "cdn.example.com": [PUBLIC_IP],
        "evil.example.com": [PUBLIC_IP], "169.254.169.254": ["169.254.169.254"],
    }
    assert _run("https://short.example.com/go", handler, ips=ips) == (png, "image/png", 20, 20)
    assert seen_cookies["cdn.example.com"] is None
    with pytest.raises(fetch_image.FetchImageError) as exc:
        _run("https://evil.example.com/go", handler, ips=ips)
    assert exc.value.status == 403


def test_redirect_loop_and_malformed_location_are_rejected():
    cases = [("/again", "too many redirects"), ("https://foo[bar]/", "invalid redirect")]
    for loc, expected in cases:
        with pytest.raises(fetch_image.FetchImageError) as exc:
            _run("https://images.example.com/start",
                 lambda _r, dst=loc: httpx.Response(302, headers={"location": dst}))
        assert exc.value.status == 502 and expected in exc.value.detail


def test_corrupt_compressed_and_non_raster_responses_are_rejected():
    img = Image.new("RGB", (64, 64))
    img.putdata([((x * 17 + y * 31) % 256, (x * 7) % 256, (y * 13) % 256)
                 for y in range(64) for x in range(64)])
    jpeg_buf = io.BytesIO()
    img.save(jpeg_buf, "JPEG", quality=95)
    truncated_jpeg = jpeg_buf.getvalue()[:-25]
    with Image.open(io.BytesIO(truncated_jpeg)) as chk:
        chk.verify()
    with Image.open(io.BytesIO(truncated_jpeg)) as chk, pytest.raises(OSError):
        chk.load()

    valid_png = _img("PNG", (32, 32))
    corrupt_png = bytearray(valid_png)
    corrupt_png[-16] ^= 0xFF
    cases = [
        ({"content-type": "text/html"}, b"<html>Sign in</html>"),
        ({"content-type": "image/svg+xml"}, b"<svg/>"),
        ({"content-type": "image/png", "content-encoding": "gzip"}, gzip.compress(valid_png)),
        ({"content-type": "image/png"}, b"not a png"),
        ({"content-type": "image/png"}, b""),
        ({"content-type": "image/jpeg"}, truncated_jpeg),
        ({"content-type": "image/png"}, bytes(corrupt_png)),
        ({"content-type": "image/x-eps"}, _img("EPS")),
        ({"content-type": "image/tiff"}, _img("TIFF")),  # Pillow reads it; the allowlist does not
    ]
    for headers, body in cases:
        with pytest.raises(fetch_image.FetchImageError) as exc:
            _run("https://images.example.com/doc",
                 lambda _r, h=headers, b=body: httpx.Response(200, content=b, headers=h))
        assert exc.value.status == 415


def test_oversized_response_rejected_by_header_and_chunked_stream():
    hdrs = {"content-type": "image/png", "content-length": "999999"}
    with pytest.raises(fetch_image.FetchImageError) as exc:
        _run("https://images.example.com/huge.png",
             lambda _r: httpx.Response(200, content=b"x", headers=hdrs), max_bytes=100)
    assert exc.value.status == 413

    yielded = 0

    class Chunked(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal yielded
            for _ in range(10):
                yielded += 1
                yield b"a" * 40

    with pytest.raises(fetch_image.FetchImageError) as exc2:
        _run(
            "https://images.example.com/stream.png",
            lambda _r: httpx.Response(200, stream=Chunked(), headers={"content-type": "image/png"}),
            max_bytes=100,
        )
    assert exc2.value.status == 413 and yielded == 3


def test_overall_deadline_and_slot_bounds_for_slow_dns_and_decodes(monkeypatch):
    def drain_slots():
        for _ in range(fetch_image.MAX_ACTIVE):
            assert fetch_image._SLOTS.acquire(timeout=5)
        fetch_image._SLOTS.release(fetch_image.MAX_ACTIVE)

    # Abandoned DNS lookups hold slots in their own pool until they end.
    release, threads = threading.Event(), []

    def slow_resolve(*_args):
        threads.append(threading.current_thread().name)
        release.wait(10)
        raise socket.gaierror("unknown host")

    async def dns_scenario():
        outs = await asyncio.gather(*(fetch_image.fetch(
            "https://slow.example.com/a.png", budget=0.05, resolve=slow_resolve,
        ) for _ in range(fetch_image.MAX_ACTIVE)), return_exceptions=True)
        assert [e.status for e in outs] == [504] * fetch_image.MAX_ACTIVE
        assert all(name.startswith("image-dns") for name in threads)
        with pytest.raises(fetch_image.FetchImageError) as exc:
            await fetch_image.fetch(
                "https://slow.example.com/a.png", budget=5, resolve=slow_resolve,
            )
        assert exc.value.status == 503
        release.set()
        await asyncio.to_thread(drain_slots)

    try:
        asyncio.run(dns_scenario())
    finally:
        release.set()

    # Abandoned decodes also hold slots until workers finish.
    release2, started = threading.Event(), []
    monkeypatch.setattr(
        fetch_image, "_validate_image",
        lambda d, _c: (started.append(d), release2.wait(10), (d, "image/png", 8, 8))[2],
    )
    payload = _img()
    transport = httpx.MockTransport(
        lambda _r: httpx.Response(200, content=payload, headers={"content-type": "image/png"}),
    )

    # Only the 2 running decodes keep slots; the 6 queued ones cancel and release their bytes.
    created: list[weakref.ref] = []

    class Payload:
        pass

    orig_read = fetch_image._read_bounded

    async def tracked_read(resp, cap):
        await orig_read(resp, cap)
        buf = Payload()
        created.append(weakref.ref(buf))
        return buf

    monkeypatch.setattr(fetch_image, "_read_bounded", tracked_read)

    async def dec_scenario():
        outs = await asyncio.gather(*(fetch_image.fetch(
            "https://images.example.com/a.png", budget=0.1,
            resolve=_resolver({"images.example.com": [PUBLIC_IP]}), transport=transport,
        ) for _ in range(fetch_image.MAX_ACTIVE)), return_exceptions=True)
        assert [e.status for e in outs] == [504] * fetch_image.MAX_ACTIVE and len(started) == 2
        gc.collect()
        alive = sum(1 for ref in created if ref() is not None)
        assert alive == 2
        free = 0
        while fetch_image._SLOTS.acquire(blocking=False):
            free += 1
        fetch_image._SLOTS.release(free)
        assert free == fetch_image.MAX_ACTIVE - 2
        release2.set()
        await asyncio.to_thread(drain_slots)

    try:
        asyncio.run(dec_scenario())
    finally:
        release2.set()


def test_server_routes_headers_origin_disconnect_and_parse_paste(monkeypatch):
    png = _img("PNG", (48, 24))

    async def fake_fetch(url: str, *, max_bytes: int):
        assert url == "https://images.example.com/diagram.png"
        assert max_bytes == server.UPLOAD_MAX_BYTES
        return png, "image/png", 48, 24

    monkeypatch.setattr(fetch_image, "fetch", fake_fetch)
    client = TestClient(server.app)

    res = client.post("/api/fetch-image", json={"url": "https://images.example.com/diagram.png"})
    assert res.status_code == 200 and res.content == png
    assert (res.headers["x-image-width"], res.headers["x-image-height"]) == ("48", "24")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in res.headers["cache-control"]
    assert client.post("/api/fetch-image", json={"url": "https://images.example.com/diagram.png"},
                       headers={"Origin": "https://evil.example.com"}).status_code == 403

    sample = '<p>Hi</p><img src="https://cdn.example.org/a.png" alt="A">'
    parsed = client.post("/api/parse-paste", json={"html": sample})
    assert parsed.status_code == 200 and "no-store" in parsed.headers["cache-control"]
    assert parsed.json() == {
        "parts": [{"text": "Hi\n\n"}, {"src": "https://cdn.example.org/a.png", "alt": "A"}],
    }
    assert client.post("/api/parse-paste", json={"html": sample},
                       headers={"Origin": "https://evil.example.com"}).status_code == 403
    huge = "a" * (fetch_image.MAX_HTML_CHARS + 1)
    assert client.post("/api/parse-paste", json={"html": huge}).status_code == 413
    assert client.post("/api/parse-paste", json={"html": 1}).status_code == 422
    assert client.post("/api/fetch-image", json={"url": ""}).status_code == 422

    # Through the whole app: an endless body is refused at the cap, not buffered whole first,
    # and a client that leaves mid-upload is a 499, not a server error.
    def post(path: str, receive) -> int:
        sent = []

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "method": "POST", "path": path, "query_string": b"",
                 "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
                 "scheme": "http", "server": ("testserver", 80), "client": ("127.0.0.1", 1),
                 "http_version": "1.1", "root_path": ""}
        asyncio.run(server.app(scope, receive, send))
        return sent[0]["status"]

    async def leaves():
        return {"type": "http.disconnect"}

    for path, chars in (("/api/parse-paste", fetch_image.MAX_HTML_CHARS),
                        ("/api/fetch-image", fetch_image.MAX_URL_LENGTH)):
        reads, cap_reads = 0, 4 * chars // 2**20 + 1

        async def endless():  # fails fast, rather than filling memory, should the cap stop holding
            nonlocal reads
            reads += 1
            assert reads <= cap_reads, "read past the body cap"  # noqa: B023
            return {"type": "http.request", "body": b"a" * 2**20, "more_body": True}

        assert post(path, endless) == 413
        assert reads == cap_reads
        assert post(path, leaves) == 499

    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow_fetch(_url: str, *, max_bytes: int):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(fetch_image, "fetch", slow_fetch)

    async def run_disc():
        queue: asyncio.Queue[dict] = asyncio.Queue()
        req = Request({"type": "http", "method": "POST", "headers": []}, queue.get)
        task = asyncio.create_task(server.fetch_remote_image(
            server.FetchImageBody(url="https://images.example.com/slow.png"), req))
        await started.wait()
        await queue.put({"type": "http.disconnect"})
        assert (await task).status_code == 499 and cancelled.is_set()

    asyncio.run(run_disc())

    # Queued /api/parse-paste cancels on disconnect and releases its slot without running.
    parse_gate, both_running, parse_started = threading.Event(), threading.Event(), []
    orig_parse = fetch_image.parse_paste_html

    def slow_parse(html, **_kw):
        parse_started.append(html)
        if len(parse_started) == 2:
            both_running.set()
        if html.startswith("hold"):
            parse_gate.wait(10)
            return []
        return orig_parse(html)

    monkeypatch.setattr(fetch_image, "parse_paste_html", slow_parse)

    async def run_parse_disc():
        q_hold = asyncio.Queue()
        req1 = Request({"type": "http", "method": "POST", "headers": []}, q_hold.get)
        req2 = Request({"type": "http", "method": "POST", "headers": []}, q_hold.get)
        t1 = asyncio.create_task(server.parse_paste(
            server.ParsePasteBody(html="hold1"), req1, server.Response()))
        t2 = asyncio.create_task(server.parse_paste(
            server.ParsePasteBody(html="hold2"), req2, server.Response()))
        assert await asyncio.to_thread(both_running.wait, 5)
        q_disc: asyncio.Queue[dict] = asyncio.Queue()
        req3 = Request({"type": "http", "method": "POST", "headers": []}, q_disc.get)
        t3 = asyncio.create_task(server.parse_paste(
            server.ParsePasteBody(html="queued"), req3, server.Response()))
        await asyncio.sleep(0.02)
        await q_disc.put({"type": "http.disconnect"})
        assert (await t3).status_code == 499
        free = 0
        while fetch_image._PARSE_SLOTS.acquire(blocking=False):
            free += 1
        fetch_image._PARSE_SLOTS.release(free)
        assert free == fetch_image.MAX_PARSE_ACTIVE - 2
        parse_gate.set()
        await asyncio.gather(t1, t2)
        assert "queued" not in parse_started

    try:
        asyncio.run(run_parse_disc())
    finally:
        parse_gate.set()


def test_parse_paste_html_preserves_order_entities_and_filters_noise():
    html = (
        "<style>.x{display:none}</style><head/><body data-x=1>"
        "<p>Café &mdash; &#128;5 &amp; Ji&rcaron;&iacute; &copy2026;</p>"
        '<p><img src="https://cdn.example.org/chart.png?size=large&copy=2026&amp;v=2"'
        ' src="https://cdn.example.org/second.png" alt="Chart" width="400"></p>'
        '<img src="https://cdn.example.org/open.gif" width="1" height="1" alt="ignored">'
        '<img src="https://cdn.example.org/emoji.svg" alt="[fire]">'
        '<div style="display:none"><img src="https://cdn.example.org/hidden.png"></div>'
        '<svg hidden/><foreignObject><div hidden/>'
        '<img src="https://cdn.example.org/in-fo.png"></div></foreignObject>'
        "<p>Closing note.</p></body>"
    )
    assert fetch_image.parse_paste_html(html, origin="https://app.example.org") == [
        {"text": "Café — €5 & Jiří ©2026;\n\n"},
        {"src": "https://cdn.example.org/chart.png?size=large&copy=2026&v=2", "alt": "Chart"},
        {"text": "\n\n[fire]\n\nClosing note."},
    ]
    # Wide & tall tables with omitted </td>/</tr> close implicitly; <template> stays a barrier.
    wide = "<table><tr>" + "<td>cell" * 300 + '</tr></table><img src="https://cdn.example.org/after.png">'
    tall = "<table>" + "<tr><td>cell" * 300 + '</table><img src="https://cdn.example.org/after.png">'
    for table in (wide, tall):
        assert fetch_image.parse_paste_html(table)[-1] == {
            "src": "https://cdn.example.org/after.png", "alt": "",
        }
    tmpl = '<ul><li>Caption<template><li><img src="https://cdn.example.org/hidden.png"></template></li></ul>'
    assert fetch_image.parse_paste_html(tmpl) == []
    # Over-depth HTML is rejected cleanly (413); unquoted trailing slashes stay intact.
    deep_hidden = (
        "<div>" * 300
        + '<div hidden></span><img src="https://cdn.example.org/hidden.png"></div>'
        + "</div>" * 300
    )
    with pytest.raises(fetch_image.FetchImageError) as exc:
        fetch_image.parse_paste_html(deep_hidden)
    assert exc.value.status == 413
    assert fetch_image.parse_paste_html("<img src=https://cdn.example.org/p.png?v=a/>") == [
        {"src": "https://cdn.example.org/p.png?v=a/", "alt": ""},
    ]
    assert fetch_image.parse_paste_html("<p>No images here</p>") == []
    # Inline white-space decides whether line breaks and spaces are kept, and is inherited.
    for style, text in (("white-space: pre-wrap", "if a:\n  b  c"),
                        ("white-space-collapse: preserve", "if a:\n  b  c"),
                        ("white-space: pre-line", "if a:\nb c"),
                        ("white-space-collapse: preserve-breaks", "if a:\nb c"),
                        ("white-space: normal", "if a: b c")):
        styled = f'<div style="{style}"><span>if a:\n  b </span><span> </span>c</div>'
        assert fetch_image.parse_paste_html(styled, include_text_only=True) == [{"text": text}]
    collapsed_pre = '<pre style="white-space: normal">a\n  b</pre>'
    assert fetch_image.parse_paste_html(collapsed_pre, include_text_only=True) == [{"text": "a b"}]
    cid = fetch_image.parse_paste_html(
        '<p>Hello</p><img src="cid:part1" alt="pic">', include_text_only=True,
    )
    assert cid == [{"text": "Hello\n\npic"}]
