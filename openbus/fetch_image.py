"""SSRF-safe image fetcher and clipboard-HTML parser for multimodal paste."""

from __future__ import annotations

import asyncio
import html as html_mod
import html.entities
import io
import socket
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from html.parser import HTMLParser, attrfind_tolerant, tagfind_tolerant
from ipaddress import ip_address
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, UnidentifiedImageError

MAX_URL_LENGTH = 8192
MAX_HTML_CHARS = 5 * 2**20
MAX_HTML_DEPTH = 256
MAX_REDIRECTS = 5
MAX_PIXELS = 40_000_000
MAX_FETCH_BYTES = 20 * 2**20
TIMEOUT_S = 10.0
# Dedicated pools + slot cap bound concurrent DNS lookups, downloads and Pillow decodes even
# when a client cancels mid-flight (cancelled awaits cannot stop a running worker thread).
MAX_ACTIVE = 8
MAX_PARSE_ACTIVE = 4
_RESOLVERS = ThreadPoolExecutor(MAX_ACTIVE, thread_name_prefix="image-dns")
_DECODERS = ThreadPoolExecutor(2, thread_name_prefix="image-decode")
_PARSERS = ThreadPoolExecutor(2, thread_name_prefix="paste-html")
_SLOTS = threading.BoundedSemaphore(MAX_ACTIVE)
_PARSE_SLOTS = threading.BoundedSemaphore(MAX_PARSE_ACTIVE)

_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
# The only formats Pillow may try: some others run programs (EPS starts Ghostscript), which
# no timeout here could stop. The last two are converted to PNG.
_FORMATS = (*_MIMES, "BMP", "AVIF")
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
    if (not raw or len(raw) > MAX_URL_LENGTH
            or any(c == " " or (c.isascii() and not c.isprintable()) for c in raw)):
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
    return (ip.is_global and not ip.is_private and not ip.is_loopback and not ip.is_link_local
            and not ip.is_multicast and not ip.is_reserved and not ip.is_unspecified
            and not getattr(ip, "is_site_local", False))


def _release_on_done(fut: Future, sem: threading.BoundedSemaphore, box: list) -> None:
    if fut.cancel():
        box.clear()
        sem.release()
    else:
        fut.add_done_callback(lambda _: sem.release())


async def _await_worker(fut: Future):
    wrapped = asyncio.wrap_future(fut)
    wrapped.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    return await asyncio.shield(wrapped)


async def _in_worker(pool: ThreadPoolExecutor, jobs: list[Future], fn, *args):
    jobs.append(pool.submit(fn, *args))
    return await _await_worker(jobs[-1])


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


def _too_big() -> tuple[bytes, str, int, int]:
    raise FetchImageError(413, "image dimensions too large")


def _validate_image(data: bytes, max_bytes: int) -> tuple[bytes, str, int, int]:
    try:
        with Image.open(io.BytesIO(data), formats=_FORMATS) as im:
            width, height = im.size
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                return _too_big()
            fmt = im.format
            im.verify()
        with Image.open(io.BytesIO(data), formats=_FORMATS) as im:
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


async def _read_bounded(resp: httpx.Response, max_bytes: int) -> bytes:
    raw_len = resp.headers.get("content-length")
    if raw_len and raw_len.isdigit() and int(raw_len) > max_bytes:
        raise FetchImageError(413, "image too large")
    encoding = (resp.headers.get("content-encoding") or "").strip().lower()
    if encoding and encoding != "identity":
        raise FetchImageError(415, f"compressed image encoding not supported ({encoding})")
    mime = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if mime not in _OCTET_MIMES and (not mime.startswith("image/") or mime == "image/svg+xml"):
        raise FetchImageError(415, f"URL is not a raster image ({mime})")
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
    box: list[bytes] = []
    try:
        async with asyncio.timeout(budget):
            box.append(await _download(url, cap, budget, jobs, resolve, transport))
            return await _in_worker(_DECODERS, jobs, lambda: _validate_image(box.pop(), cap))
    except TimeoutError:
        raise FetchImageError(504, "timed out fetching image") from None
    finally:
        if jobs:
            _release_on_done(jobs[-1], _SLOTS, box)
        else:
            box.clear()
            _SLOTS.release()


async def _download(
    url: str, cap: int, budget: float, jobs: list[Future],
    resolve, transport: httpx.AsyncBaseTransport | None,
) -> bytes:
    current = url
    for hops in range(MAX_REDIRECTS + 1):
        scheme, host, port, path, query = _parse_url(current)
        ips = await _resolve_public(host, port, jobs, resolve)
        default_port = 443 if scheme == "https" else 80
        bracketed = f"[{host}]" if ":" in host else host
        headers = {**_HEADERS, "Host": bracketed if port == default_port else f"{bracketed}:{port}"}
        extensions = {"sni_hostname": host} if scheme == "https" else {}
        redirect: str | None = None
        data: bytes | None = None
        last_err: Exception | None = None
        # Fresh client per hop: no cookies or TLS/TCP reuse across hostnames sharing an IP.
        async with httpx.AsyncClient(
            follow_redirects=False, trust_env=False, transport=transport,
        ) as client:
            for ip in ips[:2]:
                ip_host = f"[{ip}]" if ":" in ip else ip
                auth = ip_host if port == default_port else f"{ip_host}:{port}"
                target = f"{scheme}://{auth}{path}" + (f"?{query}" if query else "")
                try:
                    async with client.stream(
                        "GET", target, headers=headers, extensions=extensions, timeout=budget,
                    ) as resp:
                        if resp.status_code in _REDIRECTS:
                            loc = (resp.headers.get("location") or "").strip()
                            if not loc:
                                raise FetchImageError(502, "redirect missing location")
                            if hops >= MAX_REDIRECTS:
                                raise FetchImageError(502, "too many redirects")
                            try:
                                redirect = urljoin(current, loc)
                            except ValueError:
                                raise FetchImageError(502, "invalid redirect location") from None
                        elif resp.status_code != 200:
                            raise FetchImageError(
                                502, f"image host returned HTTP {resp.status_code}")
                        else:
                            data = await _read_bounded(resp, cap)
                        last_err = None
                        break
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_err = exc
                except httpx.TimeoutException:
                    raise FetchImageError(504, "timed out fetching image") from None
                except httpx.RequestError:
                    raise FetchImageError(502, "could not fetch image") from None
        if last_err is not None:
            status = 504 if isinstance(last_err, httpx.ConnectTimeout) else 502
            raise FetchImageError(status, "timed out fetching image" if status == 504
                                  else "could not connect to image host")
        if redirect is not None:
            current = redirect
            continue
        if data is None:
            raise FetchImageError(502, "could not fetch image")
        return data
    raise FetchImageError(502, "too many redirects")


_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "title", "head", "meta", "link"})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_SVG_HTML_POINTS = frozenset({"foreignobject", "desc", "title"})
_PARA_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "hr"})
_LINE_TAGS = frozenset({
    "div", "li", "tr", "table", "section", "article", "header",
    "footer", "figure", "figcaption", "dt", "dd", "ul", "ol",
})
# Inline white-space (or white-space-collapse, which Chrome copies) -> whether it is kept:
# all of it, none, or only the line breaks ("lines").
_KEEPS_SPACE = {
    **dict.fromkeys(("pre", "pre-wrap", "break-spaces", "preserve"), True),
    **dict.fromkeys(("pre-line", "preserve-breaks"), "lines"),
    **dict.fromkeys(("normal", "nowrap", "collapse"), False),
}
_DATA_MIMES = frozenset({
    "data:image/png", "data:image/jpeg", "data:image/jpg", "data:image/webp", "data:image/gif",
})
# Implied closing tags (tag -> (close_tags, scope_barriers)) so wide tables/lists without
# optional end tags do not falsely trigger MAX_HTML_DEPTH.
_SCOPE_BARRIERS = frozenset({"template", "svg", "math"})
_AUTO_CLOSE = {
    "td": (frozenset({"td", "th"}), frozenset({"tr", "table"})),
    "th": (frozenset({"td", "th"}), frozenset({"tr", "table"})),
    "tr": (frozenset({"tr"}), frozenset({"table"})),
    "li": (frozenset({"li"}), frozenset({"ul", "ol"})),
    "dt": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "dd": (frozenset({"dt", "dd"}), frozenset({"dl"})),
    "p": (frozenset({"p"}), frozenset({"table", "td", "th", "li", "blockquote", "div"})),
}


def _css_val(val: str) -> str:
    s = val.strip().lower()
    return s[:-10].strip() if s.endswith("!important") else s


def _is_tiny_dim(val: str | None) -> bool:
    if val is None:
        return False
    s = _css_val(val)
    s = s[:-2].strip() if s.endswith("px") else s
    try:
        return 0 <= float(s) <= 2
    except ValueError:
        return False


def _usable_image_src(src: str, origin: str) -> bool:
    low = src.lower()
    if low.startswith(("http://", "https://")):
        try:
            return not urlsplit(src).path.lower().endswith(".svg")
        except ValueError:
            return False
    if low.startswith("data:image/"):
        return low.split(",", 1)[0].split(";", 1)[0].strip() in _DATA_MIMES
    return bool(origin and origin.lower().startswith(("http://", "https://"))
                and src.startswith(f"blob:{origin}/"))


def _unescape_attr(val: str) -> str:
    """WHATWG attribute entity decoding (Python 3.12 HTMLParser decodes &copy=2026)."""
    if "&" not in val:
        return val
    parts = val.split("&")
    out = [parts[0]]
    for part in parts[1:]:
        if part.startswith("#"):
            out.append(html_mod.unescape("&" + part))
            continue
        i = 0
        while i < len(part) and part[i].isascii() and part[i].isalnum():
            i += 1
        if i and i < len(part) and part[i] == ";" and part[:i + 1] in html.entities.html5:
            out.append(html.entities.html5[part[:i + 1]] + part[i + 1:])
        elif i and (i == len(part) or part[i] != "=") and part[:i] in html.entities.html5:
            out.append(html.entities.html5[part[:i]] + part[i:])
        else:
            out.append("&" + part)
    return "".join(out)


def _raw_attrs(starttag: str, fallback: list[tuple[str, str | None]]) -> dict[str, str]:
    """Extract first occurrence of each attribute with browser-compatible entity decoding."""
    out: dict[str, str] = {}
    head = tagfind_tolerant.match(starttag, 1) if starttag.startswith("<") else None
    if head:
        k, end = head.end(), len(starttag) - 1
        while k < end:
            m = attrfind_tolerant.match(starttag, k, end)
            if not m:
                break
            name, rest, val = m.group(1).lower(), m.group(2), m.group(3)
            if not rest:
                val = ""
            elif val[:1] in ("'", '"') and val[:1] == val[-1:]:
                val = val[1:-1]
            out.setdefault(name, _unescape_attr(val))
            k = m.end()
        return out
    for k, v in fallback:
        out.setdefault(k.lower(), "" if v is None else v)
    return out


class _PasteParser(HTMLParser):
    def __init__(self, origin: str):
        super().__init__(convert_charrefs=True)
        self.origin, self.parts, self.chunks = origin, [], []
        self.started, self.line_start, self.ends_space, self.pending = False, True, False, 0
        self.stack: list[list] = []  # frames: tag, hidden, pre, child_foreign, cell_count

    def _hidden(self) -> bool:
        return bool(self.stack and self.stack[-1][1])

    def _in_pre(self) -> bool | str:
        return self.stack[-1][2] if self.stack else False

    def _rstrip_chunks(self) -> None:
        while self.chunks:
            trimmed = self.chunks[-1].rstrip(" \t")
            if trimmed:
                self.chunks[-1] = trimmed
                break
            self.chunks.pop()
        self.ends_space = False

    def _flush_breaks(self) -> None:
        if self.started and self.pending:
            self._rstrip_chunks()
            self.chunks.append("\n" * self.pending)
            self.pending, self.line_start, self.ends_space = 0, True, False

    def _flush_text(self) -> None:
        if not self.chunks:
            return
        text = "".join(self.chunks)
        self.chunks.clear()
        self.ends_space = False
        if text and (text.strip() or "\n" in text):
            self.parts.append({"text": text})

    def _emit(self, chunk: str) -> None:
        if self._hidden():
            return
        clean = (chunk.replace("\u200b", "").replace("\u00a0", " ")
                 .replace("\r\n", "\n").replace("\r", "\n"))
        if not clean:
            return
        if self._in_pre() == "lines":  # pre-line: every break kept, spaces collapsed as usual
            for i, line in enumerate(clean.split("\n")):
                self.pending += bool(i and self.started)
                self._collapse(line)
            return
        if self._in_pre():
            self._flush_breaks()
            self.chunks.append(clean)
            self.started, self.line_start = True, clean.endswith("\n")
            self.ends_space = clean.endswith(" ")
            return
        self._collapse(clean)

    def _collapse(self, clean: str) -> None:
        """Add text as normal white-space shows it: each run of spaces one."""
        if not clean:
            return
        core = " ".join(clean.split())
        lead = " " if clean[0] in " \t\n" else ""
        trail = " " if clean[-1] in " \t\n" and core else ""
        collapsed = lead + core + trail
        if collapsed == " " and (self.line_start or self.pending or self.ends_space):
            return
        self._flush_breaks()
        if (self.line_start or self.ends_space) and collapsed.startswith(" "):
            collapsed = collapsed[1:]
        if collapsed:
            self.chunks.append(collapsed)
            self.started, self.line_start = True, False
            self.ends_space = collapsed.endswith(" ")

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            self.handle_endtag("head")
        elif rule := _AUTO_CLOSE.get(tag):
            close_set, barriers = rule
            for i in range(len(self.stack) - 1, -1, -1):
                cur = self.stack[i][0]
                if cur in close_set:
                    self.handle_endtag(cur)
                    break
                if cur in barriers or cur in _SCOPE_BARRIERS:
                    break
        attrs = _raw_attrs(self.get_starttag_text() or "", attrs_list)
        styles = {
            k.strip().lower(): _css_val(v)
            for d in attrs.get("style", "").split(";") if ":" in d
            for k, v in (d.split(":", 1),)
        }
        hide = (self._hidden() or tag in _SKIP_TAGS or "hidden" in attrs
                or styles.get("display") == "none" or styles.get("visibility") == "hidden")
        if tag == "br":
            if not hide and self.started:
                self.pending = min(self.pending + 1, 2)
            return
        if tag == "img":
            w = attrs["width"] if "width" in attrs else styles.get("width")
            h = attrs["height"] if "height" in attrs else styles.get("height")
            if hide or _is_tiny_dim(w) or _is_tiny_dim(h):
                return
            src, alt = attrs.get("src", "").strip(), attrs.get("alt", "").strip()
            if _usable_image_src(src, self.origin):
                self._flush_breaks()
                self._flush_text()
                self.parts.append({"src": src, "alt": alt})
                self.started, self.line_start = True, False
            elif alt:
                self._emit(alt)
            return
        if not hide:
            if tag in _PARA_TAGS and self.started:
                self.pending = max(self.pending, 2)
            elif tag in _LINE_TAGS and self.started:
                self.pending = max(self.pending, 1)
            if tag in ("td", "th"):
                for frame in reversed(self.stack):
                    if frame[0] == "tr":
                        if frame[4] and self.started and not self.pending:
                            self.chunks.append("\t")
                            self.ends_space = False
                        frame[4] += 1
                        break
        if tag not in _VOID_TAGS:
            if len(self.stack) >= MAX_HTML_DEPTH:
                raise FetchImageError(413, "pasted HTML too deeply nested")
            foreign = tag in ("svg", "math") or (bool(self.stack) and self.stack[-1][3])
            space = styles.get("white-space-collapse") or styles.get("white-space")
            in_pre = _KEEPS_SPACE.get(space, self._in_pre() or tag == "pre")
            self.stack.append([tag, hide, in_pre, foreign and tag not in _SVG_HTML_POINTS, 0])

    def handle_startendtag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        foreign = tag in ("svg", "math") or (bool(self.stack) and self.stack[-1][3])
        self.handle_starttag(tag, attrs_list)
        if foreign and tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self._hidden() and self.started:
            if tag in _PARA_TAGS:
                self.pending = max(self.pending, 2)
            elif tag in _LINE_TAGS:
                self.pending = max(self.pending, 1)
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def finish(self) -> list[dict[str, str]]:
        self.close()
        self._rstrip_chunks()
        self._flush_text()
        return self.parts


def parse_paste_html(
    html: str, *, origin: str = "", include_text_only: bool = False,
) -> list[dict[str, str]]:
    """Extract ordered text and raster-image parts from clipboard HTML."""
    if not html or (not include_text_only and "<img" not in html.lower()):
        return []
    parser = _PasteParser(origin)
    parser.feed(html)
    parts = parser.finish()
    return parts if (include_text_only or any("src" in p for p in parts)) else []


async def parse_paste_async(
    html: str, *, origin: str = "", include_text_only: bool = False,
) -> list[dict[str, str]]:
    """Run parse_paste_html in a dedicated bounded worker pool."""
    if not _PARSE_SLOTS.acquire(blocking=False):
        raise FetchImageError(503, "too many pastes in progress; try again")
    box = [html]
    fut = _PARSERS.submit(
        lambda: parse_paste_html(box.pop(), origin=origin, include_text_only=include_text_only),
    )
    try:
        return await _await_worker(fut)
    finally:
        _release_on_done(fut, _PARSE_SLOTS, box)
