"""The Help page (docs/design/help.md): what needs the person, what is stuck behind each
decision and what they get. An agent supplies the judgement as JSON; everything a program can
know (states, quiet times, pull requests and their diffs) is gathered here, and one renderer
draws every page.

    python -P -m openbus.help_page DATA.json FOLDER [APP_URL [RUN]]

Anything wrong with the data is listed for the agent to fix, and nothing is written."""
from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import time
import unicodedata
import urllib.request
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
)

from . import scratch, tmux, transcript
from .agents import AGENTS
from .pr_titles import run_gh

HERE = Path(__file__).parent
TITLE = "What needs you"
DAY = 86400
LINES, WIDE, MOST = 400, 400, 6000  # diff lines drawn of a file, characters of one, lines of a PR
BUCKETS = ("Today", "This week", "1 to 2 weeks", "Over 2 weeks")
PR_FIELDS = ("title,state,isDraft,mergeable,mergeStateStatus,additions,deletions,changedFiles,"
             "files,latestReviews,reviewDecision,statusCheckRollup")
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}
IMAGE_MOST = 2 << 20  # bytes: the page carries it
KINDS = ("Code", "Tests", "Docs")


def _one_line(text: str) -> str:
    """As the app's own check of a page's ask (pane-model.js sendIntent)."""
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in text):
        raise ValueError("must be one line, with no control or invisible characters")
    return text


def _link(url: str) -> str:
    if not url.startswith(("https://", "http://", "/scratch/")):
        raise ValueError("must start with https://, http:// or /scratch/")
    return url


def _pr_ref(ref: str) -> str:
    repo, _, number = ref.partition("#")
    if repo.count("/") != 1 or not number.isdecimal():
        raise ValueError('must be written "owner/name#12"')
    return ref


def _text(most: int):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=most),
                     AfterValidator(_one_line)]


Id = Annotated[str, StringConstraints(pattern="^[a-z0-9-]{1,30}$")]
Link = Annotated[str, AfterValidator(_link)]
PrRef = Annotated[str, AfterValidator(_pr_ref)]
Facts = Annotated[list[tuple[_text(16), _text(240)]], Field(min_length=1, max_length=5)]


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Url(Part):
    label: _text(40)
    url: Link


class Button(Part):
    label: _text(32)
    pane: str
    text: _text(500)


class Pull(Part):
    ref: PrRef
    title: _text(70)
    facts: Facts
    links: list[Url] = []


class Count(Part):
    label: _text(40)
    count: int = Field(ge=1)
    kind: str = Field("rest", pattern="^(done|yours|failed|rest)$")


class Node(Part):
    id: Id
    title: _text(48)
    note: _text(90)


class Stuck(Node):
    pane: str | None = None
    after: list[str] = Field(min_length=1)
    gives: list[str] = []


class Decision(Part):
    id: Id
    move: _text(48)
    note: _text(90)
    question: _text(80)
    advice: _text(140)
    panes: list[str] = Field(min_length=1)
    asked: dict[str, str] = {}
    facts: Facts
    progress: list[Count] = Field([], max_length=4)
    image: str | None = None
    image_alt: _text(120) | None = None
    pr: Pull | None = None
    buttons: list[Button] = Field([], max_length=3)
    links: list[Url] = Field([], max_length=4)


class Ready(Part):
    pr: Pull
    pane: str | None = None
    button: Button | None = None


class Item(Part):
    title: _text(70)
    note: _text(180)
    checked: _text(140)
    pane: str | None = None
    url: Link | None = None


class Held(Part):
    heading: _text(30)
    risk: bool = False
    items: list[Item] = Field(min_length=1)


class Settled(Part):
    pane: str
    why: _text(160)


class LeftOut(Part):
    refs: list[PrRef] = Field(min_length=1)
    why: _text(160)


class Help(Part):
    headline: _text(60)
    since: _text(300) | None = None
    decisions: list[Decision] = Field(max_length=12)
    others: list[Node] = Field([], max_length=4)
    stuck: list[Stuck] = Field([], max_length=12)
    gains: list[Node] = Field([], max_length=12)
    ready: list[Ready] = Field([], max_length=12)  # each is looked up on GitHub
    held: list[Held] = Field([], max_length=6)
    left_out: list[LeftOut] = []
    settled: list[Settled] = []
    areas: dict[_text(40), list[str]]
    unchecked: list[_text(200)]


def panes_named(data: Help) -> Iterator[tuple[str, str]]:
    """(where, pane) for each pane the page asks something about or holds something for."""
    for d in data.decisions:
        yield from ((f"decision {d.id}", p) for p in d.panes)
        yield from ((f"decision {d.id}, button {b.label!r}", b.pane) for b in d.buttons)
    for s in data.stuck:
        yield f"stuck {s.id}", s.pane
    for r in data.ready:
        yield f"ready {r.pr.ref}", r.pane
        yield f"ready {r.pr.ref}, button", r.button and r.button.pane
    for h in data.held:
        yield from ((f"held {i.title!r}", i.pane) for i in h.items)


def pulls(data: Help) -> list[Pull]:
    return [d.pr for d in data.decisions if d.pr] + [r.pr for r in data.ready]


def problems(data: Help, panes: dict[str, dict], own: str | None = None) -> list[str]:
    """What the shape of the data can't say: names that lead nowhere, a pane that is no agent,
    and a pane waiting on the person that the page leaves out. `own` is the Help session's."""
    out = []
    moves = [d.id for d in data.decisions] + [o.id for o in data.others]
    gains = [g.id for g in data.gains]
    ids = [*moves, *(s.id for s in data.stuck), *gains]
    out += [f"id {i!r} is used twice" for i in sorted({i for i in ids if ids.count(i) > 1})]
    for s in data.stuck:
        out += [f"stuck {s.id}: after {a!r} is no decision or other" for a in s.after
                if a not in moves]
        out += [f"stuck {s.id}: gives {g!r} is no gain" for g in s.gives if g not in gains]
    led = {g for s in data.stuck for g in s.gives}
    out += [f"gain {g} is given by nothing in stuck" for g in gains if g not in led]
    named = [(w, p) for w, p in panes_named(data) if p is not None]
    for where, pane in [*named, *(("settled", s.pane) for s in data.settled),
                        *((f"area {a!r}", p) for a, ps in data.areas.items() for p in ps)]:
        if pane not in panes:
            out.append(f"{where}: {pane} is no open pane that runs an agent")
    for d in data.decisions:  # read before it was written about, and perhaps answered since
        out += [f"decision {d.id}: {p} asks {now!r} now: read it again, then put that in asked"
                if (now := question(panes[p])) else f"decision {d.id}: {p} asks nothing now: "
                "read it again, then settle it or take it out of asked"
                for p in dict.fromkeys([*d.panes, *waiting(d, panes)])
                if p in panes and d.asked.get(p, "") != question(panes[p])]
    buttons = [b for d in data.decisions for b in d.buttons] + [
        r.button for r in data.ready if r.button]
    out += [f"button {b.label!r}: {b.pane} shows choices to pick from, which a typed line can't "
            "answer: leave the button out, and the person opens the session"
            for b in buttons if b.pane in panes and waits(panes[b.pane])
            and (panes[b.pane].get("question") or {}).get("answer_style", "text") != "text"]
    seen = {p for d in data.decisions for p in d.panes} | {s.pane for s in data.settled} | {own}
    out += [f"{p} waits on the person but is on no decision, and not in settled"
            for p, s in panes.items() if waits(s) and p not in seen]
    for d in data.decisions:
        if d.image and not picture(d.image):
            out.append(f"decision {d.id}: image {d.image} is no .png, .jpg or .webp file of at "
                       "most 2 MB")
        if d.image and not d.image_alt:
            out.append(f"decision {d.id}: image needs an image_alt")
    return out


def deciding(url: str) -> tuple[dict[str, str], dict[str, str], str | None]:
    """Each pull request the app's own list has waiting on the person, with why and on which
    pane: out of its export and local git, so GitHub is not asked. Those the person held there
    (Not yet, Later), with the reason, by lowercase ref: never to merge. And what the page could not
    be held to: all of it where the app has no such list or could not refresh it just now, as
    old rows would hold the page to what has merged since, else the repositories it names."""
    none = "Whether every pull request that can merge is here: the app has no list of them now."
    try:
        with urllib.request.urlopen(f"{url}/api/prs", timeout=30) as reply:
            got = json.load(reply)
    except (OSError, ValueError):
        return {}, {}, none
    # Every hold stands, from a list behind or not: the person's word, not GitHub's.
    held = {f"{p['repo']}#{p['number']}".lower(): h.get("reason") or "for later"
            for p in got.get("prs", []) if (h := p.get("held"))}
    if not (got["configured"] and got["complete"]) or got["failed"]:
        return {}, held, none
    old = sorted({p["repo"] for p in got["prs"] if p.get("stale") is not None})
    return {f"{p['repo']}#{p['number']}": f"{p['why']}, {p['pane'] or 'its session is closed'}"
            for p in got["prs"] if p["group"] != "more" and p.get("stale") is None
            }, held, f"Pull requests in {', '.join(old)}: the app could not fetch them lately." \
        if old else None


def unplaced(data: Help, listed: dict[str, str]) -> list[str]:
    """The ones the page says nothing of: it is trusted to hold them all."""
    placed = {p.ref.lower() for p in pulls(data)} | {
        ref.lower() for x in data.left_out for ref in x.refs}
    return [f"{ref} waits on the person ({why}) but is in no decision, ready or left_out"
            for ref, why in listed.items() if ref.lower() not in placed]


def picture(path: str) -> str | None:
    """An image file as the page carries it; None for one gone, too large or of another kind."""
    if not (mime := IMAGES.get(Path(path).suffix)):
        return None
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
            data = stat.S_ISREG(os.fstat(f.fileno()).st_mode) and f.read(IMAGE_MOST + 1)
    except (OSError, ValueError):
        return None
    if not data or len(data) > IMAGE_MOST:
        return None
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def question(state: dict) -> str:
    return (state.get("question") or {}).get("prompt") or ""


def waits(state: dict) -> bool:
    return state.get("activity") == "waiting" and state.get("waiting_on") != "external"


def waiting(d: Decision, panes: dict[str, dict]) -> list[str]:
    """The panes a decision gets a Snooze for: each it names or a button sends to that waits on
    the person. A button may target a pane outside d.panes; the app counts it toward Snoozed,
    so it gets a Snooze too, or the decision could never rest (help_page.js)."""
    return [p for p in dict.fromkeys([*d.panes, *(b.pane for b in d.buttons)])
            if p in panes and waits(panes[p])]


def kind(path: str) -> str:
    """Whether a changed file is code, tests or docs, by its path."""
    *dirs, name = path.lower().split("/")
    if {"test", "tests", "e2e", "__tests__"} & set(dirs) or name.startswith("test_") \
            or any(mark in name for mark in ("_test.", ".test.", ".spec.")):
        return "Tests"
    return "Docs" if "docs" in dirs or name.endswith((".md", ".mdx", ".rst")) else "Code"


def hunks(diff: str) -> dict[str, list[str]]:
    """Each file's changed lines in a git diff, by its name now (a deleted one's, before)."""
    out = {}
    for part in f"\n{diff}".split("\ndiff --git ")[1:]:
        head, at, body = part.partition("\n@@")
        names = [_name(x[4:]) for x in head.split("\n") if x.startswith(("--- ", "+++ "))]
        if names := [n[2:] for n in names if n.startswith(("a/", "b/"))]:
            out[names[-1]] = (f"@@{body}" if at else "").rstrip("\n").split("\n")
    return out


def _name(path: str) -> str:
    """A path as git prints it: quoted, its bytes escaped, when it is not plain ASCII."""
    if not path.startswith('"'):
        return path.rstrip("\t")
    return path[1:-1].encode().decode("unicode_escape").encode("latin-1").decode(
        errors="replace")


def blocked(pr: dict) -> str | None:
    """Why it can't merge as it stands, if GitHub says so."""
    _, failed, running = checks(pr)
    return ("is a draft" if pr["isDraft"] else
            "conflicts with its base" if pr["mergeable"] == "CONFLICTING" else
            "has failed checks" if failed else "has checks running" if running else
            "needs a review" if pr["reviewDecision"] in ("REVIEW_REQUIRED", "CHANGES_REQUESTED")
            else "is blocked by its branch's rules" if pr["mergeStateStatus"] == "BLOCKED"
            else None)


def pull(ref: str) -> dict | None:
    """A pull request as GitHub has it now, its files with their changed lines; None when it
    can't be read."""
    repo, _, number = ref.partition("#")
    try:
        got = json.loads(run_gh(["pr", "view", number, "--repo", repo, "--json", PR_FIELDS], 60)
                         or "")
    except ValueError:
        return None
    by, left = hunks(run_gh(["pr", "diff", number, "--repo", repo], 60) or ""), MOST
    files = sorted(got["files"], key=lambda f: (KINDS.index(kind(f["path"])),
                                                -f["additions"] - f["deletions"]))
    got["files"] = []
    for f in files:
        lines = by.get(f["path"], [])
        shown = lines[:min(LINES, left)]
        left -= len(shown)
        got["files"].append([f["path"], f["additions"], f["deletions"], kind(f["path"]),
                             len(lines) - len(shown), [x[:WIDE] for x in shown]])
    return got


def checks(pr: dict) -> list[int]:
    """How many of its checks passed, failed and still run; one skipped is none of these."""
    said = [c.get("conclusion") or c.get("state") or c.get("status")
            for c in pr["statusCheckRollup"] or []]
    return [sum(c in group for c in said) for group in (
        ("SUCCESS", "NEUTRAL"), ("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "CANCELLED",
                                 "ACTION_REQUIRED", "STALE"),
        ("IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED", "WAITING", "REQUESTED"))]


def standing(pr: dict) -> str:
    """Its size, checks and approvals in one line."""
    passed, bad, going = checks(pr)
    by = [r["author"]["login"] for r in pr["latestReviews"] if r["state"] == "APPROVED"]
    return " · ".join([
        _n(pr["changedFiles"], "file"),
        "conflicts with its base" if pr["mergeable"] == "CONFLICTING" else
        f"{_n(bad, 'check')} failed" if bad else f"{_n(going, 'check')} running" if going else
        "checks pass" if passed else "no checks",
        f"approved by {' and '.join(by)}" if by else "not approved",
        # Not worked out yet, as for minutes after a push to the base: the merge itself rechecks.
        *(["GitHub has yet to say if it can merge"]
          if "UNKNOWN" in (pr["mergeable"], pr["mergeStateStatus"]) else []),
        *(["behind its base"] if pr["mergeStateStatus"] == "BEHIND" else []),
        *(["draft"] if pr["isDraft"] else [])])


def _n(count: int, what: str) -> str:
    return f"{count:,} {what}{'' if count == 1 else 's'}"


def said(panes: dict[str, dict]) -> dict[str, float]:
    """When each agent's conversation last moved, from its transcript: the app's own clock
    starts again with the machine. A pane whose transcript can't be read is absent."""
    out = {}
    for pane in tmux.dedupe_grouped(tmux.list_panes()):
        with suppress(subprocess.CalledProcessError):  # closed meanwhile
            if pane.id in panes and (at := transcript.spoke_at(pane)):
                out[pane.id] = at
    return out


def ago(seconds: float) -> str:
    for least, size, unit in ((2 * DAY, DAY, "day"), (3600, 3600, "hour")):
        if seconds >= least:
            return _n(int(seconds // size), unit)
    return _n(max(1, int(seconds // 60)), "minute")


class Page:
    """Draws one page. Every word from the data or the app goes through escape()."""

    def __init__(self, data: Help, panes: dict[str, dict], at: dict[str, float],
                 prs: dict[str, dict | None], now: float):
        self.data, self.panes, self.at, self.prs, self.now = data, panes, at, prs, now

    def pane(self, pane: str) -> str:
        return f"/m/#pane={quote(pane, safe='')}"

    def name(self, pane: str) -> str:
        p = self.panes[pane]
        return escape(p.get("title") or p.get("bootstrap_title") or p.get("label") or pane)

    def hover(self, pane: str) -> str:
        return (f'data-t="{self.name(pane)}" '
                f'data-tip="{escape(self.panes[pane].get("headline") or "")}"')

    def session(self, pane: str | None, *, watch: bool = False) -> str:
        attrs = self.watch(pane) if pane and watch else ""
        return (f'<a class="ses" {attrs} target="_blank" href="{self.pane(pane)}">'
                f"<span>{self.name(pane)}</span></a>") if pane else ""

    def watch(self, pane: str) -> str:
        """The pane as this page saw it (its process, question and the watcher's id for that
        question), which the app compares with now to say it moved on (help_page.js)."""
        p = self.panes[pane]
        return (f'data-pane="{escape(pane)}" data-asked="{escape(question(p))}" '
                f'data-birth="{escape(p.get("birth") or "")}" '
                f'data-ask="{escape(p.get("ask_id") or "")}"')

    def href(self, url: str) -> str:
        if url.startswith("/scratch/"):  # the viewer runs scripts only in the page it opened
            url = f"/m/#view=scratch&open={quote(url, safe='')}"
        return escape(url)

    def link(self, url: str, label: str) -> str:
        return f'<a class="lnk" target="_blank" href="{self.href(url)}">{escape(label)}</a>'

    def ref(self, ref: str) -> str:
        repo, _, number = ref.partition("#")
        return self.link(f"https://github.com/{repo}/pull/{number}",
                         f"{repo.partition('/')[2]} #{number}")

    def links(self, urls: list[Url]) -> str:
        return "".join(self.link(u.url, u.label) for u in urls)

    def button(self, b: Button, *, main: bool = True) -> str:
        """In the app it asks to send (the app shows the line first); in a tab of its own it is
        a link that opens the pane with the line drafted. `asked` lets the app say when the
        pane's question is no longer the one this page was made for (watch)."""
        return (f'<a class="btn send{"" if main else " alt"}" {self.watch(b.pane)} '
                f'data-text="{escape(b.text)}" '
                f'href="{self.pane(b.pane)}&amp;draft={quote(b.text, safe="")}">'
                f"{escape(b.label)}</a>")

    def snooze(self, pane: str, named: bool = False) -> str:
        """In the app it opens the app's own snooze sheet for the pane, so the person picks how
        long; in a tab of its own it opens the pane, which has the same Snooze."""
        return (f'<a class="btn alt snz" {self.watch(pane)} href="{self.pane(pane)}">'
                f'Snooze{f" {self.name(pane)}" if named else ""}</a>')

    def facts(self, rows: Facts) -> str:
        return "<dl>" + "".join(f"<dt>{escape(a)}</dt><dd>{escape(b)}</dd>"
                                for a, b in rows) + "</dl>"

    def flow(self) -> str:
        """The map: each move, what is stuck behind it, and what that gives."""
        d = self.data

        def node(n, cls: str, to: str = "", extra: str = "", title: str = "") -> str:
            tag = "a" if to else "div"
            at = f' href="{to}"' if to else ""
            return (f'<{tag} class="node {cls}" id="n-{escape(n.id)}"{at} {extra}>'
                    f"<b>{escape(title or n.title)}</b><small>{escape(n.note)}</small></{tag}>")
        # Each column in the order of the one before it, so few wires cross.
        moves = [x.id for x in (*d.decisions, *d.others)]
        behind = sorted(d.stuck, key=lambda s: min(map(moves.index, s.after)))
        given = [g for s in behind for g in s.gives]
        gains = sorted(d.gains, key=lambda g: given.index(g.id))
        first = [node(x, "" if i else "big", f"#d-{quote(x.id)}", "data-to", x.move)
                 for i, x in enumerate(d.decisions)] + [node(o, "other") for o in d.others]
        others = {o.id for o in d.others}
        stuck = [node(s, "other" if set(s.after) <= others else "",
                      self.pane(s.pane) if s.pane else "",
                      f'target="_blank" {self.hover(s.pane)}' if s.pane else "") for s in behind]
        wires = [[a, s.id, "other" if a in others else "yours"] for s in behind for a in s.after]
        wires += [[s.id, g, "other" if set(s.after) <= others else ""]
                  for s in behind for g in s.gives]
        cols = [("Your move", first), ("Stuck behind it <span>(click to open the session)</span>",
                                       stuck), ("What you get", [node(g, "out") for g in gains])]
        return ('<section class="flow"><svg id="wires" aria-hidden="true"></svg>' + "".join(
            f'<div class="col"><h3>{h}</h3>{"".join(nodes)}</div>' for h, nodes in cols)
            + "</section>" + _json("wiredata", wires)) if d.stuck else ""

    def progress(self, parts: list[Count]) -> str:
        """Cells to count for a few dozen, a split bar for more."""
        total = sum(p.count for p in parts)
        if total <= 40:
            cols = next((c for c in (10, 9, 8, 7) if total > 10 and not total % c), 10)
            drawn = (f'<div class="cells" style="--c:{cols}" aria-hidden="true">' + "".join(
                f'<i class="{p.kind}"></i>' * p.count for p in parts))
        else:
            drawn = '<div class="split" aria-hidden="true">' + "".join(
                f'<i class="{p.kind}" style="flex:{p.count}"></i>' for p in parts)
        return drawn + "</div>" + _legend((p.kind, f"{p.count:,} {p.label}") for p in parts)

    def evidence(self, d: Decision) -> str:
        if d.image and (src := picture(d.image)):  # else gone since: what it has without one
            return f'<img src="{src}" alt="{escape(d.image_alt)}">'
        got, parts = d.pr and self.prs[d.pr.ref], d.progress
        # Nothing runs on one that conflicts, so its old counts would read as fine.
        if got and not parts and got["mergeable"] != "CONFLICTING":
            parts = [Count(label=f"check{'' if n == 1 else 's'} {how}", count=n, kind=kind)
                     for n, how, kind in zip(checks(got), ("passed", "failed", "running"),
                                             ("done", "failed", "rest"), strict=True) if n]
        return self.progress(parts) if parts else ""

    def decision(self, d: Decision) -> str:
        asked = [self.at[p] for p in d.panes if p in self.at and waits(self.panes[p])]
        wait = f"Waiting {ago(self.now - min(asked))}" if asked else ""
        seen = self.evidence(d)
        who = "".join(self.session(p, watch=waits(self.panes[p])) for p in d.panes)
        snoozes = waiting(d, self.panes)
        return (f'<article class="dec" id="d-{escape(d.id)}"><button class="head" '
                f'aria-expanded="false"><b>{escape(d.question)}</b>'
                f'<span class="why">{escape(d.advice)}</span><span class="wt">{wait}</span>'
                f'</button><div class="who">{who}</div>'
                f'<div class="body{"" if seen else " plain"}"><div class="vis">{seen}</div>'
                f'{self.facts(d.facts)}{self.frees(d)}<div class="act">'
                + "".join(self.button(b, main=not i) for i, b in enumerate(d.buttons))
                + "".join(self.snooze(p, len(snoozes) > 1) for p in snoozes)
                + self.links(d.links) + "</div></div>"
                + (self.pr(d.pr, inner=True) if d.pr else "") + "</article>")

    def frees(self, d: Decision) -> str:
        """The map's wires from this decision in words, for a phone, which has no room for it."""
        behind = [s for s in self.data.stuck if d.id in s.after]
        gains = [g.title for g in self.data.gains if any(g.id in s.gives for s in behind)]
        moves = {x.id: x.title for x in self.data.others} | {
            x.id: x.move for x in self.data.decisions}

        def freed(s: Stuck) -> str:
            more = " and ".join(moves[a] for a in s.after if a != d.id)
            return escape(f"{s.title} (once also: {more})" if more else s.title)
        return (f'<dl class="frees"><dt>Frees</dt><dd>{", ".join(map(freed, behind))}</dd>'
                f'<dt>You get</dt><dd>{", ".join(map(escape, gains)) or "Nothing more"}'
                "</dd></dl>") if behind else ""

    def pr(self, p: Pull, *, inner: bool = False, act: str = "", who: str = "") -> str:
        """A pull request's row, which opens on its summary, its size and every file."""
        repo, _, number = p.ref.partition("#")
        url, got = f"https://github.com/{repo}/pull/{number}", self.prs[p.ref]
        title = "See the pull request" if inner else escape(p.title)
        meta, size, split, rest = "could not be read from GitHub", "", "", ""
        if got:
            meta = escape(standing(got))
            size = (f'<span class="ln"><em>+{got["additions"]:,}</em> '
                    f'<s>−{got["deletions"]:,}</s></span>')
            if more := got["changedFiles"] - len(got["files"]):  # GitHub lists the first hundred
                rest = f'<p class="cap">{_n(more, "more file")}, on GitHub</p>'
            lines = {k: sum(f[1] + f[2] for f in got["files"] if f[3] == k) for k in KINDS}
            split = ('<div class="split">' + "".join(
                f'<i class="{k}" style="flex:{v}"></i>' for k, v in lines.items() if v) + "</div>"
                + _legend((k, f"{k} {v:,}") for k, v in lines.items() if v))
        return (f'<div class="pr{" in" if inner else ""}" data-pr="{escape(p.ref)}">'
                f'<button class="prh" aria-expanded="false"><span class="pt"><b>{title}</b>'
                f"<small>#{number} · {meta}</small></span>{size}</button>"
                + (f'<div class="pa">{act}</div>' if act else "")
                + f'<div class="prb" hidden><div>{self.facts(p.facts)}{split}<p class="more">'
                f'{self.links(p.links)}{self.link(url, "Open on GitHub")}{who}</p></div>'
                f'<div class="fl" data-gh="{escape(url)}/files"></div>{rest}</div></div>')

    def held(self, h: Held) -> str:
        def item(i: Item) -> str:
            to = self.href(i.url) if i.url else self.pane(i.pane) if i.pane else ""
            tag = f'a target="_blank" href="{to}"' if to else "div"
            said = (f" Its session was last active {ago(self.now - self.at[i.pane])} ago."
                    if i.pane in self.at else " When its session was last active is not known."
                    if i.pane else "")
            return (f'<li><{tag} class="item"><b>{escape(i.title)}</b>'
                    f'<small>{escape(i.note)}</small><small class="how">'
                    f"{escape(i.checked + said)}</small>"
                    f"</{tag.split(maxsplit=1)[0]}>"
                    f'{self.session(i.pane) if i.url else ""}</li>')
        return (f'<div class="lane{" risk" if h.risk else ""}"><h3>{escape(h.heading)}</h3>'
                f'<ul>{"".join(map(item, h.items))}</ul></div>')

    def quiet(self, holding: set[str]) -> str:
        """Every session a dot, by area and by how long its conversation has really been quiet."""
        area = {p: a for a, ps in self.data.areas.items() for p in ps}
        rows: dict[str, list[list[str]]] = {}
        for p in self.panes:
            row = rows.setdefault(area.get(p, "Everything else"), [[], [], [], []])
            if p in self.at:
                days = (self.now - self.at[p]) / DAY
                row[(days >= 1) + (days >= 7) + (days >= 14)].append(p)

        def idle(row: list[list[str]]) -> int:
            return sum(p not in holding for b in row[2:] for p in b)

        def dot(p: str) -> str:
            return (f'<a class="{"yours" if p in holding else ""}" target="_blank" '
                    f'href="{self.pane(p)}" aria-label="{self.name(p)}" {self.hover(p)}></a>')
        count, undated = sum(map(idle, rows.values())), len(self.panes) - sum(
            len(b) for row in rows.values() for b in row)
        drawn = "".join(
            f'<div class="r"><b>{escape(a)}</b>' + "".join(
                '<div class="c">' + "".join(map(dot, sorted(b, key=lambda p: p not in holding)))
                + "</div>" for b in row) + f'<span class="n">{idle(row)}</span></div>'
            for a, row in sorted(rows.items(), key=lambda r: -idle(r[1])))
        return (f"<h2>{count} of your {_n(len(self.panes), 'session')} "
                f"{'has' if count == 1 else 'have'} been quiet for over a week</h2>"
                '<p class="sub">Nothing on this page waits on them, so look at these first if you '
                "want fewer open. Each dot is a session: click it to open it.</p>"
                + _legend([("yours", "Needs you, or is holding something"),
                           ("quiet", "Everything else")])
                + '<section class="sit"><div class="r hd"><span></span>'
                + "".join(f"<span>{b}</span>" for b in BUCKETS)
                + f'<span class="n">Over a week</span></div>{drawn}</section>'
                + (f'<p class="cap">Not drawn: {_n(undated, "session")} with no date that could be '
                   "read.</p>" if undated else ""))

    def html(self) -> str:
        d, parts = self.data, []
        held = {i.pane for h in d.held for i in h.items if i.pane}
        n = len(d.decisions)
        lead = (f"{_n(n, 'thing')} need{'s' if n == 1 else ''} a decision from you."
                if n else "No question needs a decision from you.")
        if k := len(held):
            lead += (f" Another {_n(k, 'session')} look{'s' if k == 1 else ''} finished but "
                     f"{'is' if k == 1 else 'are'} holding something for you.")
        stamp = datetime.fromtimestamp(self.now).astimezone()
        parts += [f'<header><p class="date">{stamp:%A %-d %B, %-I:%M %p}</p>'
                  f'<h1>{escape(d.headline)}</h1><p class="lead">{lead}</p>'
                  + (f'<p class="since">{escape(d.since)}</p>' if d.since else "") + "</header>",
                  self.flow()]
        if d.decisions:
            parts.append('<h2>Decisions</h2><p class="sub">Every button shows you the message '
                         f'before it sends.</p><section class="decs">'
                         f'{"".join(map(self.decision, d.decisions))}</section>')
        if d.ready:
            parts.append('<h2>Ready to merge</h2><p class="sub">Open one to see what it does, '
                         "what to watch out for, and every file.</p>"
                         '<section class="prlist">' + "".join(self.pr(
                             r.pr, act=(r.button and self.button(r.button, main=False)) or "",
                             who=self.session(r.pane)) for r in d.ready) + "</section>")
        if d.left_out:
            parts.append('<h3 class="out">Other pull requests that wait on you, and why they are '
                         "not here</h3>" + "".join(
                             f'<p class="cap">{escape(x.why)} {" ".join(map(self.ref, x.refs))}</p>'
                             for x in d.left_out))
        if d.held:
            parts.append('<h2>Finished, but waiting for you</h2><p class="sub">These asked no '
                         "question, so Needs you doesn't list them.</p>"
                         f'<section class="lanes">{"".join(map(self.held, d.held))}</section>')
        parts.append(self.quiet({p for _, p in panes_named(d) if p}))
        if d.settled or d.unchecked:
            parts.append("<h2>How far to trust this</h2><ul class='notes'>" + "".join(
                f"<li>{self.session(s.pane)} {escape(s.why)}</li>" for s in d.settled) + "".join(
                f"<li>Not checked: {escape(x)}</li>" for x in d.unchecked) + "</ul>")
        font = base64.b64encode((HERE / "geist.woff2").read_bytes()).decode()
        css = (HERE / "help_page.css").read_text().replace("{font}", font)
        files = {ref: p["files"] for ref, p in self.prs.items() if p}
        return (f'<!doctype html>\n<html lang="en"><head><meta charset="utf-8"><meta '
                f'name="viewport" content="width=device-width, initial-scale=1"><title>{TITLE}'
                f"</title><style>{css}</style></head><body>{''.join(parts)}"
                f"{_json('prdata', files)}<script>{(HERE / 'help_page.js').read_text()}</script>"
                "</body></html>\n")


def _legend(rows) -> str:
    return '<p class="leg">' + "".join(
        f'<span><i class="{cls}"></i>{escape(label)}</span>' for cls, label in rows) + "</p>"


def _json(name: str, value) -> str:
    """Data for the page's script: "<" escaped, so nothing in it can end the element."""
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")
    return f'<script type="application/json" id="{name}">{text}</script>'


def made_here(folder: Path) -> bool:
    """Whether Help may write its page in this folder: it made what is there, if anything is."""
    return not folder.is_symlink() and (
        not folder.exists() or scratch.load(folder / "meta.json", {}).get("made_by") == "help")


def note(folder: Path, pane: str | None = None, *, held: bool = False, **fields: str) -> None:
    """Write the page's meta.json: `fields` over what it holds, by `pane` from now on. Never
    over a page another maker took the folder for. `held`: the caller holds its lock."""
    with nullcontext() if held else scratch.locked(folder):
        meta = scratch.load(folder / "meta.json", {})  # a pane joins only a page it marked
        if meta.get("made_by") != "help" and (meta or (pane and any(folder.iterdir()))):
            raise ValueError(f"{folder} holds a page that Catch up did not make")
        # A new writer, or a new run in the same pane: drop what scratch worked out of the last.
        if "created" in fields or (pane and pane != meta.get("pane")):
            meta = {k: v for k, v in meta.items()
                    if k not in ("server", "generated", "agent_session", "agent_pane")}
        meta = {"title": TITLE, "created": datetime.now().astimezone().isoformat("T", "seconds"),
                **meta, **({"pane": pane} if pane else {}), **fields}
        text = json.dumps({k: v for k, v in meta.items() if v}, indent=1) + "\n"
        scratch.replace(folder / "meta.json", folder.parent, lambda tmp: tmp.write_text(text))


def main(args: list[str]) -> str | None:
    """Render the page; what is wrong, when something is."""
    if len(args) not in (2, 3, 4):
        return __doc__
    source, folder = Path(args[0]), Path(args[1]).absolute()
    # Whose page: its pane, and when it began: the run that launched it (RUN, its `created`),
    # else read before the data, so a tap meanwhile shows.
    run = scratch.load(folder / "meta.json", {}) | ({"created": args[3]} if args[3:] else {})
    try:
        data = Help.model_validate_json(source.read_text())
    except ValidationError as e:
        return "\n".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
    url = args[2] if args[2:] else "http://127.0.0.1:18030"
    with urllib.request.urlopen(f"{url}/api/state", timeout=30) as reply:
        states = json.load(reply)["panes"]
    panes = {s["pane_id"]: s for s in states if s.get("tool") in AGENTS}
    def holding(held: dict[str, str]) -> list[str]:
        return [f"{p.ref} is held ({held[p.ref.lower()]}): put it in left_out with that reason"
                for p in pulls(data) if p.ref.lower() in held]
    listed, held, unsure = deciding(url)
    if wrong := problems(data, panes, run.get("pane")) + unplaced(data, listed) + holding(held):
        return "\n".join(wrong)
    prs = {p.ref: pull(p.ref) for p in pulls(data)}
    held |= deciding(url)[1]  # again after those lookups: a hold put on meanwhile stands
    if wrong := holding(held) + [
            f"{ref} is {p['state'].lower()} now: check what still needs the person"
            for ref, p in prs.items() if p and p["state"] != "OPEN"] + [
            f"{r.pr.ref} {why}, so it is not ready: make it a decision or leave it out"
            for r in data.ready if (p := prs[r.pr.ref]) and (why := blocked(p))]:
        return "\n".join(wrong)
    data.unchecked += [unsure] if unsure else []
    page = Page(data, panes, said(panes), prs, time.time()).html()
    if not made_here(folder):
        return f"{folder} holds a page that Catch up did not make"
    for _ in range(3):  # again while Archive moves the folder away under it
        try:
            folder.mkdir()
            fresh = True
        except FileExistsError:
            fresh = False
        try:
            with scratch.locked(folder) as fd:  # checked and written as one
                if folder.stat().st_ino != os.fstat(fd).st_ino:
                    continue
                if not (made_here(folder) or (fresh and not any(folder.iterdir()))):
                    return f"{folder} holds a page that Catch up did not make"
                now = scratch.load(folder / "meta.json", {})
                if (now or not fresh) and now.get("created") != run.get("created"):
                    return "A new Catch up run began while this page was drawn: not saved"
                if fresh:  # made here (Archive took the last one): it carries on that run
                    note(folder, run.get("pane"), held=True, made_by="help",
                         **({"created": run["created"]} if run.get("created") else {}))
                scratch.replace(folder / "index.html", folder.parent,
                                lambda tmp: tmp.write_text(page))
                note(folder, held=True, description=data.headline, updating="", made_by="help")
                break
        except FileNotFoundError:
            continue
    else:
        return f"{folder} kept moving while the page was saved: run this again"
    scratch.save(source.with_name(f"{source.stem}-last.json"), {"asked": [
        *(d.question for d in data.decisions), *(r.pr.ref for r in data.ready)]})
    sys.stdout.writelines(f"{ref} could not be read from GitHub, and its row says so\n"
                          for ref, p in prs.items() if not p)
    return None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
