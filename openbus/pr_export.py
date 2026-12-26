"""What GitHub says of the pull requests the page tracks, looked up in an export kept outside
this daemon, so it costs no API quota: two CSV files a job writes, github_prs.csv (a row for each
pull request) and activity.csv (a row for each review, comment and request). An exporter
publishes each file whole, by writing it beside and renaming it over the old one (a bucket's
upload is so already): a file read part-written could drop a later review. As a guard on top,
github_prs.csv ends its last row with a newline (csv's own), and one that doesn't is read as
half written.

TMUXRC_PR_EXPORT says where they are: a folder, or gs://bucket/prefix. It is read while someone
looks at the page, for the titles the watcher puts on panes and every five minutes for the merge
nudge (merge_nudge.py), and only once it has changed."""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from functools import cache, lru_cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote
from xml.etree.ElementTree import SubElement

from markdown.blockprocessors import BlockProcessor
from markdown.extensions import Extension

from . import accounts, scratch_markdown

logger = logging.getLogger(__name__)
FILES = ("github_prs.csv", "activity.csv")
CHECK = 120  # seconds between looks at a bucket: only a new generation is downloaded (_fetch)
# What a qs-review says a change does beyond its size: a table's rows, each one of its words.
IMPACT = {"Complexity": {"lower", "same", "higher", "unclear"},
          "Irreversible": {"none", "yes", "unclear"},
          "LLM": {"none", "cheaper", "costlier", "same", "mixed", "unclear"},
          "Performance": {"none", "better", "worse", "mixed", "unclear"}}
CI_SHOTS = "<!-- screenshots-diff -->"  # heads the comment of the CI run that shot the app twice
QS_REVIEW = "<!-- qs-review -->"  # on a line of each qs-review round, its app's or the author's
COPILOT = "copilot-pull-request-reviewer"
LEVELS = ("P0", "P1", "P2")  # what a round counts that keeps a PR from Ready
BOTS = {COPILOT, "qs-review", "github-actions", "github-advanced-security"}
COLUMNS = {"pr_url", "pr_number", "pr_title", "pr_state", "pr_author", "pr_is_draft",
           "pr_head_branch", "pr_base_branch", "pr_created_at", "pr_additions", "pr_deletions",
           "pr_review_thread_count", "pr_resolved_thread_count", "pr_requested_reviewers",
           "pr_review_decision"}  # of github_prs.csv, each read here
csv.field_size_limit(16_000_000)  # a description or a comment is one field


def _own(text: str) -> list[str]:
    """A review's own lines: a reply that quotes a round has its lines behind a ">", and an
    example of one is in a fenced block."""
    own, fence = [], ""
    for raw in (raw for raw in text.splitlines() if not raw.lstrip().startswith(">")):
        # A fence is indented less than four columns (a tab is four); more is a fence's text.
        line, cols = raw.strip(), raw.expandtabs(4)
        mark = line[:len(line) - len(line.lstrip(line[:1]))] \
            if line[:1] in "`~" and len(cols) - len(cols.lstrip(" ")) < 4 else ""
        if fence and mark.startswith(fence) and mark == line:  # as long, or longer, and alone
            fence = ""
        elif not fence and len(mark) >= 3:  # a fence is three or more
            fence = mark
        elif not fence:
            own.append(line)
    return own


def is_round(text: str) -> bool:
    """Whether a review is one of qs-review's rounds: its marker and its name for itself, each
    on a line of the review's own."""
    own = _own(text)
    return QS_REVIEW in own and any("Codex review, round " in line for line in own)


def _clean(fields: str, many: str | None) -> bool:
    """Read as text: clean is every field a level P0-P3 once with ASCII digits, P0-P2 there and
    zero, and a total (`many`, if given) that is all P3s. Anything else is not clean."""
    parts = fields.split(", ")
    found = dict(f.split(" ") for f in parts if f.count(" ") == 1)
    return (len(found) == len(parts) and set(LEVELS) <= set(found) <= {*LEVELS, "P3"}
            and all(n.isascii() and n.isdigit() for n in found.values())
            and not any(found[p].strip("0") for p in LEVELS)
            and (many is None or many.lstrip("0") == found.get("P3", "0").lstrip("0")))


def to_fix(text: str) -> bool:
    """Whether a round found something to fix, or can't be read as clean: anything but a zero
    for each of P0, P1 and P2 on its count line, where a round puts it beside its marker: the
    footer "<sub>Codex review, round 5: P0 0, P1 0, P2 1</sub>" next to it, or "3 findings (P0 0,
    P1 1, ...)." under the "Codex review, round" heading that follows it. An example anywhere
    else in the review never counts."""
    own, summaries = [line for line in _own(text) if line], []
    if (markers := [i for i, line in enumerate(own) if line == QS_REVIEW])[1:]:
        return True  # a round has one: two leave it unclear which counts
    for i in markers:
        # A count cut short (no closing tag or ").") reads unclean.
        summaries += [(line[:-6].partition(": ")[2] if line.endswith("</sub>") else "", None)
                      for line in own[max(i - 1, 0):i + 2]
                      if line.startswith("<sub>Codex review, round ")]
        heading, counts = [*own[i + 1:i + 3], "", ""][:2]
        many, found, rest = counts.partition(" findings (")
        if heading.startswith("#") and "Codex review, round " in heading:  # a count must follow
            summaries.append((rest[:-2] if found and rest.endswith(").") else "", many))
    # Every count beside every marker must read clean: one that differs is not unambiguous.
    return not (summaries and all(_clean(*summary) for summary in summaries))


def bot(login: str) -> bool:
    return login in BOTS or login.endswith("[bot]")


def when(stamp: str | None) -> float:
    return datetime.fromisoformat(stamp).timestamp() if stamp else 0.0


def configured() -> bool:
    return bool(os.environ.get("TMUXRC_PR_EXPORT", "").strip())


@cache
def shared() -> Export:
    """The one the daemon reads, so a bucket's files are copied once for all that use them."""
    return Export(accounts.store_path().with_name("pr-export"), old=True)


class Export:
    """`prs` are the rows of the pull requests asked for, as {(repo, number): row}; `newest` is
    each repository's highest number, {repo: number}; `at` is when
    the files were written. `old` is whether a copy from before will do while a bucket can't be
    read: for a page that says its age, not for a report that would pass it off as today's."""

    def __init__(self, cache: Path, *, old: bool = False):
        self.source = os.environ.get("TMUXRC_PR_EXPORT", "").strip().rstrip("/")
        # A folder per source: one bucket's old copy never stands in for another's.
        self.cache = cache / hashlib.sha256(self.source.encode()).hexdigest()[:16]
        self.prs, self.newest, self.at = {}, {}, None
        self._seen, self._http, self._lock = None, None, threading.Lock()
        self.asked: set[tuple[str, int]] = set()
        self.old, self._failed = old, {}  # a bucket's file -> why it can't be read
        self._copied: dict[str, tuple] = {}  # a bucket's file -> (when written, generation)
        self._checked: dict[str, float] = {}
        self._titles: tuple = (None, {})

    def look_up(self, refs: set[tuple[str, int]]) -> None:
        """Find `refs` in the files, read again only if they changed or one of these was not
        asked for before. OSError when they can't be read: what was found last stands."""
        with self._lock:
            folder, seen = self._files(*FILES)
            if seen != self._seen or refs - self.asked:
                (self.prs, self.newest), self.asked = _read(folder, refs), refs
                self._seen, self.at = seen, min(at for at, _ in seen)

    def title(self, repo: str, number: int) -> dict | None:
        """A pull request's title, state and whether it is a draft, whichever it is; None for
        one the export doesn't list, or can't be read for."""
        with self._lock:
            try:
                folder, seen = self._files(FILES[0])
                if seen != self._titles[0]:
                    self._titles = (seen, _titles(folder))
            # A half-written row (a cell missing) raises AttributeError or TypeError.
            except (OSError, ValueError, LookupError, AttributeError, TypeError) as e:
                if not self._failed:  # _copy has said so
                    logger.warning("pull request export: %s", e)
            return self._titles[1].get((repo.lower(), number))

    def covers(self, repo: str) -> bool:
        """Whether the titles read last list any PR of `repo`, or none could be read yet (an
        outage proves no repository absent): one they don't is asked elsewhere."""
        with self._lock:
            return self._titles[0] is None or any(r == repo.lower() for r, _ in self._titles[1])

    def ruled_out(self, repo: str, number: int) -> bool:
        """Whether a number the export doesn't list is no PR of `repo` (a bare "#N" about another
        filed under it, or an issue). The export is late, never missing one: so if it passed the
        number. Past it, a link may be to one too new for the export, so it stays."""
        return number <= self.newest.get(repo.lower(), number - 1)

    @property
    def failed(self) -> bool:
        """Whether what was read last is a copy from before."""
        return bool(self._failed)

    def _files(self, *names: str) -> tuple[Path, list[tuple]]:
        """The folder these files are in and each one's (when written, version)."""
        if self.source.startswith("gs://"):
            return self.cache, [self._copy(name) for name in names]
        folder = Path(self.source).expanduser()
        return folder, [(s.st_mtime, s.st_size) for s in ((folder / n).stat() for n in names)]

    def _copy(self, name: str) -> tuple:
        """The (when written, version) of a bucket's file copied here, copied anew when its
        generation is new. While it can't be, the copy there is stands if an `old` one will do,
        and `failed` says why."""
        if time.time() - self._checked.get(name, 0) >= CHECK:
            self._checked[name] = time.time() - CHECK + 60  # until it has been read: a minute
            try:
                self._copied[name] = self._fetch(name, self._copied.get(name))
                self._checked[name] = time.time()
                self._failed.pop(name, None)
            except Exception as e:  # noqa: BLE001 - a lapsed login raises Google's own, no OSError
                if str(e) != self._failed.get(name):  # once, not at each look while it lasts
                    logger.warning("pull request export: %s", e)
                self._failed[name] = str(e)
                self._http = None  # one signed in since is read afresh
        if name in self._failed and not (self.old and (self.cache / name).exists()):
            raise OSError(self._failed[name])
        return self._copied.get(name) or ((self.cache / name).stat().st_mtime, "")

    def _fetch(self, name: str, was: tuple | None) -> tuple:
        bucket, _, prefix = self.source.removeprefix("gs://").partition("/")
        at = f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/" + quote(
            f"{prefix}/{name}" if prefix else name, safe="")
        http = self._session()
        meta = http.get(at, params={"fields": "generation,updated"}, timeout=20)
        meta.raise_for_status()  # a requests error is an OSError
        stamp = (when(meta.json()["updated"]), meta.json()["generation"])
        if stamp != was:
            self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            with http.get(at, params={"alt": "media"}, timeout=120, stream=True) as got:
                got.raise_for_status()
                part = self.cache / f"{name}.part"
                with part.open("wb") as out:
                    for chunk in got.iter_content(1 << 20):
                        out.write(chunk)
                os.utime(part, (stamp[0], stamp[0]))  # its age, for a daemon started later
                part.replace(self.cache / name)
        return stamp

    def _session(self):
        if self._http is None:
            import google.auth  # noqa: PLC0415 - only a bucket pays for it
            from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415
            try:
                scopes = ["https://www.googleapis.com/auth/devstorage.read_only"]
                login = os.environ.get("TMUXRC_PR_EXPORT_LOGIN")  # else the daemon's own account
                self._http = AuthorizedSession((google.auth.load_credentials_from_file(
                    Path(login).expanduser()) if login  # a person's login has its scopes already
                    else google.auth.default(scopes=scopes))[0])
            except google.auth.exceptions.GoogleAuthError as e:
                raise OSError(str(e)) from e
        return self._http


def impact(body: str) -> list[dict] | None:
    """The Impact rows of a qs-review, None where they are not all there: a model wrote them."""
    table = [line for line in body.partition("### Impact")[2].splitlines() if line.strip()][2:6]
    rows = [[c.strip() for c in line.strip("| ").split("|")] for line in table]
    if [r[0] for r in rows] != list(IMPACT) \
            or any(len(r) != 4 or r[1] not in IMPACT[r[0]] for r in rows):
        return None
    return [{"name": name, "word": word, "why": "" if why == "-" else why[:300]}
            for name, word, why, _ in rows]


class _Decided(HTMLParser):
    """The list items under a "Decided without asking" heading, as GitHub shows them: code,
    comments, quotes, callouts, footnotes and other sections' items are not it, the next
    heading outside a list ends it, and a nested list stays with the item it is in."""

    HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
    BREAKS = (*HEADINGS, "p", "ul", "ol", "li", "br")  # a space, where raw HTML has none
    HIDES = ("blockquote", "div", "sup", "pre", "a")  # div: callout, footnotes or contents

    def __init__(self):
        super().__init__()
        self.heading, self.inside, self.depth, self.said, self.hidden = None, False, 0, [], []

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDES:
            got = {k: v or "" for k, v in attrs}
            self.hidden.append(tag in ("blockquote", "pre") or got.get("id", "").startswith(
                "fnref") or bool({"footnote", "admonition", "headerlink", "toc"}
                                 & set(got.get("class", "").split())))
        elif any(self.hidden):
            return
        elif tag in self.HEADINGS and not self.depth:
            self.heading, self.inside = "", False
        elif tag == "li":  # every list's, so a heading inside one opens or ends nothing
            self.said += [""] if self.inside and not self.depth else []
            self.depth += 1
        elif tag in self.BREAKS:
            self.handle_data(" ")

    def handle_endtag(self, tag):
        if tag in self.HIDES and self.hidden:
            self.hidden.pop()
        elif any(self.hidden):
            return
        elif tag == "li" and self.depth:
            self.depth -= 1
        elif tag in self.HEADINGS and self.heading is not None:
            self.inside, self.heading = self.heading.strip() == "Decided without asking", None
        elif tag in self.BREAKS:
            self.handle_data(" ")

    def handle_data(self, data):
        if any(self.hidden):
            return
        if self.heading is not None:
            self.heading += data
        elif self.inside and self.depth and self.said:
            self.said[-1] += data


def decided(body: str) -> list[str]:
    """What the author chose without asking the user, a bullet each under its own heading (the
    shared agent rules ask for it). A long one is cut and says so, as is a long list."""
    parse = _Decided()
    parse.feed(_html(body))
    rows = [row[:299] + "…" if len(row) > 300 else row
            for row in (" ".join(said.split()) for said in parse.said) if row]
    return rows[:10] + ([f"{len(rows) - 10} more in its description"] if len(rows) > 10 else [])


class _Opening(HTMLParser):
    """The text of a page's first paragraph that has some, outside quotes, folds, tables,
    code blocks, callouts and footnote marks."""

    # A div folds as a callout or footnotes, a sup as a footnote mark (another is a power, ^).
    FOLDS = ("blockquote", "details", "table", "pre", "sup", "div")
    # The tags whose start ends an open <p> (the HTML standard's list).
    BLOCKS = frozenset((
        "address", "article", "aside", "blockquote", "center", "dd", "details", "dialog", "dir",
        "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3",
        "h4", "h5", "h6", "header", "hgroup", "hr", "li", "listing", "main", "menu", "nav", "ol",
        "p", "plaintext", "pre", "search", "section", "summary", "table", "ul", "xmp"))

    def __init__(self):
        super().__init__()
        self.said, self.folds, self.inside, self.done = [], [], False, False
        self.powers = []  # where each open sup's text starts in `said`, None for a hidden one

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKS:
            self.handle_endtag("p")
        if tag in self.FOLDS:
            got = {k: v or "" for k, v in attrs}
            kinds = set(got.get("class", "").split())
            self.folds.append({"div": bool({"admonition", "footnote"} & kinds),
                               "sup": got.get("id", "").startswith("fnref")}.get(tag, True))
        shown = self.inside and not any(self.folds)
        if shown and tag in ("br", "sup"):
            self.said.append(" " if tag == "br" else "^")
        self.powers += [len(self.said) if shown else None] if tag == "sup" else []
        self.inside = self.inside or (tag == "p" and not any(self.folds) and not self.done)

    def handle_endtag(self, tag):
        if tag in self.FOLDS and self.folds:
            self.folds.pop()
        if tag == "sup" and self.powers and (at := self.powers.pop()) is not None:  # 2^(n + 1)
            power = "".join(self.said[at:])
            self.said[at:] = [power if power.isalnum() else f"({power})"]
        if tag == "p" and self.inside:  # one with no text (a screenshot) is passed over
            self.inside, self.done = False, bool("".join(self.said).strip())

    def handle_data(self, data):
        if self.inside and not any(self.folds):
            self.said.append(data)


class _Headings(BlockProcessor):
    """GitHub's headings: # then a space or the line's end ("#123 tracks it" is prose), indented
    up to three spaces, and not inside a list item (indented to its text). Told apart as blocks
    are parsed, so raw HTML and code keep their text."""

    def __init__(self, parser):
        super().__init__(parser)
        self.items = []  # the text indents of the list items open in the document so far
        self.moved = None  # the block last moved into an item, for the list's processor

    def _open(self, parent) -> list[int]:
        """The items open before this block: a nested block has its own, and anything but a
        list last in the document ends them."""
        top = parent is self.parser.root and len(parent) and parent[-1].tag in ("ul", "ol")
        return self.items if top else []

    def _at(self, parent, block: str) -> tuple[tuple[int, int, str] | None, list[int], int]:
        """The block's first heading (its line, level and text), the items open after it, and
        the first line that ends an item open after the block's first line."""
        items, end, start = list(self._open(parent)), 0, 0
        for n, line in enumerate(block.split("\n")):
            bare = line.lstrip(" ")
            indent, level = len(line) - len(bare), len(bare) - len(bare.lstrip("#"))
            heading = 0 < level < 7 and bare[level:level + 1] in ("", " ", "\t")
            digits = len(bare) - len(bare.lstrip("0123456789"))
            mark = digits + 1 if 0 < digits < 10 and bare[digits:digits + 1] in (".", ")") and (
                not n or items or bare[:digits].lstrip("0") == "1") else bare[:1] in ("-", "*", "+")
            marks = bare.replace(" ", "")
            rule = len(marks) >= 3 and set(marks) in ({"*"}, {"-"}, {"_"})  # * * *, not an item
            item = bare[mark:] if mark and bare[mark:mark + 1] == " " and not rule else None
            if not n or heading or rule or item is not None or bare[:1] == ">":  # not prose
                items = [i for i in items if i <= indent]  # ends the items it is left of
            start = start if n else len(items)
            end = end or (n if len(items) < start else 0)
            if heading and not items and indent <= 3:
                text = bare[level:].strip()
                bare = text.rstrip("#")  # closing #s, only apart from the text
                text = bare.rstrip() if bare[-1:] in ("", " ", "\t") else text
                return (n, level, text), [], end
            if item is not None:
                gap = len(item) - len(item.lstrip(" "))  # past 4, the rest is code
                items.append(indent + mark + (gap if gap <= 4 else 1))
        return None, items, end

    def test(self, parent, block):
        """A heading, or a block inside the last list item, indented less than the 4 spaces
        Python-Markdown wants there (self.shift is how many it needs)."""
        found, items, self.end = self._at(parent, block)
        if block is self.moved:
            return False
        inside = [i for i in self._open(parent) if i <= len(block) - len(block.lstrip(" "))]
        self.shift = 4 * len(inside) - inside[-1] if inside else 0
        if parent is self.parser.root:  # what the lines moved, or the block, leave open
            if self.shift > 0 and self.end:
                items = self._at(parent, "\n".join(block.split("\n")[:self.end]))[1]
            self.items = [] if found and not self.shift else items
        return found is not None or self.shift > 0

    def run(self, parent, blocks):
        lines = blocks.pop(0).split("\n")
        if self.shift > 0:  # up to where the item ends; the list's own processor takes it
            end = self.end or len(lines)
            self.moved = "\n".join(" " * self.shift + line for line in lines[:end])
            blocks[:0] = [self.moved] + (
                ["\n".join(lines[end:])] if self.end else [])
            return
        n, level, text = self._at(parent, "\n".join(lines))[0]
        if n:
            self.parser.parseBlocks(parent, ["\n".join(lines[:n])])
        if parent is self.parser.root:
            self.items = []
        SubElement(parent, f"h{level}").text = text
        if after := "\n".join(lines[n + 1:]):
            blocks.insert(0, self.looseDetab(after) if self.parser.state.isstate("looselist")
                          else after)


class _GitHubHeadings(Extension):
    def extendMarkdown(self, md):  # noqa: N802 - Python-Markdown's name
        md.parser.blockprocessors.register(_Headings(md.parser), "hashheader", 95)  # before indents


@lru_cache(maxsize=256)  # the export is read again on each change, mostly the same bodies
def _html(body: str) -> str:
    """A description as scratch renders Markdown, but for its headings (_Headings)."""
    return scratch_markdown.convert(body, _GitHubHeadings())[1]


def summary(body: str) -> str:
    """A description's opening paragraph, the one sentence of what the user will notice
    (AGENTS.md has each open so): rendered as scratch renders Markdown, GitHub's way,
    and its first paragraph with text, so headings, comments, code, quotes and folds are
    passed over. Rendered whole, off the export's lock (pull_requests.facts), so a link or
    footnote defined at the end still reads as prose."""
    opening = _Opening()
    opening.feed(_html(body))
    return " ".join("".join(opening.said).split())[:300]


def moved(comment: str) -> list[str]:
    """The screenshots CI says a pull request moved, the largest change first (a new or resized
    one is a whole one); [] when it moved none."""
    found = {}
    for line in comment.splitlines():
        cells = [c.strip() for c in line.strip("| ").split("|")]
        if len(cells) == 2 and "---" not in cells[0] and cells[0] != "shot" \
                and "noise" not in cells[1]:
            share = cells[1].rstrip("%")
            found[cells[0]] = float(share) if share.replace(".", "", 1).isdigit() else 100.0
    return sorted((name for name, share in found.items() if share), key=lambda n: -found[n])


def _prs(rows) -> Iterator[dict]:
    """The PR file's rows; ValueError where it doesn't end its last row with a newline, or its
    header or a row lacks a column read here (a file cut while it is rewritten), so the last
    that was read stands."""
    if (size := os.fstat(rows.fileno()).st_size) and os.pread(rows.fileno(), 1, size - 1) != b"\n":
        raise ValueError(f"{FILES[0]} ends mid-row: written as it was read?")  # this open file's
    if not set((read := csv.DictReader(rows)).fieldnames or ()) >= COLUMNS:
        raise ValueError(f"{FILES[0]} lacks columns: written as it was read?")
    for row in read:
        if any(row[column] is None for column in COLUMNS):
            raise ValueError(f"{FILES[0]} has a row cut short: written as it was read?")
        yield row


def _titles(folder: Path) -> dict[tuple[str, int], dict]:
    with (folder / FILES[0]).open(newline="", encoding="utf-8") as rows:
        read = _prs(rows)
        return {("/".join(r["pr_url"].split("/")[3:5]).lower(), int(r["pr_number"])): {
            "title": r["pr_title"].strip()[:300] or None, "state": r["pr_state"],
            "draft": r["pr_is_draft"] == "True"} for r in read}


def _read(folder: Path, refs: set[tuple[str, int]]) -> tuple[dict[tuple[str, int], dict],
                                                              dict[str, int]]:
    prs, newest, owners = {}, {}, {}  # owners: (a repository's name, a number) -> its repositories
    with (folder / FILES[0]).open(newline="", encoding="utf-8") as rows:
        for r in _prs(rows):
            repo = "/".join(r["pr_url"].split("/")[3:5])
            key = (repo.lower(), int(r["pr_number"]))
            newest[key[0]] = max(newest.get(key[0], 0), key[1])
            owners.setdefault((repo.rpartition("/")[2].lower(), key[1]), set()).add(key[0])
            if key not in refs:
                continue
            total, resolved = r["pr_review_thread_count"], r["pr_resolved_thread_count"]
            prs[repo.lower(), int(r["pr_number"])] = {
                "repo": repo, "number": int(r["pr_number"]), "title": r["pr_title"],
                "body": r.get("pr_body") or "",  # an older export has none
                "url": r["pr_url"], "state": r["pr_state"],
                "author": r["pr_author"], "draft": r["pr_is_draft"] == "True",
                "branch": r["pr_head_branch"], "base": r["pr_base_branch"],
                "opened_at": when(r["pr_created_at"]),
                "lines": [int(r["pr_additions"] or 0), int(r["pr_deletions"] or 0)],
                # Unresolved ones. The export leaves the resolved blank past a hundred threads.
                "threads": None if int(total or 0) and not resolved
                else int(total or 0) - int(resolved or 0),
                "asked": json.loads(r["pr_requested_reviewers"] or "[]"),
                "decision": r["pr_review_decision"] or None, "reviews": [], "moved": None}
    # Activity names its repository without its owner; its link has both. Where it has no link,
    # a name two PRs of the export share is no one's: another's approval could make one Ready.
    by_name = {(repo.rpartition("/")[2], number): pr for (repo, number), pr in prs.items()
               if len(owners[repo.rpartition("/")[2], number]) == 1}
    if not prs:
        return prs, newest
    with (folder / FILES[1]).open(newline="", encoding="utf-8") as lines:
        # Positions, not a dict for each row: nearly all of a hundred thousand are skipped.
        rows = csv.reader(lines)
        at = {name: i for i, name in enumerate(next(rows))}
        repo, kind, number, event, actor, stamp, detail, text, url = (at[name] for name in (
            "repo_name", "parent_type", "parent_number", "event_type", "actor", "event_at",
            "detail", "text", "url"))
        for r in rows:
            if r[event] not in ("reviewed", "commented") or r[kind] != "pr" \
                    or not r[number].isdecimal():
                continue
            n, full = int(r[number]), r[url].split("/")[3:5]
            if r[url].startswith("https://github.com/") and len(full) == 2:
                pr = prs.get(("/".join(full).lower(), n))
            else:
                pr = by_name.get((r[repo].lower(), n))
            if not pr:
                continue
            if r[event] == "reviewed":
                round_ = is_round(r[text])
                pr["reviews"].append({"who": r[actor], "said": r[detail], "at": when(r[stamp]),
                                      "round": round_, "impact": round_ and impact(r[text]),
                                      "fix": round_ and to_fix(r[text])})
            elif bot(r[actor]) and r[text].startswith(CI_SHOTS):  # edited in place on a push
                pr["moved"] = moved(r[text])
    for pr in prs.values():
        pr["reviews"].sort(key=lambda r: r["at"])
    return prs, newest
