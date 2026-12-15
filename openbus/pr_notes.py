"""What a Pull requests card says beyond the PR's state: the opening of its body, how to check
it by hand, its screenshots, and the scratch pages about it. Images are fetched and pages read
on one background thread when a page asks; the images stay on disk until the body changes."""
from __future__ import annotations

import hashlib
import io
import itertools
import json
import logging
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from PIL import Image

from . import scratch
from .pr_titles import PAGE, read_prs
from .stale import _path, _save

logger = logging.getLogger(__name__)
SAID = 200  # characters of the opening, or of the test line, at most
RETRY = 900  # seconds before what failed is tried again
SHOTS, SHOT_BYTES = 4, 12_000_000  # screenshots kept of a PR, and the largest image
CI_SHOTS = "<!-- screenshots-diff -->"  # heads the comment of the CI run that shot the app twice
COMMENTS = "comments(last: 40) { nodes { author { __typename } body } }"
SHOT_WIDTH = 900  # as shown opened in place; a screenshot is often several times that
ROLL_UP = 20  # a scratch page naming more PRs than this is a list of them, about none
# A Test line with one of these is a command or a suite: not something to do on a phone.
COMMANDS = {"make", "pytest", "npm", "pnpm", "yarn", "npx", "ruff", "mypy", "tsc", "eslint", "ci",
            "lint", "cargo", "terraform", "mkdocs", "asserts"}
SUITES = ("uv run", "go test", "unit test", "test suite", "tests pass", "test pass", "tests/",
          "test_", "_test.", ".test.")
BOOKKEEPING = ("stacked on", "depends on", "closes ", "fixes #", "part of #", "builds on #",
               "follow-up to #", "supersedes #", "generated with", "test:", "screenshots", "[!")
TEST_HEADS = ("how to test", "test plan", "testing plan", "testing", "to test", "tests", "test",
              "verification", "verify", "verified")


def _plain(line: str) -> str:
    """A Markdown line without its list, heading and emphasis marks."""
    line = line.strip().lstrip("#>*-+ ").replace("**", "").replace("__", "")
    for box in ("[ ] ", "[x] ", "[X] "):
        line = line.removeprefix(box)
    return line.strip()


def _unlinked(text: str) -> str:
    """Markdown links as their words, and images gone."""
    out = ""
    while (at := text.find("](")) >= 0 and (end := text.find(")", at)) >= 0 \
            and (start := text.rfind("[", 0, at)) >= 0:
        image = text[start - 1:start] == "!"
        out += text[:start - 1] if image else text[:start] + text[start + 1:at]
        text = text[end + 1:]
    return (out + text).strip()


def _sentence(text: str) -> str:
    """The first sentence, cut at SAID characters."""
    ends = (at for at in range(1, len(text) - 1) if text[at] == " " and text[at - 1] in ".?!"
            and not text[at + 1].islower())  # "e.g. a bed" goes on
    text = text[:next(ends, None)]
    return text if len(text) <= SAID else text[:SAID - 3].rsplit(" ", 1)[0] + "…"


def opening(body: str, title: str) -> str:
    """The first sentence the body says for itself: past headings, comments, images, tables,
    code, and lines of template or bookkeeping ("Stacked on #7"). The title when it has none."""
    said, skipping = [], ""
    for raw in body.splitlines():
        line = raw.strip()
        if skipping:
            skipping = "" if skipping in line else skipping
            continue
        if line.startswith("```"):
            skipping = "```"
        elif line.startswith("<!--") and "-->" not in line:
            skipping = "-->"
        prose = line and line[0] not in "#<|!`" and set(line) - set("-=* ") \
            and not _plain(line).lower().startswith(BOOKKEEPING)
        if prose:
            said.append(_unlinked(_plain(line)))
        elif said:
            break
    return _sentence(" ".join(said)) or title


def test_line(body: str) -> str:
    """What to check by hand, in a sentence: the body's "Test:" line, or the opening of its test
    section; "" when it has neither, or that is only a command or a suite."""
    lines = [x for x in body.splitlines() if "Generated with" not in x]
    for i, line in enumerate(lines):
        text = _plain(line)
        head = next((h for h in TEST_HEADS if text.lower().startswith(h)), None)
        rest = text[len(head):].lstrip() if head else ""
        heading = line.lstrip().startswith("#") and bool(head) and not rest[:1].isalpha()
        if not head or not (heading or rest.startswith(":")):
            continue
        said = [rest[1:].strip()] if rest.startswith(":") and rest[1:].strip() else []
        after = itertools.dropwhile(lambda x: not x.strip() or x.lstrip().startswith("```"),
                                    lines[i + 1:]) if not said else iter(lines[i + 1:])
        for more in after:
            listed = more.lstrip().startswith(("- ", "* ", "+ ", "#", "```", "|"))
            if not more.strip() or (said and listed):
                break
            said.append(_plain(more))
        text = " ".join(said)
        words = {w.strip("`.,;:()").lower() for w in text.split()}
        by_hand = not words & COMMANDS and not any(s in text.lower() for s in SUITES)
        return _sentence(_unlinked(text)) if by_hand else ""
    return ""


class _Images(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        src = dict(attrs).get("src") if tag == "img" else None
        if src and src not in self.found:
            self.found.append(src)


def _bytes(src: str) -> bytes | None:
    """An image a PR body shows, as GitHub renders it: from GitHub's own hosts and nowhere
    else (it proxies the rest). A file in a private repository comes through its API."""
    url = urlsplit(src)
    host = url.hostname or ""
    if url.scheme != "https" or not (host == "github.com" or host.endswith(
            ".githubusercontent.com")):
        return None
    _, *parts = unquote(url.path).split("/")
    try:
        if host == "github.com" and parts[2:3] in (["raw"], ["blob"]) and len(parts) > 4:
            at = f"repos/{parts[0]}/{parts[1]}/contents/{quote('/'.join(parts[4:]))}"
            return subprocess.run(
                ["gh", "api", f"{at}?ref={quote(parts[3], safe='')}",
                 "-H", "Accept: application/vnd.github.raw"],
                capture_output=True, timeout=30, check=True).stdout
        with urllib.request.urlopen(src, timeout=20) as got:
            return got.read(SHOT_BYTES + 1)
    except (OSError, ValueError, subprocess.SubprocessError, urllib.error.URLError):
        return None


def moved(comment: str) -> list[dict]:
    """The screenshots a CI comment (scripts/screenshots_diff.py) says the PR moved, largest
    change first: {name, change, and the links of its images: before, after, diff}."""
    found, images = [], {}
    for line in comment.splitlines():
        name, *cells = (c.strip() for c in line.strip().strip("|").split("|"))
        if len(cells) == 1 and "---" not in name and name != "shot":
            change, _, noise = cells[0].partition("% ")
            share = change.rstrip("%")
            number = float(share) if share.replace(".", "", 1).isdigit() else 100.0
            if number and not noise:
                word = f"{share}% changed" if number < 100 else change.partition(" ")[0]
                found.append((number, {"name": name, "change": word.replace("size", "resized")}))
        elif len(cells) == 3 and "<img" in line:
            images[name] = [c.partition('src="')[2].partition('"')[0] for c in cells]
    found.sort(key=lambda shot: -shot[0])
    return [{**shot, **dict(zip(("before", "after", "diff"), images.get(shot["name"], ("",) * 3),
                                strict=True))} for _, shot in found]


def named(text: str) -> set[str]:
    """The PRs a page links, as "owner/name#8", lowercase."""
    out = set()
    for at in text.split("https://github.com/")[1:]:
        owner, _, rest = at[:200].partition("/")
        repo, _, rest = rest.partition("/")
        digits = "".join(itertools.takewhile(str.isdecimal, rest.removeprefix("pull/")))
        if rest.startswith("pull/") and digits:
            out.add(f"{owner}/{repo}#{digits}".lower())
    return out


class Notes:
    """add() only reads what is kept and queues what is missing."""

    def __init__(self, root: Path | None = None):
        self.root = root  # scratch's folder
        self.shots = _path("pr-shots")
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pr-notes")
        self._working = None
        self._stopping = threading.Event()
        self._later: dict[str, float] = {}  # PR -> when to try again, after a failure
        self._read: dict[Path, tuple[float, set[str]]] = {}  # scratch page -> (mtime, its PRs)
        self._pages: dict[str, list[dict]] = {}  # PR -> the pages about it
        try:
            self._kept = json.loads(_path("pr-notes.json").read_text())
        except (OSError, ValueError):
            self._kept = {}

    def close(self) -> None:
        self._stopping.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def add(self, cards: list[dict], prs: dict) -> None:
        """Each open card's `what`, `test`, `shots`, `pages`, from `prs`' bodies and what is
        kept. `shots` are {by: ci or author, count, images}, None when neither shows any:
        `by` ci with no image means it ran and nothing moved."""
        todo = []
        for card in cards:
            if card["state"] == "merged":
                continue
            key = f"{card['repo']}#{card['number']}".lower()
            f = prs[card["repo"].lower(), card["number"]]
            kept = self._kept.get(key) or {}
            card.update({"what": opening(f["body"], f["title"]), "test": test_line(f["body"]),
                         "shots": kept.get("shots"), "pages": self._pages.get(key, [])})
            # CI comments as its checks end, and again on each push.
            at = [hashlib.sha256(f["body"].encode()).hexdigest(), f["head"], f["ci"]]
            if kept.get("at") != at and card["group"] != "parked" \
                    and time.time() >= self._later.get(key, 0):
                todo.append((key, at, f))
        if self._working is None or self._working.done():
            try:
                self._working = self._pool.submit(self._work, todo, {
                    f"{f['repo']}#{f['number']}".lower() for f in prs.values()})
            except RuntimeError:  # shut down
                pass

    def _work(self, todo: list[tuple], known: set[str]) -> None:
        try:
            self._find_pages()
            for at in range(0, len(todo), PAGE):
                batch = todo[at:at + PAGE]
                said = read_prs([(f["repo"], f["number"]) for _, _, f in batch], COMMENTS, PAGE,
                                self._stopping)
                for key, stamp, f in batch:
                    if self._stopping.is_set():
                        return
                    pr = said.get((f["repo"], f["number"]))
                    shots = pr and self._shots(f, pr["comments"]["nodes"])
                    if shots is None:
                        self._later[key] = time.time() + RETRY
                    else:
                        self._keep(key, {"at": stamp, "shots": shots or None}, known)
        except Exception:
            logger.warning("pull request notes failed", exc_info=True)

    def _keep(self, key: str, note: dict, known: set[str]) -> None:
        """Keep a note, dropping those of PRs finished since and the images nothing shows."""
        self._kept = {**{k: n for k, n in self._kept.items() if k in known}, key: note}
        _save("pr-notes.json", self._kept)
        used = {image.get(side) for n in self._kept.values() for image in (
            n["shots"] or {"images": ()})["images"] for side in ("before", "after", "diff")}
        for file in self.shots.glob("*"):
            if file.name not in used:
                file.unlink(missing_ok=True)

    def _shots(self, f: dict, comments: list[dict]) -> dict | None:
        """The PR's screenshots: those CI says moved, else the ones its author put in the body;
        {} for neither, None when GitHub can't be read. Anyone can write the marker, so only a
        bot's comment is CI's."""
        ci = [c["body"] for c in comments if c["body"].startswith(CI_SHOTS)
              and (c["author"] or {}).get("__typename") == "Bot"]
        if ci:
            found = moved(ci[-1])
            images = [{**shot, **{side: self._image(shot[side])
                                  for side in ("before", "after", "diff")}}
                      for shot in found[:SHOTS]]
            return {"by": "ci", "count": len(found),
                    "images": [i for i in images if i["after"] or i["before"]]}
        if "<img" not in f["body"] and "![" not in f["body"]:
            return {}
        ref = (f["repo"], f["number"])  # GitHub signs a private image's link for minutes only
        html = read_prs([ref], "bodyHTML", PAGE, self._stopping).get(ref)
        if html is None:
            return None
        parser = _Images()
        parser.feed(html["bodyHTML"])
        images = [{"after": name} for src in parser.found[:SHOTS] if (name := self._image(src))]
        return {"by": "author", "count": len(images), "images": images} if images else {}

    def _image(self, src: str) -> str | None:
        """Fetch an image and keep it, as wide as the page shows it; its file name."""
        data, drawn = (src and _bytes(src)) or b"", io.BytesIO()
        try:
            with Image.open(io.BytesIO(data if len(data) <= SHOT_BYTES else b"")) as image:
                image.thumbnail((SHOT_WIDTH, 20 * SHOT_WIDTH))
                image.convert("RGBA").save(drawn, "WEBP", quality=80)
        except (OSError, ValueError, Image.DecompressionBombError):
            return None  # gone, too large, or no image
        name = hashlib.sha256(drawn.getvalue()).hexdigest()[:20] + ".webp"
        self.shots.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.shots / name).write_bytes(drawn.getvalue())
        return name

    def _find_pages(self) -> None:
        """The scratch pages about each PR, newest first; a page is read again once it changes."""
        found, read = {}, {}
        for page in self.root.glob("*/index.*") if self.root else ():
            if page.suffix not in (".html", ".md") or not scratch.inside(page, page.parent):
                continue
            try:
                at = page.stat().st_mtime
                was = self._read.get(page)
                read[page] = was if was and was[0] == at else (
                    at, named(page.read_text(errors="replace")))
            except OSError:
                continue
            if len(read[page][1]) <= ROLL_UP:
                for key in read[page][1]:
                    found.setdefault(key, []).append((at, page.parent))
        self._read = read
        self._pages = {key: [{"at": at, "title": scratch.title(folder),
                              "href": f"/scratch/{quote(folder.name)}/"}
                             for at, folder in sorted(on, reverse=True)]
                       for key, on in found.items()}
