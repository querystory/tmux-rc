"""The Fleet graph's History mode (/api/history-graph): your agent sessions of the last few
days, each with who started it and the sessions it shares a PR, a branch or a parent with. It
reads the agent-history index and local git only: no network, no GitHub, no model call. The
app lays the picture out itself (web/m/history-graph.js); docs/design/fleet-graph.md has the why."""

import collections
import contextlib
import functools
import hashlib
import itertools
import math
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import accounts, agent_history, transcript
from .worktrees import _git

CAP = 12  # a key more sessions share links each only to the biggest, or it draws a hairball
_RECONCILED = [0.0]  # graph(): when it last started bringing the index up to date
_RECONCILING = threading.Lock()  # held by that run, in the background: one at a time
LATEST = 30  # the 1d range reaches back to this many sessions you typed into
TRUNK = {"main", "master", "HEAD"}  # every session shares these: not a link


@functools.cache  # per request: sessions() clears it, as a folder may come or go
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
        # Its whole path is its identity: two folders of one name are not one project.
        found = (name if _throwaway(cwd) else cwd or name, name)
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


def sessions(days: float) -> tuple[float, list[dict]]:
    """A circle per session active in the last `days`, from the index, except that headless
    runs (Codex's exec, Claude's -p) and their subagents fold into one circle per repository,
    branch, tool and account, else PR, else one for the rest: a loop of review passes is one
    job, as a CI chart folds one job's runs. Size is the transcripts' bytes, mostly tool
    output: the nearest thing on disk to work. With them, where a day starts when it reaches
    back past a day to the LATEST-th session you typed into, so a quiet day still shows your
    recent work; None for a window of exactly `days`."""
    _repo.cache_clear()
    since = start = time.time() - days * 86400
    entries = sorted(agent_history._entries(), key=lambda e: e["entry"])  # noqa: SLF001
    by_sid = {(e.get("harness"), e.get("session_id")): e for e in entries}
    when = agent_history._when  # noqa: SLF001
    if days == 1:
        tops = sorted((e for e in entries if not e.get("parent_session")),
                      key=lambda e: when(e.get("last_active")), reverse=True)
        last = next(itertools.islice((e for e in tops if not _headless(e)), LATEST - 1, None), {})
        since = min(since, when(last.get("last_active")) or since)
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
        loop_id = "\0".join(("loop", key, *job, n["tool"], n["account_dir"]))  # NUL: in no name
        if loop_id not in loops:  # the job's own key links it, even with the root gone
            loops[loop_id] = {**n, "id": loop_id, "parent": None, "size": 0, "runs": 0,
                              "keys": {job} if job else set(), "title": "", "repo": repo, "sid": ""}
            out.append(loops[loop_id])
        loop = loops[loop_id]
        loop["size"], loop["runs"] = loop["size"] + n["size"], loop["runs"] + 1
        loop["last"] = max(loop["last"], n["last"])
        loop["keys"] |= n["keys"]
    return (since if since < start else None), out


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


def _reconcile() -> None:
    """Bring the index up to date: Codex sessions reach it no other way."""
    try:
        own = os.path.realpath(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        others = dict.fromkeys(os.path.realpath(h) for h in accounts.codex_homes())
        for home in [None, *(h for h in others if h != own)]:
            agent_history.reconcile(home)  # the daemon's own home, then each other account
    finally:
        _RECONCILING.release()


def graph(days: float, costs: dict | None = None) -> dict:
    """Each session's repository, size and who started it, the links between them, and where
    where a widened window starts. At most every ten minutes the index is brought up to date
    in the background, which takes up to a minute: this answers from it as it is, marked
    `refreshing` so the app asks again soon. A session with no cost on record sends none,
    never $0."""
    if time.time() - _RECONCILED[0] > 600 and _RECONCILING.acquire(blocking=False):
        _RECONCILED[0] = time.time()
        threading.Thread(target=_reconcile, daemon=True).start()
    refreshing = _RECONCILING.locked()  # before the read: a run that ends during it may be missed
    (since, nodes), costs = sessions(days), costs or {}
    index = {n["id"]: i for i, n in enumerate(nodes)}
    keep = ("title", "repo", "size", "steered", "runs", "messages", "last", "tool", "account",
            "account_dir")
    def cost(n: dict) -> dict:
        return {"cost": costs[n["sid"]]} if n.get("sid") in costs else {}
    return {"sessions": [{k: n[k] for k in keep} | cost(n) | {
                "id": hashlib.sha256(n["id"].encode()).hexdigest()[:12],  # stable, and no path
                "parent": index.get(n["parent"], -1),
                "branch": next((k[2] for k in sorted(n["keys"]) if k[0] == "branch"), "")}
                for n in nodes],
            "links": [[index[a], index[b]] for a, b in _edges(nodes)]} | (
                {"since": since} if since else {}) | (
                {"refreshing": True} if refreshing else {})
