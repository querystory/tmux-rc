"""Markdown in scratch: a .md file under /scratch/ opens as a page, rendered on the server
with the extensions our internal docs site (MkDocs Material) uses, so a doc reads the same
in both, and GitHub's `> [!NOTE]` callouts work too (docs/design/scratch-markdown.md).

Raw HTML passes through: the page is sandboxed like every scratch page, where an agent
could publish any HTML and script anyway. Nothing that reads other files (snippets) is
on, since the renderer runs in the daemon."""

import os
import re
from functools import lru_cache
from html import escape, unescape
from pathlib import Path
from urllib.parse import parse_qs, quote

import anyio
import markdown
from markdown.blockprocessors import BlockProcessor
from markdown.extensions import Extension
from markdown.preprocessors import Preprocessor
from pygments.formatters import HtmlFormatter
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse, Response
from starlette.staticfiles import StaticFiles

_PAGE = Path(__file__).resolve().parent / "scratch_markdown.html"
MERMAID = "/m/vendor/mermaid.min.js"  # the vendored build, under the app's static dir
# The app's colours, its account chip so the gallery's cards wear the same one, its filter
# bar so the gallery's is the app's, and its rule against iOS text autosizing (which boosts
# text after a rotation and keeps it).
_TOKENS = re.compile(r"^(?::root(?:\.light)? \{.*?^\}"
                     r"|\.(?:acct-(?:badge|dot)|find-(?:bar|row))\b[^\n]*"
                     r"|html \{[^\n]*text-size-adjust[^\n]*)",
                     re.MULTILINE | re.DOTALL)
_CALLOUT = re.compile(r"^ {0,3}> ?\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\] *$",
                      re.IGNORECASE | re.MULTILINE)
_QUOTED = re.compile(r" {0,3}> ?")
_ITEM = re.compile(r"(?:[-*+]|\d+\.) ")
# As on GitHub (CommonMark), only a list numbered from 1 interrupts text: "2026. was" stays.
_INTERRUPT = re.compile(r"(?:[-*+]|1\.) +\S")
# GitHub's CAUTION is red, Material's caution orange: it becomes a danger titled Caution.
_ADMONITION = {"caution": 'danger "Caution"'}
# Highlighting is done here, so the page carries Pygments' classes for both themes, each
# scoped to its own: a token one style colours and the other leaves alone must not leak.
_PYGMENTS = (HtmlFormatter(style="github-dark").get_style_defs(":root:not(.light) .highlight")
             + "\n"
             + HtmlFormatter(style="default").get_style_defs(".light .highlight"))


def tokens(style: Path) -> str:
    """The app's colour tokens (and its no-text-autosizing rule) from its stylesheet, for a
    scratch page to inline: sandboxed, it cannot count on a credentialed stylesheet load
    behind the front door."""
    return "\n".join(_TOKENS.findall(style.read_text()))


class _Callouts(BlockProcessor):
    """GitHub's `> [!NOTE]` callout, handed back to the parser as the `!!! note` admonition
    it mirrors. A block processor, so it sees what Markdown parses (inside a markdown="1"
    container too) and never code or literal HTML, which are stashed by then."""

    def test(self, _parent, block):
        return bool(_CALLOUT.search(block))

    def run(self, _parent, blocks):
        block = blocks.pop(0)
        m = _CALLOUT.search(block)
        lines = block[m.end():].split("\n")[1:]
        n = next((i for i, line in enumerate(lines) if not _QUOTED.match(line)), len(lines))
        body = "".join("\n    " + _QUOTED.sub("", line, count=1) for line in lines[:n])
        kind = m[1].lower()
        admonition = f"!!! {_ADMONITION.get(kind, kind)}{body}"
        blocks[:0] = [b for b in (block[:m.start()].rstrip(), admonition, "\n".join(lines[n:]))
                      if b.strip()]


class _Lists(Preprocessor):
    """A list straight under a line of text, as GitHub starts it: Python-Markdown wants a
    blank line first, so it gets one. Runs once fences and raw HTML are stashed (20)."""

    def run(self, lines):
        out, listed = [], False  # listed: in a list's lines, its lazy continuations too
        for line in lines:
            if not listed and out and out[-1].strip() and _INTERRUPT.match(line):
                out.append("")
            starts = not out or not out[-1].strip()  # an item here starts a list
            listed = (bool(line.strip()) and not line.startswith("#")  # a heading ends one
                      and (listed or (starts and bool(_ITEM.match(line)))))
            out.append(line)
        return out


class _GitHub(Extension):
    def extendMarkdown(self, md):  # noqa: N802 - Python-Markdown's name
        md.preprocessors.register(_Lists(md), "github_lists", 15)
        md.parser.blockprocessors.register(_Callouts(md.parser), "github_callouts", 21)


def _mermaid(source, *_args, **_kwargs):
    """A ```mermaid fence, as the <pre class="mermaid"> mermaid.js draws in the browser."""
    return f'<pre class="mermaid">{escape(source)}</pre>'


_EXTENSIONS = ["tables", "attr_list", "md_in_html", "footnotes", "def_list", "sane_lists",
               "toc", "admonition", "pymdownx.details", "pymdownx.superfences",
               "pymdownx.highlight", "pymdownx.tasklist", _GitHub()]
_CONFIG = {"toc": {"permalink": "¶"},
           "pymdownx.superfences": {"custom_fences": [
               {"name": "mermaid", "class": "mermaid", "format": _mermaid}]}}


def convert(source: str) -> tuple[markdown.Markdown, str]:
    md = markdown.Markdown(extensions=_EXTENSIONS, extension_configs=_CONFIG)
    return md, md.convert(source)


@lru_cache(maxsize=64)
def _render(path: str, *_version: int) -> tuple[str, str, str | None]:
    source = Path(path).read_text(errors="replace")
    md, html = convert(source)
    return source, html, unescape(md.toc_tokens[0]["name"]) if md.toc_tokens else None


def render(path: Path) -> tuple[str, str, str | None]:
    """The file's Markdown, its HTML and its first heading (None without one), kept until
    the file changes."""
    st = path.stat()
    return _render(str(path), st.st_mtime_ns, st.st_ctime_ns, st.st_size)


# A link off the site leaves the app as the app's own do (a tab: iOS hands a github.com one
# to the GitHub app) instead of loading in the viewer's frame, where it can't run (its
# sandbox lets it open tabs that escape it). A link within the site stays in the frame.
# iOS text autosizing, which boosts text after a rotation to landscape and keeps it on the
# way back, stays off in an agent's page too (the app's own rule, as tokens inlines it).
OUT = (b'<style>html { -webkit-text-size-adjust: 100%; text-size-adjust: 100%; }</style>'
       b'<script>addEventListener("click", (e) => { const a = e.target.closest?.("a[href]");'
       b' if (a && !a.target && /^https?:$/.test(a.protocol) && a.host !== location.host)'
       b' a.target = "_blank"; }, true);'
       # In the app's viewer, where the page is: a reload for its update keeps it (app.js).
       b' addEventListener("scroll", () => parent.postMessage({ scrolled: scrollY }, "*"));'
       b' addEventListener("message", (e) => e.source === parent'
       b' && typeof e.data?.scroll === "number" && scrollTo(0, e.data.scroll));'
       # And what is selected, for its Quote chip, once settled: dragging a handle changes it
       # many times, and a tap on the chip may clear it before the tap lands. Only to the
       # app, at its URL's origin (the sandboxed document's own is opaque): a site framing
       # the page learns nothing of it.
       b' { let t; document.addEventListener("selectionchange", () => { clearTimeout(t); t ='
       b' setTimeout(() => parent.postMessage({ selected: String(getSelection()).slice(0, 4096) },'
       b' location.origin), 300); }); }</script>')


async def _out(response: Response) -> Response:
    """An HTML page as served, with OUT after it (where a parser takes it into the body, so
    the page's doctype still leads). Anything else as it was."""
    if not (response.status_code in (200, 202)
            and response.headers.get("content-type", "").startswith("text/html")):
        return response
    body = getattr(response, "body", None)
    if body is None:  # a file on disk
        body = await anyio.to_thread.run_sync(Path(response.path).read_bytes)
    headers = {k: v for k, v in response.headers.items() if k != "content-length"}
    return Response(body + OUT, response.status_code, headers)


def page(path: Path, web: Path, notice: tuple[str, str] | None = None, app: str = "/",
         raw: str = "?raw") -> str:
    """The whole page for `path`: its HTML in a readable column on the app's colours (from
    `web`, the app's static dir), the Markdown kept for copying, mermaid.js loaded only
    when there is a diagram to draw, and `notice` (scratch.bar: its label for the tab, and
    the bar) while the page is being updated. Its icon and mermaid.js load from `app`, the
    app's static files' URL, and its Source link is `raw` (scratch.export: both relative)."""
    source, body, title = render(path)
    label, notice = notice or ("", "")
    title = f"{label} · {title or path.stem}" if label else title or path.stem
    script = (f'<script src="{app}{MERMAID.removeprefix("/")}"></script>'
              if 'class="mermaid"' in body else "")
    return (_PAGE.read_text().replace("/*tokens*/", tokens(web / "m" / "style.css"))
            .replace("<!--app-->", app).replace("<!--raw-->", escape(raw))
            .replace("/*pygments*/", _PYGMENTS).replace("<!--title-->", escape(title))
            .replace("<!--source-->", escape(source))
            .replace("<!--notice-->", notice).replace("<!--mermaid-->", script)
            .replace("<!--body-->", body))


CHANGED = b"x-scratch-changed"  # when the file served last did, for a Dive (dive.Gate)
ARCHIVE = ".archive"  # scratch's archived folders: hidden, like any dot folder
# A 1x1 and a 2x1 GIF: a placeholder's ask answered "no change" and "reload" (Files).
PIXEL = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c"
                      "00000000010001000002024401003b")
WIDE = PIXEL[:6] + b"\x02" + PIXEL[7:]


IMMUTABLE = "private, max-age=31536000, immutable"  # for the browser alone (server.no_cache)


class Files(StaticFiles):
    """scratch's files, with a .md served as its page (`?raw` for the file itself), a
    folder's index.md as its index when it has no index.html, and, while it has neither,
    what `pending` makes of the folder's name (scratch.placeholder), as 202 Accepted:
    an agent checking for a 200 is not told its page is there; while `updating` says the
    folder is being revised (scratch.bar), its .md pages wear that bar. `?download=1` saves
    the page (a .md one rendered) as a file named after its folder. Anything hidden (a .git,
    an .env) is not part of the page, as in the gallery, and is not served. An archived
    folder (in ARCHIVE) is served at ARCHIVE/<name>/, where the Archived gallery links it,
    and at its old link while no folder has taken that name since, so links handed out keep
    working. Which tree answers is decided by the folder alone: a page never mixes files of
    an archived folder and a new one of the same name."""

    def __init__(self, *, web: Path, pending=lambda _name: None, updating=lambda _name: None,
                 archive: bool = True, **kwargs):
        super().__init__(**kwargs)
        self.web, self.pending, self.updating, self.archive = web, pending, updating, archive

    async def check_config(self):
        """A folder not there yet, or a file where it should be (notes): each lookup 404s
        until it is one."""

    def lookup_path(self, path):
        if not os.path.isdir(self.directory):
            return "", None
        parts = Path(path).parts
        archived = self.archive and parts[:1] == (ARCHIVE,)
        if any(part.startswith(".") for part in parts[archived:]):  # a .. too: the CSP goes
            return "", None  # by the URL's normalized path, which a .. could take elsewhere
        if parts and self.archive and not archived \
                and not os.path.lexists(Path(self.directory, parts[0])):
            path = f"{ARCHIVE}/{path}"  # archived, or nothing: its old link still serves
        full, st = super().lookup_path(path)
        if st is None and Path(path).name == "index.html":
            full, st = super().lookup_path(path.removesuffix("html") + "md")
        # Hidden is judged where the file is (StaticFiles resolves links), so no link reaches one.
        inside = Path(os.path.relpath(full, os.path.realpath(self.directory))).parts if st else ()
        skip = self.archive and inside[:1] == (ARCHIVE,)
        return ("", None) if any(p.startswith(".") for p in inside[skip:]) else (full, st)

    async def get_response(self, path, scope):
        response = await self._response(path, scope)
        query = parse_qs(scope["query_string"].decode())
        if "download" not in query:
            ranged = any(k == b"range" for k, _ in scope["headers"])  # a FileResponse's own
            st = getattr(response, "stat_result", None)  # a thumbnail by its version
            if (st and response.status_code == 200 and query.get("v") == [str(st.st_mtime)]
                    and Path(response.path).name == "thumb.webp"):  # (scratch._thumb)
                response.headers["cache-control"] = IMMUTABLE
            return response if ranged else await _out(response)
        if response.status_code == 202:  # nothing to save yet (a placeholder): stay on the app
            return Response(status_code=204)
        name = quote(path.removeprefix(ARCHIVE + "/").split("/")[0])  # the page's folder
        html = response.headers.get("content-type", "").startswith("text/html")  # a .md's too
        ext = ".html" if html else Path(getattr(response, "path", "")).suffix  # a PDF stays one
        response.headers["content-disposition"] = f"attachment; filename*=UTF-8''{name}{ext}"
        return response

    async def _response(self, path, scope):
        seen = parse_qs(scope["query_string"].decode()).get("seen")
        folder = "/" not in path.removeprefix(ARCHIVE + "/")  # a folder's own URL
        if seen and folder:  # a placeholder or bar asking: wide says reload
            wait = await anyio.to_thread.run_sync(lambda: self.pending(path) or self.updating(path))
            same = wait == ("", "") or (wait and f'const SEEN = "{seen[0]}";' in "".join(wait))
            return Response(PIXEL if same else WIDE, media_type="image/gif")
        try:
            response = await super().get_response(path, scope)
        except HTTPException as e:
            wait = e.status_code == 404 and folder and await anyio.to_thread.run_sync(
                self.pending, path)
            if not wait:
                raise
            return HTMLResponse(wait, status_code=202,  # `curl -f` and .ok pass a 202
                                headers={"Retry-After": "5", "X-Scratch-Pending": "1"})
        file, st = Path(getattr(response, "path", "")), getattr(response, "stat_result", None)
        changed = {CHANGED.decode(): str(st.st_mtime)} if st else {}
        response.headers.update(changed)
        if file.suffix != ".md":
            return response
        if "raw" in parse_qs(scope["query_string"].decode(), keep_blank_values=True):
            response.headers["content-type"] = "text/plain; charset=utf-8"
            return response
        parts = Path(os.path.relpath(file, self.directory)).parts  # a folder's page, not loose
        n = 1 + (parts[0] == ARCHIVE)  # an archived one's folder is ARCHIVE/<name>
        return HTMLResponse(await anyio.to_thread.run_sync(lambda: page(
            file, self.web, self.updating("/".join(parts[:n])) if len(parts) > n else None)),
            headers=changed)
