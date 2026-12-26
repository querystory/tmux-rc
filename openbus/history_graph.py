"""`tmux-rc history-graph`: the last few days of your agent sessions as one picture, in the
format of the fleet charts people post. You and your agents sit in boxes at the top, every
session is a circle below, and lines join each session to whoever started it and to the
sessions it shares a PR, a branch or a parent with. It reads the agent-history index and
local git only: no network, no GitHub, no model call. docs/history-graph.md has the why."""

import argparse
import collections
import contextlib
import functools
import hashlib
import html
import itertools
import json
import math
import os
import random
import shutil
import string
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from . import accounts, agent_history, transcript
from .worktrees import _git

W, PAD, TOP, BOX_H, GAP = 1500, 60, 150, 60, 4
CAP = 12  # a key more sessions share links each only to the biggest, or it draws a hairball
GREEN, SLATE, GREY, OTHER = "#1f5c3a", "#46536a", "#6b6b6b", "#bab0ac"
COLOURS = ("#4e79a7", "#f28e2b", "#59a14f", "#e15759", "#76b7b2", "#edc948", "#b07aa1",
           "#ff9da7", "#9c755f")
_RECONCILED = [0.0]  # graph(): when it last brought the index up to date
_RECONCILING = threading.Lock()  # and a request meanwhile waits for it, never reads it half done
TRUNK = {"main", "master", "HEAD"}  # every session shares these: not a link


def _repo(cwd: str) -> tuple[str, str, set[str]] | None:
    """(git common dir, name, origins) of the repository a session ran in, a worktree folded
    into its own; a folder that is gone asks its nearest surviving parent. None outside any."""
    return _checkout(next((p for p in (Path(cwd), *Path(cwd).parents) if p.is_dir()), Path("/")))


@functools.cache  # per folder: a thousand gone batch folders share one surviving parent
def _checkout(folder: Path) -> tuple[str, str, set[str]] | None:
    """Named once per repository, from its origin, else its main worktree's folder, so every
    worktree shows one name whatever remote it fetches from. Its origins are every URL
    origin has, shared and this worktree's own, as written and as insteadOf rewrites them:
    each a host/owner/name a PR link can match."""
    common = _git("-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return None
    name, shared, written = _shared(common.strip())
    own = _git("-C", str(folder), "config", "--get-all", "remote.origin.url") or ""
    if own != written:  # this worktree has its own origin: as insteadOf rewrites it too
        own += "\n" + (_git("-C", str(folder), "remote", "get-url", "--all", "origin") or "")
    return common.strip(), name, shared | _aliases(own)


@functools.cache  # per repository: its worktrees share these
def _shared(common: str) -> tuple[str, set[str], str]:
    """(name, aliases, origin's URLs as written) of a repository."""
    first = _remote((_git("--git-dir", common, "remote", "get-url", "origin") or "").strip())
    listing = _git("--git-dir", common, "worktree", "list", "--porcelain") or ""
    main = listing.partition("\n")[0].removeprefix("worktree ") or common
    rewritten, written = (_git("--git-dir", common, *ask) or "" for ask in (
        ("remote", "get-url", "--all", "origin"), ("config", "--get-all", "remote.origin.url")))
    name = first[2] if first else Path(main).name.removesuffix(".git")
    return name, _aliases(rewritten, written), written


def _aliases(*outputs: str) -> set[str]:
    """The aliases of the remote URLs in git's outputs, one URL a line."""
    return {_alias(r) for u in "\n".join(outputs).split() if (r := _remote(u))}


def _remote(url: str, pr: bool = False) -> tuple[str, str, str] | None:
    """(host, owner or group path, name) of a remote URL (https, ssh or scp form), or with
    `pr` of a PR link; None if it names no repository."""
    if "://" in url:
        try:
            host, path = urlsplit(url).hostname or "", urlsplit(url).path
        except ValueError:  # a malformed remote is no alias
            return None
    else:
        host, _, path = url.partition(":")
        host = host.rpartition("@")[2]
    head, pull, number = path.rstrip("/").rpartition("/pull/")
    path = head if pr and pull and number.isdigit() else path
    parts = path.strip("/").removesuffix(".git").split("/")
    host = "github.com" if host.lower() == "ssh.github.com" else host  # GitHub's SSH over 443
    return (host, "/".join(parts[:-1]), parts[-1]) if host and len(parts) > 1 else None


def _alias(remote: tuple[str, str, str]) -> str:
    return "/".join(remote).lower()


def _throwaway(cwd: str) -> bool:
    """A system temp folder. Nothing on disk says who started an Antigravity run (Freehand
    marks its headless ones), but a batch of them runs in fresh temp folders and a person
    seldom opens one there, so a session in one counts as an agent's."""
    return any(cwd == t or cwd.startswith(t + "/") for t in _temp())


@functools.cache
def _temp() -> set[str]:
    """The system temp roots, as tempfile would find them, without needing one writable."""
    found = (os.environ.get(k) for k in ("TMPDIR", "TEMP", "TMP"))
    return {"/tmp", "/var/tmp", *(os.path.abspath(t) for t in found if t)}


def _typed(path: str) -> int:
    """How many messages a person typed into the session of this index entry; none if it
    has since been expunged. Read again once the index rewrites the entry: the daemon asks
    for weeks while sessions go on."""
    try:
        st = os.stat(path)  # a rewrite keeps the transcript's mtime: inode and size tell it
        return _typed_at(path, (st.st_mtime_ns, st.st_ino, st.st_size))
    except OSError:
        return 0


@functools.lru_cache(maxsize=50000)
def _typed_at(path: str, _version: tuple) -> int:
    return len(agent_history.typed({"entry": path}))


def _headless(e: dict) -> bool:
    """Nobody typed into it: every prompt came from a program (Claude's -p, Codex's exec,
    an exec resume of a thread a person started keeps theirs), Freehand ran it headless, or
    it sits in a temp folder."""
    return (not _typed(e["entry"]) or e.get("entrypoint") == "headless"
            or _throwaway(e.get("cwd") or "/"))


def _place(e: dict, known: dict) -> tuple[str, str, list[str], list[str]]:
    """(repository's identity, its name, branches other than trunk, PRs) of an index entry.
    The identity, a git common dir, tells apart two repositories of one name; only the name
    is drawn. A removed sibling worktree has no checkout above it, but PRs all on one
    repository name it, and `known` ({origin: {(common dir, name)}} of the checkouts seen)
    finds that repository's checkout when exactly one has that origin."""
    prs, cwd = e.get("prs") or [], e.get("cwd") or ""
    found = _repo(cwd) if cwd else None
    named = {_alias(r) for p in prs if (r := _remote(p, pr=True))}
    if not found and len(named) == 1 and not (cwd and Path(cwd).is_dir()):
        origin = named.pop()
        matches = known.get(origin, set())  # two clones of it: the PR can't say which
        found = next(iter(matches)) if len(matches) == 1 else (
            origin, next(r[2] for p in prs if (r := _remote(p, pr=True))))
    if not found:  # Antigravity may know no folder at all
        name = "temp folders" if _throwaway(cwd) else Path(cwd).name or cwd or "no folder"
        found = (name, name)
    return found[0], found[1], [b for b in e.get("branches") or [] if b not in TRUNK], prs


def _size(e: dict) -> int:
    """The bytes of the session's conversation; none for one whose source is shared by every
    session (opencode's database). A Codex thread's is its latest rollout: finding a resumed
    thread's earlier ones takes a glob per thread, near a minute for a few thousand."""
    if not isinstance(e.get("source"), str):
        return 0
    total = 0
    codex = e.get("harness") == "codex"
    for path in [e["source"]] if codex else agent_history._transcripts(e):  # noqa: SLF001
        with contextlib.suppress(OSError):
            total += Path(path).stat().st_size
    return total


def _account(e: dict) -> tuple[str, str]:
    """The account a session ran under, named by the config dir it was written in:
    ~/.claude-personal is claude-personal, and one outside home takes its parent's name too
    (/srv/first/codex is first-codex), so two folders of one name stay apart. agent_history
    finds Claude's, Codex's and agy's; any other harness's is the dotted dir under home its
    transcript sits in (~/.omp-work), else the harness itself, as opencode's shared database.
    A dir name holds no email, so the label is safe to show. With it, the dir itself, which
    the app's account filter matches on (its accounts are config dirs too), "" for none."""
    source = e.get("source") if isinstance(e.get("source"), str) else ""
    found, home, path = agent_history.account_of(e) if source else None, Path.home(), Path(source)
    if not found and path.is_relative_to(home) and len(path.parts) > len(home.parts):
        top = home / path.parts[len(home.parts)]
        shared = top.name in {".local", ".config", ".cache"}
        found = top if top.name.startswith(".") and not shared else None
    if not found:
        return e.get("harness") or "", ""
    found = Path(found)
    name = found.name.lstrip(".")
    return name if found.parent == home else f"{found.parent.name}-{name}", str(found)


def _nid(e: dict) -> str:
    """A node's id: harness, parent and session, since some harnesses name a subagent only
    within its parent (omp's "reviewer")."""
    return f"{e.get('harness')}:{e.get('parent_session') or ''}/{e['session_id']}"


def _root(e: dict, by_sid: dict) -> dict:
    """The top of an entry's family (subagents nest), or {} where the index lost a parent."""
    root, seen = e, set()
    while root.get("parent_session") and id(root) not in seen:
        seen.add(id(root))
        root = by_sid.get((root.get("harness"), root["parent_session"]), {})
    return root


def sessions(days: int, split: bool = False) -> list[dict]:
    """A circle per session active in the last `days`, from the index, except that headless
    runs (Codex's exec, Claude's -p) and their subagents fold into one circle per repository
    and branch, else PR, else one for the rest: a loop of review passes is one job, as a CI
    chart folds one job's runs. Size is the transcripts' bytes, mostly tool output: the
    nearest thing on disk to work."""
    since = time.time() - days * 86400
    entries = sorted(agent_history._entries(), key=lambda e: e["entry"])  # noqa: SLF001
    by_sid = {(e.get("harness"), e.get("session_id")): e for e in entries}
    when = agent_history._when  # noqa: SLF001
    recent = [e for e in entries if when(e.get("last_active")) >= since]
    roots = {id(e): _root(e, by_sid) for e in recent}
    known = collections.defaultdict(set)  # {origin: {(common dir, name)}} of every checkout
    for e in [*recent, *roots.values()]:
        found = _repo(e["cwd"]) if e.get("cwd") else None
        for alias in found[2] if found else ():
            known[alias].add(found[:2])
    out, loops = [], {}
    for e in recent:
        root = roots[id(e)]
        (key, repo, branches, prs), parent = _place(e, known), e.get("parent_session")
        up = by_sid.get((e.get("harness"), parent))
        n = {"id": _nid(e), "repo": repo, "size": _size(e), "parent": up and _nid(up), "runs": 1,
             "title": e.get("title") or "", "messages": 0 if parent else _typed(e["entry"]),
             "sid": e.get("session_id") or "",
             "last": when(e.get("last_active")), "tool": e.get("harness") or "",
             # a subagent's account is its family's
             **dict(zip(("account", "account_dir"), _account(root or e), strict=True)),
             "keys": {("pr", p) for p in prs} | {("branch", key, b) for b in branches}}
        n["steered"] = bool(n["messages"]) and not _headless(e)
        if not (root and _headless(root)):
            out.append(n)
            continue
        key, repo, branches, prs = _place(root, known)  # its root's branch, else PR
        job = ("branch", key, branches[0]) if branches else ("pr", prs[0]) if prs else ()
        # NUL: in no name or branch. `split` (the app's top row): one per tool and account too.
        loop_id = "\0".join(("loop", key, *job, *(n["tool"], n["account_dir"]) * split))
        if loop_id not in loops:  # the job's own key links it, even with the root gone
            loops[loop_id] = {**n, "id": loop_id, "parent": None, "size": 0, "runs": 0,
                              "keys": {job} if job else set(), "title": "", "repo": repo, "sid": ""}
            out.append(loops[loop_id])
        loop = loops[loop_id]
        loop["size"], loop["runs"] = loop["size"] + n["size"], loop["runs"] + 1
        loop["last"] = max(loop["last"], n["last"])
        loop["keys"] |= n["keys"]
    return out


def _areas(nodes: list[dict], names: dict | None) -> list[str]:
    """Name each node's area, biggest first: its repository, or with `names` (censored)
    the name it maps to, else Project A, B, ... Past nine, areas fold into Other."""
    work = collections.Counter()
    for n in nodes:
        work[n["repo"]] += n["size"] + 1
    taken = set((names or {}).values())  # a map may itself say "Project A"
    unnamed = (a for i in itertools.count() if (a := f"Project {string.ascii_uppercase[i]}"
               if i < 26 else f"Project {i + 1}") not in taken)
    label = {r: r if names is None else names.get(r) or next(unnamed)
             for r, _ in work.most_common()}
    area_work = collections.Counter()
    for r, w in work.items():
        area_work[label[r]] += w
    kept = [a for a, _ in area_work.most_common() if a != "Other"][:len(COLOURS)]
    for n in nodes:
        n["area"] = label[n["repo"]] if label[n["repo"]] in kept else "Other"
    return kept + ["Other"] * any(n["area"] == "Other" for n in nodes)


def _edges(nodes: list[dict]) -> collections.Counter:
    """{(a, b): how many keys they share}: PRs, branches, and a subagent's parent."""
    members, weight = collections.defaultdict(list), collections.Counter()
    ids = {n["id"] for n in nodes}
    for n in nodes:
        for k in sorted(n["keys"]):  # sorted: the same history draws the same picture
            members[k].append(n)
    for ms in members.values():
        hub = max(ms, key=lambda n: n["size"])
        pairs = ([(hub, m) for m in ms if m is not hub] if len(ms) > CAP
                 else itertools.combinations(ms, 2))
        for a, b in pairs:
            weight[tuple(sorted((a["id"], b["id"])))] += 1
    for n in nodes:
        if n["parent"] in ids:
            weight[tuple(sorted((n["id"], n["parent"])))] += 1
    return weight


def dollars(text: object) -> float | None:
    """The dollars a pane's status line gives, its parts summed ("$0.09 (+$0.18)" is 0.27),
    or None where it gives none."""
    found = []
    for part in str(text or "").split("$")[1:]:
        number = "".join(itertools.takewhile(lambda c: c.isdigit() or c in ".,", part))
        with contextlib.suppress(ValueError):
            found.append(float(number.replace(",", "")))
    total = sum(found)
    return total if found and math.isfinite(total) else None  # 300 digits overflow to inf


def pane_costs(states) -> dict[str, float]:
    """{agent session id: dollars} from the panes open now: a session still in a pane says on
    its status line what it has cost so far. Nothing else on this machine records a
    session's cost, so a session no longer in a pane has none to show. A pane's transcript
    names its session (the state's `turn` is "<transcript>:<hash>": Claude's file is the
    session id, Codex's a rollout the thread id is read from). omp and others are known by
    a screen fingerprint only, with no session to join, so theirs read as no cost data."""
    out = {}
    for s in states:
        name = str(s.get("turn") or "").split(":")[0]
        sid = transcript._rollout_thread(name) or name.removesuffix(".jsonl")  # noqa: SLF001
        usd = dollars(s.get("cost"))
        if len(sid) == 36 and usd is not None:  # a session id is a UUID
            out[sid] = usd
    return out


def graph(days: float, costs: dict | None = None) -> dict:
    """The picture's data for the app's Fleet graph in History mode (/api/history-graph): each
    session's area, colour, size and who started it, and the links draw() would join. The app
    lays it out itself, at the size of the screen it has. The index is brought up to date at
    most every ten minutes first, as the CLI does each run: Codex sessions reach it no other way."""
    with _RECONCILING:
        if time.time() - _RECONCILED[0] > 600:
            own = os.path.realpath(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
            others = dict.fromkeys(os.path.realpath(h) for h in accounts.codex_homes())
            for home in [None, *(h for h in others if h != own)]:
                agent_history.reconcile(home)  # the daemon's own home, then each other account
            _RECONCILED[0] = time.time()
    nodes = sessions(days, split=True)
    areas = _areas(nodes, None)
    colour = dict(zip(areas, COLOURS, strict=False)) | {"Other": OTHER}
    index = {n["id"]: i for i, n in enumerate(nodes)}
    def price(n: dict) -> dict:  # a session with no cost on record sends none: never $0
        return {"cost": costs[n["sid"]]} if n.get("sid") in (costs or {}) else {}
    keep = ("title", "area", "repo", "size", "steered", "runs", "messages", "last", "tool",
            "account", "account_dir")
    return {"areas": [[a, colour[a]] for a in areas],
            "sessions": [{k: n[k] for k in keep} | price(n) | {
                "id": hashlib.sha256(n["id"].encode()).hexdigest()[:12],  # stable, and no path
                "parent": index.get(n["parent"], -1),
                "branch": next((k[2] for k in sorted(n["keys"]) if k[0] == "branch"), "")}
                for n in nodes],
            "links": [[index[a], index[b]] for a, b in _edges(nodes)]}


def _radius(n: dict) -> float:
    """Log scale: transcripts run from kilobytes to hundreds of megabytes."""
    return 3 + 4 * math.log2(1 + n["size"] / 20000)


def _pack(radii: list[float]) -> list[tuple[float, float]]:
    """Each circle at the first free point of a spiral out from the centre, in order, as a
    word cloud places words: no physics, so no numpy, and the same input draws the same."""
    cell = 2 * max(radii) + GAP
    grid, out, theta = collections.defaultdict(list), [], 0.0
    for r in radii:
        theta = max(0.0, theta - 2 * math.pi)  # a turn back: a small one may fit a gap
        while True:
            x, y = 1.6 * theta * math.cos(theta), 1.6 * theta * math.sin(theta)
            gx, gy = int(x // cell), int(y // cell)
            if all(math.hypot(x - ox, y - oy) >= r + orr + GAP for i in (-1, 0, 1)
                   for j in (-1, 0, 1) for ox, oy, orr in grid[gx + i, gy + j]):
                break
            theta += max(2, r / 2) / max(1.6 * theta, 3)  # a few px along the curve per try
        grid[gx, gy].append((x, y, r))
        out.append((x, y))
    return out


def _layout(nodes: list[dict], edges, heads: dict) -> tuple[float, list]:
    """Set each node's x, y and r: an area is one packed blob, its linked sessions side by
    side; blobs fill rows, biggest first. Returns the bottom of the last row and where each
    area's name goes."""
    group = {n["id"]: n["id"] for n in nodes}  # union-find: linked sessions pack together
    def find(i):
        while group[i] != i:
            group[i] = i = group[group[i]]
        return i
    for a, b in edges:
        group[find(a)] = find(b)
    weight = collections.Counter()
    for n in nodes:
        n["r"] = _radius(n)
        weight[find(n["id"])] += n["size"]
    # Shrink every circle alike until the biggest area, packed about 60% full, fits a row.
    need = max(2 * math.sqrt(sum((n["r"] + GAP) ** 2 for n in nodes if n["area"] == a) / 0.6)
               for a in heads)
    for n in nodes:
        n["r"] *= min(1.0, (W - 2 * PAD) / need)
    groups = []
    for area, head in heads.items():
        ms = sorted((n for n in nodes if n["area"] == area),
                    key=lambda n: (-weight[find(n["id"])], find(n["id"]), -n["size"]))
        for n, (x, y) in zip(ms, _pack([n["r"] for n in ms]), strict=True):
            n["x"], n["y"] = x, y
        groups.append((area, head, ms))
    # The estimate can still leave an area too wide: shrink every area alike to fit it.
    k = min(1.0, (W - 2 * PAD) / max(max(n["x"] + n["r"] for n in ms)
                                     - min(n["x"] - n["r"] for n in ms) for *_, ms in groups))
    for n in nodes:
        n["x"], n["y"], n["r"] = n["x"] * k, n["y"] * k, n["r"] * k
    blobs = []
    for area, head, ms in groups:
        x0, x1 = min(n["x"] - n["r"] for n in ms), max(n["x"] + n["r"] for n in ms)
        y0, y1 = min(n["y"] - n["r"] for n in ms), max(n["y"] + n["r"] for n in ms)
        blobs.append((area, ms, x0, y0, max(x1 - x0, _width(head) + 20), y1 - y0))
    y, rows, labels = TOP + BOX_H + 120, [[]], []
    for blob in blobs:
        if rows[-1] and sum(b[4] for b in rows[-1]) + 50 * len(rows[-1]) + blob[4] > W - 2 * PAD:
            rows.append([])
        rows[-1].append(blob)
    for row in rows:
        x = (W - sum(b[4] for b in row) - 50 * (len(row) - 1)) / 2
        for area, ms, x0, y0, w, _ in row:
            dx = x - x0 + (w - (max(n["x"] + n["r"] for n in ms) - x0)) / 2
            for n in ms:
                n["x"], n["y"] = n["x"] + dx, n["y"] + y + 30 - y0
            labels.append((x + w / 2, y + 12, area))
            x += w + 50
        y += max(b[5] for b in row) + 90
    return y, labels


def _text(x, y, body, size, fill="#333", extra="") -> str:
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{fill}" {extra}>'
            f'{html.escape(_xml(str(body)))}</text>')


def _headings(areas: list[str]) -> dict:
    """{area: its heading}: the whole name, spaced as SVG shows it, where it fits a row
    (with room for a number), else its start and end cut to fit, numbered if that matches
    another heading."""
    bases, room = {}, W - 2 * PAD - 20 - _width(" 99")
    for area in areas:
        head = " ".join(_xml(area).split())
        if _width(head) > room:
            tail, start = head[-12:], ""
            budget = room - _width("..." + tail)
            for c in head[:-12]:
                budget -= _width(c)
                if budget < 0:
                    break
                start += c
            head = f"{start}...{tail}"
        bases[area] = head
    out, used = {}, set(bases.values())  # a number never takes another area's own heading
    for area, base in bases.items():
        out[area] = base if base not in out.values() else next(
            f"{base} {i}" for i in itertools.count(2) if f"{base} {i}" not in used)
        used.add(out[area])
    return out


def _width(text: str) -> float:
    """Pixels a bold 17px heading takes, generously (a row of Ms): full-width letters more."""
    return sum(18 if unicodedata.east_asian_width(c) in "WF" else 15 for c in text)


def _xml(text: str) -> str:
    """Only characters XML 1.0 allows: a title may hold any."""
    return "".join(c for c in text if c in "\t\n\r" or " " <= c <= "\ud7ff"
                   or "\ue000" <= c <= "\ufffd" or c >= "\U00010000")


def _path(d, stroke, width, opacity) -> str:
    return (f'<path d="{d}" fill="none" stroke="{stroke}" stroke-width="{width:.1f}" '
            f'opacity="{opacity:.2f}"/>')


def _titles(steered: list[dict]) -> dict:
    """{id: (x, y, anchor, title)} for the busiest sessions you steered: each title beside,
    before, above or below its circle, wherever it covers no other title or titled circle,
    and left out where none is free."""
    def box(x, y, anchor, width):
        x0 = x - {"start": 0, "end": width, "middle": width / 2}[anchor]
        return x0 - 3, y - 15, x0 + width + 3, y + 6
    busiest = sorted((n for n in steered if n["title"]), key=lambda n: -n["messages"])[:12]
    taken = [(n["x"] - n["r"], n["y"] - n["r"], n["x"] + n["r"], n["y"] + n["r"]) for n in busiest]
    out = {}
    for n in busiest:
        title, (x, y, r) = n["title"][:48], (n["x"], n["y"], n["r"])
        for spot in ((x + r + 5, y + 5, "start"), (x - r - 5, y + 5, "end"),
                     (x, y - r - 6, "middle"), (x, y + r + 18, "middle")):
            b = box(*spot, 8.5 * len(title))
            if b[0] > PAD / 2 and b[2] < W - PAD / 2 and not any(
                    b[0] < q[2] and q[0] < b[2] and b[1] < q[3] and q[1] < b[3] for q in taken):
                taken.append(b)
                out[n["id"]] = (*spot, title)
                break
    return out


def draw(nodes: list[dict], days: int, names: dict | None = None) -> str:
    """The SVG. `names` set means censored: areas by that map or by letter, no titles."""
    areas, edges = _areas(nodes, names), _edges(nodes)
    heads = _headings(areas)
    bottom, labels = _layout(nodes, edges, heads)
    colour = dict(zip(areas, COLOURS, strict=False)) | {"Other": OTHER}
    by_id = {n["id"]: n for n in nodes}
    steered = [n for n in nodes if n["steered"]]
    agents = [n for n in nodes if not n["steered"]]
    msgs, started = sum(n["messages"] for n in steered), sum(n["runs"] for n in agents)
    prs = {k for n in nodes for k in n["keys"] if k[0] == "pr"}
    height, bold = bottom + 110, 'font-weight="700"'
    s = [(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {height:.0f}" width="{W}" '
          f'height="{height:.0f}" font-family="Inter, Helvetica Neue, Arial, sans-serif">'),
         f'<rect width="{W}" height="{height:.0f}" fill="#fff"/>',
         _text(PAD, 70, f"{sum(n['runs'] for n in nodes):,} agent sessions in {days} days", 38,
               "#111", bold),
         _text(PAD, 106, f"I typed {msgs:,} messages into {len(steered):,} of them; my agents "
               f"started the other {started:,}. {len(prs):,} pull requests.", 20, "#555")]
    span = W - 2 * PAD - 40
    wh = min(span - 300, max(300, span * len(steered) / max(1, len(nodes))))
    boxes = [(GREEN, "#2e8b57", "Me", len(steered), PAD, wh, steered, 0.45),
             (SLATE, SLATE, "My agents", started, PAD + wh + 40, span - wh, agents, 0.08)]
    rng = random.Random(7)
    for _, line, _, _, x, w, targets, opacity in boxes:
        for n in targets:
            bx, by, cx, cy = x + 14 + rng.random() * (w - 28), TOP + BOX_H, n["x"], n["y"] - n["r"]
            mid = (cy - by) * 0.55
            s.append(_path(f"M{bx:.1f},{by} C{bx:.1f},{by + mid:.1f} {cx:.1f},{cy - mid * .6:.1f} "
                           f"{cx:.1f},{cy:.1f}", line, 1, opacity))
    for (a, b), k in edges.items():
        (x1, y1), (x2, y2) = (by_id[a]["x"], by_id[a]["y"]), (by_id[b]["x"], by_id[b]["y"])
        mx, my = (x1 + x2) / 2 + (y2 - y1) * 0.12, (y1 + y2) / 2 - (x2 - x1) * 0.12
        s.append(_path(f"M{x1:.1f},{y1:.1f} Q{mx:.1f},{my:.1f} {x2:.1f},{y2:.1f}", GREY,
                       min(3.5, 0.6 + 0.5 * k), min(.55, .16 + .07 * k)))
    middle = 'text-anchor="middle"'
    for fill, _, name, count, x, w, _, _ in boxes:
        rect = f'x="{x:.0f}" y="{TOP}" width="{w:.0f}" height="{BOX_H}"'
        s += [f'<rect {rect} rx="6" fill="{fill}"/>',
              _text(x + w / 2, TOP + 26, name, 21, "#fff", f"{bold} {middle}"),
              _text(x + w / 2, TOP + 48, f"{count:,} sessions", 15, "#e6efe9", middle)]
    titled = _titles(steered) if names is None else {}  # censored: no titles
    s += [f'<circle cx="{n["x"]:.1f}" cy="{n["y"]:.1f}" r="{n["r"]:.1f}" '
          f'fill="{colour[n["area"]]}" fill-opacity="{1 if n["steered"] else 0.45}" '
          f'stroke="{"#111" if n["id"] in titled else "#fff"}" '
          f'stroke-width="{2 if n["id"] in titled else 0.8}"/>' for n in nodes]
    s += [_text(x, y, heads[area], 17, colour[area], f"{bold} {middle}") for x, y, area in labels]
    halo = 'stroke="#fff" stroke-width="3.5" paint-order="stroke"'
    s += [_text(x, y, title, 14, "#111", f'{bold} text-anchor="{anchor}" {halo}')
          for x, y, anchor, title in titled.values()]
    s += [_text(PAD, height - 50, "Circle: a session, sized by its transcript; solid if I typed "
                "into it, pale if an agent started it, one for all headless runs on a branch. "
                "Green and slate lines: who started it.", 16),
          _text(PAD, height - 24, "Grey line: two sessions share a pull request, a branch or a "
                f"parent; a key over {CAP} sessions share links each only to the biggest.", 16),
          "</svg>"]
    return "\n".join(s)


def cli(argv: list[str]) -> None:
    """`tmux-rc history-graph [--days N] [--censor [MAP]] [-o OUT.svg]`."""
    p = argparse.ArgumentParser(prog="tmux-rc history-graph", description="Draw your agent "
                                "sessions of the last days as an SVG, and a PNG with rsvg-convert.")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--censor", nargs="?", const="", metavar="MAP", help="for posting: no session "
                   "titles, and repositories renamed by MAP, a JSON object of repository to the "
                   "name to show (map a public one to itself), else Project A, B, ...")
    p.add_argument("-o", "--out", type=Path, default=Path("history-graph.svg"))
    a = p.parse_args(argv)
    names = json.loads(Path(a.censor).read_text()) if a.censor else {} if a.censor == "" else None
    if a.censor is not None and not (isinstance(names, dict) and all(
            isinstance(v, str) for v in names.values())):
        p.error(f"{a.censor}: not a JSON object of repository to the name to show")
    if a.out.suffix != ".svg":
        p.error("-o must name an .svg file (the PNG goes beside it)")
    agent_history.reconcile()  # Codex sessions reach the index only this way
    nodes = sessions(a.days)
    if not nodes:
        p.error("no sessions in the agent-history index for those days: build agent-history "
                "(agent-history/README.md), then run `agent-history reconcile`")
    a.out.write_text(draw(nodes, a.days, names))
    sys.stdout.write(f"{a.out}\n")
    if shutil.which("rsvg-convert"):
        png = a.out.with_suffix(".png")
        paths = [str(png.absolute()), str(a.out.absolute())]  # a leading "-" is no option
        if subprocess.run(["rsvg-convert", "-o", *paths], check=False).returncode:
            sys.exit(f"rsvg-convert failed: only the SVG was written; {png} is not this chart")
        sys.stdout.write(f"{png}\n")
