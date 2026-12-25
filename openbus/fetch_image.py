"""SSRF-safe fetch of a remote image pasted from clipboard HTML."""

from __future__ import annotations

import asyncio
import io
import socket
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from ipaddress import ip_address
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

MAX_URL_LENGTH = 8192
MAX_REDIRECTS = 5
MAX_PIXELS = 40_000_000
MAX_FETCH_BYTES = 20 * 2**20
TIMEOUT_S = 10.0
# Cancelling a request cannot stop a DNS lookup or decode already running in a thread, so they
# get pools of their own rather than filling the daemon's shared executor. Each fetch holds one
# of MAX_ACTIVE slots from before its first lookup until its last worker ends, abandoned or
# not: that bounds both the threads and what all requests can buffer.
MAX_ACTIVE = 8
_RESOLVERS = ThreadPoolExecutor(MAX_ACTIVE, thread_name_prefix="image-dns")
_DECODERS = ThreadPoolExecutor(2, thread_name_prefix="image-decode")
_SLOTS = threading.BoundedSemaphore(MAX_ACTIVE)

_MIMES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
}
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_OCTET_MIMES = frozenset({"", "application/octet-stream", "binary/octet-stream"})
_HEADERS = {
    "Accept": "image/png,image/jpeg,image/webp,image/gif,*/*;q=0.5",
    "Accept-Encoding": "identity",
    "Connection": "close",
    "User-Agent": "Mozilla/5.0 (compatible; tmux-rc)",
}


class FetchImageError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _parse_url(raw: str) -> tuple[str, str, int, str, str]:
    if not raw or len(raw) > MAX_URL_LENGTH or any(c.isspace() or ord(c) < 32 for c in raw):
        raise FetchImageError(400, "invalid image URL")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise FetchImageError(400, "invalid image URL") from None
    scheme = parsed.scheme.lower()
    if (scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None):
        raise FetchImageError(400, "only public http(s) image URLs are allowed")
    resolved_port = port if port is not None else (443 if scheme == "https" else 80)
    if resolved_port not in (80, 443):
        raise FetchImageError(400, "only ports 80 and 443 are allowed")
    try:
        host = parsed.hostname.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise FetchImageError(400, "invalid image host") from None
    return scheme, host, resolved_port, parsed.path or "/", parsed.query


def _is_public(raw: str) -> bool:
    try:
        ip = ip_address(raw)
    except ValueError:
        return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if getattr(ip, "sixtofour", None) or getattr(ip, "teredo", None):
        return False
    return (
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
        and not getattr(ip, "is_site_local", False)
    )


async def _in_worker(pool: ThreadPoolExecutor, jobs: list[Future], fn, *args):
    """Run `fn` in `pool`, recorded in `jobs` so its slot outlives a cancelled wait."""
    jobs.append(pool.submit(fn, *args))
    return await asyncio.shield(asyncio.wrap_future(jobs[-1]))


async def _resolve_public(host: str, port: int, jobs: list[Future], resolve) -> list[str]:
    try:
        infos = await _in_worker(_RESOLVERS, jobs, resolve, host, port, 0, socket.SOCK_STREAM)
    except OSError:
        raise FetchImageError(502, "could not resolve image host") from None
    ips = list(dict.fromkeys(info[4][0] for info in infos if info[4]))
    if not ips:
        raise FetchImageError(502, "could not resolve image host")
    if not all(_is_public(ip) for ip in ips):
        raise FetchImageError(403, "image address is not public")
    return ips


def _too_big_dimensions() -> tuple[bytes, str, int, int]:
    raise FetchImageError(413, "image dimensions too large")


def _validate_image(data: bytes, max_bytes: int) -> tuple[bytes, str, int, int]:
    try:
        with Image.open(io.BytesIO(data)) as im:
            width, height = im.size
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                return _too_big_dimensions()
            fmt = im.format
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if fmt in _MIMES:
                return data, _MIMES[fmt], width, height
            out = io.BytesIO()
            png_im = im if im.mode in ("RGB", "RGBA", "L", "LA", "P", "1") else im.convert("RGBA")
            png_im.save(out, "PNG")
            png = out.getvalue()
    except Image.DecompressionBombError:
        raise FetchImageError(413, "image dimensions too large") from None
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
        raise FetchImageError(415, "response is not a supported image") from None
    if len(png) > max_bytes:
        raise FetchImageError(413, "image too large")
    return png, "image/png", width, height


def _check_headers(resp: httpx.Response, max_bytes: int) -> None:
    raw_len = resp.headers.get("content-length")
    if raw_len and raw_len.isdigit() and int(raw_len) > max_bytes:
        raise FetchImageError(413, "image too large")
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if encoding and encoding != "identity":
        raise FetchImageError(415, f"compressed image encoding not supported ({encoding})")
    mime = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if mime in _OCTET_MIMES:
        return
    if not mime.startswith("image/") or mime == "image/svg+xml":
        raise FetchImageError(415, f"URL is not a raster image ({mime})")


async def _read_bounded(resp: httpx.Response, max_bytes: int) -> bytes:
    _check_headers(resp, max_bytes)
    buf = bytearray()
    async for chunk in resp.aiter_bytes():
        if len(buf) + len(chunk) > max_bytes:
            raise FetchImageError(413, "image too large")
        buf += chunk
    if not buf:
        raise FetchImageError(415, "empty image response")
    return bytes(buf)


async def fetch(
    url: str,
    *,
    max_bytes: int = MAX_FETCH_BYTES,
    budget: float = TIMEOUT_S,
    resolve=socket.getaddrinfo,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes, str, int, int]:
    """Fetch a public http(s) image with DNS pinning, redirect validation and size cap."""
    cap = min(max_bytes, MAX_FETCH_BYTES)
    if not _SLOTS.acquire(blocking=False):
        raise FetchImageError(503, "too many images loading; try again")
    jobs: list[Future] = []
    try:
        async with asyncio.timeout(budget):
            data = await _download(url, cap, budget, jobs, resolve, transport)
            return await _in_worker(_DECODERS, jobs, _validate_image, data, cap)
    except TimeoutError:
        raise FetchImageError(504, "timed out fetching image") from None
    finally:
        # Jobs run one after another, so only the last can still be running.
        if jobs:
            jobs[-1].add_done_callback(lambda _: _SLOTS.release())  # at once if it has ended
        else:
            _SLOTS.release()


async def _download(
    url: str,
    cap: int,
    budget: float,
    jobs: list[Future],
    resolve,
    transport: httpx.AsyncBaseTransport | None,
) -> bytes:
    current = url
    for hops in range(MAX_REDIRECTS + 1):
        scheme, host, port, path, query = _parse_url(current)
        ips = await _resolve_public(host, port, jobs, resolve)
        default_port = 443 if scheme == "https" else 80
        bracketed = f"[{host}]" if ":" in host else host
        host_header = bracketed if port == default_port else f"{bracketed}:{port}"
        headers = {**_HEADERS, "Host": host_header}
        extensions = {"sni_hostname": host} if scheme == "https" else {}
        redirect = None
        data: bytes | None = None
        last_connect_err: Exception | None = None
        # Fresh client per hop: no cookies and no TLS/TCP connection reuse across hostnames
        # that happen to resolve to the same IP.
        async with httpx.AsyncClient(
            follow_redirects=False, trust_env=False, transport=transport,
        ) as client:
            for ip in ips[:2]:
                ip_host = f"[{ip}]" if ":" in ip else ip
                authority = ip_host if port == default_port else f"{ip_host}:{port}"
                target = f"{scheme}://{authority}{path}" + (f"?{query}" if query else "")
                try:
                    async with client.stream(
                        "GET", target, headers=headers, extensions=extensions, timeout=budget,
                    ) as resp:
                        if resp.status_code in _REDIRECTS:
                            location = (resp.headers.get("location") or "").strip()
                            if not location:
                                raise FetchImageError(502, "redirect missing location")
                            if hops >= MAX_REDIRECTS:
                                raise FetchImageError(502, "too many redirects")
                            try:
                                redirect = urljoin(current, location)
                            except ValueError:
                                raise FetchImageError(502, "invalid redirect location") from None
                        elif resp.status_code != 200:
                            raise FetchImageError(
                                502, f"image host returned HTTP {resp.status_code}")
                        else:
                            data = await _read_bounded(resp, cap)
                        last_connect_err = None
                        break
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_connect_err = exc
                    continue
                except httpx.TimeoutException:
                    raise FetchImageError(504, "timed out fetching image") from None
                except httpx.RequestError:
                    raise FetchImageError(502, "could not fetch image") from None
        if last_connect_err is not None:
            if isinstance(last_connect_err, httpx.ConnectTimeout):
                raise FetchImageError(504, "timed out fetching image")
            raise FetchImageError(502, "could not connect to image host")
        if redirect is not None:
            current = redirect
            continue
        if data is None:
            raise FetchImageError(502, "could not fetch image")
        return data
    raise FetchImageError(502, "too many redirects")
