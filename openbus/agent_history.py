"""Client for agent-history, the sibling Go tool in agent-history/ that indexes past
coding-agent sessions.

Live Mode uses it only when the user asks for past work ("resume the foo feature
session", "where was I on live mode"): it's a routing lookup, never context fed to
an agent. It is optional: without the binary, the Live tools that need it are not
offered at all. The scratch gallery reads the same index to say which session made a
folder (openbus/scratch.py)."""

import functools
import glob
import json
import logging
import os
import shutil
import subprocess
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

# resolve reads a few MB of index and answers in tens of ms; a slow disk shouldn't
# stall a voice turn for long.
_TIMEOUT = 5
logger = logging.getLogger(__name__)

# Harnesses whose resume command the daemon will start. resume_argv comes from the
# index, but it is still data from disk, so argv[0] must be a known agent.
RESUMABLE = frozenset({"claude", "codex", "omp", "freehand", "agy"})


def binary() -> str | None:
    """The agent-history executable: $TMUXRC_AGENT_HISTORY, else PATH, else
    ~/.local/bin (the daemon's unit PATH is minimal)."""
    override = os.environ.get("TMUXRC_AGENT_HISTORY")
    if override:
        return override if os.access(override, os.X_OK) else None
    return shutil.which("agent-history") or shutil.which(
        "agent-history", path=str(Path.home() / ".local" / "bin")
    )


def offered() -> bool:
    """Whether Live offers the history tools, and so whether a call to them may run.
    Not in single-pane mode (TMUXRC_TARGET): the watcher publishes only that pane, so a
    window these tools open or point at could never be typed into."""
    return bool(binary()) and not os.environ.get("TMUXRC_TARGET")


def _run(*args: str, env: dict | None = None) -> dict | None:
    exe = binary()
    if not exe:
        return None
    try:
        out = subprocess.run(  # every Codex account unless told: get's `running` too
            [exe, *args], capture_output=True, text=True, timeout=_TIMEOUT, check=True,
            env=_every_codex(os.environ) if env is None else env
        )
        return json.loads(out.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def resolve(query: str) -> list[dict] | None:
    """Likeliest repos for `query`, each with a few sessions; None if unavailable."""
    # "--" so a query that starts with "-" is never read as a flag.
    result = _run("resolve", "-json", "-projects", "3", "-sessions", "3", "--", query)
    return None if result is None else result.get("projects") or []


def get(session_id: str, account: str | None = None) -> dict | None:
    """One session by id, with `running` when a process has it open; None if unknown. Only
    the threads of one CODEX_HOME are seen open, and of Claude's those of the dirs `scans`
    says, so one elsewhere is asked after in its own, and is `running_unknown` when that
    fails. With `account`, the copy there is meant: one open in another account is not it.
    Without, the thread is: the copy the index names if that is open, else one seen open in
    another account, as starting it again would run it twice."""
    found = _run("get", session_id) or {}
    home = (account or account_of(found)) if found else None
    var = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR"}.get(found.get("harness"))
    if not (home and var) or (
            var == "CLAUDE_CONFIG_DIR" and not account and scans(home)):
        return found or None
    own = _run("get", session_id, env={**os.environ, var: home})
    if found.get("running") and not account and not (own or {}).get("running"):
        return found
    return own or {**found, "running_unknown": True}


# Where each harness's transcript sits in its config dir: the folder above it at a depth.
_SOURCE = {"claude": ("projects", 2),  # <home>/projects/<p>/<id>.jsonl
           "codex": ("sessions", 4),  # <home>/sessions/<y>/<m>/<d>/<rollout>
           # <home>/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl
           "antigravity": ("antigravity-cli", 5)}


def account_of(entry: dict) -> str | None:
    """The config dir a Claude, Codex or agy session was written in."""
    marker, depth = _SOURCE.get(entry.get("harness"), ("", 0))
    up = Path(entry.get("source") or "/").parents
    return str(up[depth]) if depth and len(up) > depth and up[depth - 1].name == marker else None


def scans(config: str) -> bool:
    """Whether agent-history looks in this Claude config dir unasked: ~/.claude and each
    ~/.claude-<name>, or only the one the daemon was started with."""
    path = Path(config)
    if only := os.environ.get("CLAUDE_CONFIG_DIR"):
        return path == Path(only)
    return path.parent == Path.home() and f"{path.name}-".startswith(".claude-")


def get_many(session_ids: list[str]) -> dict[str, dict] | None:
    """get for several sessions, sharing one liveness scan: {session_id: entry}, an
    unknown id left out; None if agent-history is unavailable or failed. Liveness is
    scanned across every default account, as for live(), and also in each Claude config
    dir outside them that no default scan sees: an inherited CLAUDE_CONFIG_DIR, and the
    account a writer not seen running was written in (one a pane chose for itself). A
    writer is running if any scan finds it so, and has exited only if all say so. One
    scan cannot vouch for another's account, so a writer an extra scan failed on, or
    could not check (`running_unknown`), stays unknown rather than a confirmed exit."""
    exe = binary()
    if not exe:
        return None
    if not session_ids:
        return {}
    env = _every_account()
    found = _get(exe, session_ids, env)
    if found is None:
        return None
    extras = {os.environ.get("CLAUDE_CONFIG_DIR")} | {
        account_of(e) for e in found.values()
        if e.get("harness") == "claude" and not e.get("running")}
    for extra in sorted(d for d in extras if d and not _default_account(d)):
        other = _get(exe, session_ids, {**env, "CLAUDE_CONFIG_DIR": extra})
        for sid in session_ids if other is None else other:
            e, mine = (other or {}).get(sid), found.get(sid)
            if e and (e.get("running") or mine is None):
                found[sid] = e
            elif mine and not mine.get("running") and (e is None or e.get("running_unknown")):
                found[sid] = {**mine, "running_unknown": True}
    return found


def _get(exe: str, session_ids: list[str], env: dict[str, str]) -> dict[str, dict] | None:
    try:  # exit 1 only means some id was unknown; the rest are still printed
        out = subprocess.run([exe, "get", *session_ids], capture_output=True, text=True,
                             timeout=_TIMEOUT, check=False, env=env)
        found = [json.loads(line) for line in out.stdout.splitlines() if line]
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    if out.returncode not in (0, 1):  # a failure (an outdated binary), not "every id unknown"
        logger.warning("agent-history get exited %d: %s", out.returncode, out.stderr.strip())
        return None
    return {e["session_id"]: e for e in found if isinstance(e, dict) and "session_id" in e}


def _default_account(path: str) -> bool:
    """Whether the binary's default scan (~/.claude and each ~/.claude-<name>) covers path."""
    p, home = Path(path).expanduser().resolve(), Path.home().resolve()
    return p.parent == home and (p.name == ".claude" or p.name.startswith(".claude-"))


def indexed(session_ids: list[str]) -> dict[str, dict]:
    """get_many from the index on disk, for what the binary cannot give (it is missing, or
    the id is a subagent's): no liveness."""
    return {e["session_id"]: e for e in _entries(only=set(session_ids))
            if e.get("session_id") in session_ids}


def reconcile(codex_home: str | None = None, claude_home: str | None = None) -> None:
    """Bring the index up to date with every transcript (of Codex's, those of one account,
    and of Claude's those in `claude_home`, for a config dir it does not look in unasked: scans):
    about a second cold, a fraction warm. Without Claude Code's hook installed, nothing else
    refreshes it for hours, and a restore judged on it saw sessions from that morning as days
    idle, or not at all."""
    exe = binary()
    if exe:
        try:  # a stale index judges worse, but must not fail the offer
            # Every harness: named, it would wait for another's, where this skips its turn.
            subprocess.run([exe, "reconcile"], capture_output=True, timeout=60, check=False,
                           env={**_every_codex(os.environ),
                                **({"CODEX_HOME": codex_home} if codex_home else {}),
                                **({"CLAUDE_CONFIG_DIR": claude_home} if claude_home else {})})
        except (subprocess.SubprocessError, OSError):
            pass


def _every_account() -> dict[str, str]:
    """The daemon's env minus an inherited CLAUDE_CONFIG_DIR, which would narrow the
    binary's liveness scan to that one account: a writer under another looks exited.
    A covered CODEX_HOME goes too, for the same reason (see _every_codex)."""
    return {k: v for k, v in _every_codex(os.environ).items() if k != "CLAUDE_CONFIG_DIR"}


def refresh(harness: str, session_id: str, transcript: Path, home: Path, root: Path) -> None:
    """Bring one Claude or Codex session's entry, and its subagents', up to date from the
    account dir it is in, in the index under `root`."""
    which = transcript if harness == "claude" else session_id
    if exe := binary():
        with suppress(subprocess.SubprocessError, OSError):  # the entry as it was
            subprocess.run([exe, "session", which], capture_output=True, timeout=60, check=False,
                           env={**os.environ, "AGENT_HISTORY_DIR": str(root),
                                **({"CODEX_HOME": str(home)} if harness == "codex" else {})})


def _every_codex(env) -> dict[str, str]:
    """`env` without a CODEX_HOME the binary's own scan covers (~/.codex and each
    ~/.codex<name>), which would narrow its index and liveness to that one account; one
    elsewhere is kept, as no scan would see it. Read as the binary does: "~" is literal."""
    covered = _codex_account(Path(env.get("CODEX_HOME") or "/"))
    return {k: v for k, v in env.items() if not (covered and k == "CODEX_HOME")}


def _codex_account(path: Path) -> bool:
    """Whether the binary's own scan takes this for a Codex account: ~/.codex or
    ~/.codex<name>, but not an import's backup of one."""
    return path.parent == Path.home() and path.name.startswith(".codex") \
        and ".pre-import-" not in path.name


@functools.cache  # once per path, not every snapshot: the fix is a rebuild, not a retry
def _warn_unavailable(exe: str | None) -> None:
    logger.warning("agent-history (%s) can't report live sessions, so restore snapshots "
                   "bind no pane to its conversation: the binary is missing or older than "
                   "the daemon; rebuild it from agent-history/ (see its README)",
                   exe or "not installed")


def live(claude_home: str | None = None) -> dict | None:
    """{"sessions": {id: {pid, harness, ...}}, "unknown": [harness]}: every live session,
    and the harnesses that couldn't tell. None if agent-history is unavailable, which is
    logged once: a binary built before this subcommand existed answered "unknown command"
    with exit 0, and for weeks every restore snapshot silently bound nothing. With
    `claude_home`, Claude's are that config dir's: a custom CLAUDE_CONFIG_DIR is in no
    default scan (~/.claude and ~/.claude-*). Without it, every account: an override the
    daemon inherited would narrow the scan to one."""
    env = _every_account()
    result = _run("live", env={**env, "CLAUDE_CONFIG_DIR": claude_home} if claude_home else env)
    if result is None:
        _warn_unavailable(binary())
    return result


def parents(root: Path | None = None) -> dict[str, str]:
    """Each indexed session's parent session ("" for a top one), from where its entry is
    filed (index/<harness>/<id>.md, a subagent's in its parent's folder): one listing of the
    index, no entry opened."""
    index = (root or Path(os.environ.get("AGENT_HISTORY_DIR") or Path.home() / "agent-history")
             ) / "index"
    return {p.stem: "" if p.parent.parent == index else p.parent.name
            for p in index.glob("*/**/*.md")}


_ENTRIES = "*/**/*.md"  # every entry under the index, subagents' under their parent's
_WALKED: dict[Path, tuple] = {}  # the index's harness dirs as walked, entry paths by id (_paths)
_REWALK = 60  # seconds a walk answers at most: a copy into a parent dir already there stamps none


def _entries(root: Path | None = None, only: set[str] | None = None):
    """Every index entry's front matter, read straight from the index (its documented
    contract, see agent-history/README.md) rather than via the binary: no `resolve` call
    can list without a query, and reading a few header lines per entry takes milliseconds.
    `only` these sessions', by file name, opens no other: each of thousands of opens waits
    on the GIL in a busy daemon."""
    root = root or Path(os.environ.get("AGENT_HISTORY_DIR") or Path.home() / "agent-history")
    index = root / "index"
    for path in index.glob(_ENTRIES) if only is None else _paths(index, only):
        meta = {}
        try:
            with path.open() as f:
                for n, line in enumerate(f):
                    if n and line.startswith("---"):
                        break  # end of front matter; the body is the human's messages
                    key, sep, value = line.partition(": ")
                    if sep:
                        meta[key] = json.loads(value)
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        yield {**meta, "entry": str(path)}


def _paths(index: Path, only: set[str]) -> list[Path]:
    """The index entries of the sessions `only` names, by the last walk's map while it still
    holds every one of them where it was and no harness dir has changed since (a new session
    or a copy's new parent dir changes one), for at most _REWALK: the gallery asks for the
    same few on every load, and a walk opens thousands of folders. A copied session's
    subagents share their ids."""
    stamp, known = _WALKED.get(index, (None, {}))
    now = _stamp(index)
    if not (now == stamp and only <= known.keys()
            and all(os.path.isfile(p) for s in only for p in known[s])):
        known = {}  # whole before it is shared: another load may be reading the last one
        for path in index.glob(_ENTRIES):  # strings in tuples, which the collector untracks
            known[path.stem] = (*known.get(path.stem, ()), str(path))  # once seen: not ~50k Paths
            # for every later full collection to walk
        _WALKED.clear()
        _WALKED[index] = (now, known)
    return [Path(p) for s in only for p in known.get(s, ())]


def _stamp(index: Path) -> tuple:
    """The current minute and when each harness dir of the index last gained or lost an
    entry (None for no index)."""
    dirs = None
    with suppress(OSError):
        dirs = sorted((e.name, e.stat().st_mtime_ns) for e in os.scandir(index))
    return int(time.monotonic() // _REWALK), dirs


def family(session_id: str, root: Path) -> list[dict]:
    """A session's own entry first, then its subagents', theirs included, from the index
    under `root`."""
    under: dict[str | None, list[dict]] = {}  # by parent, as a copied session's subagents
    for e in _entries(root):  # keep their ids, so an id alone can name two of them
        under.setdefault(e.get("parent_session"), []).append(e)
    found = [e for e in under.get(None, []) if e.get("session_id") == session_id]
    todo = [session_id]
    while todo:
        children = under.pop(todo.pop(), [])  # popped: a loop of parents ends
        found += children
        todo += [e["session_id"] for e in children]
    return found


def typed(entry: dict) -> list[str]:
    """What the person typed into the session of this entry, oldest first: its body's
    sections (agent-history/README.md), less a headless run's prompts and bare slash
    commands (/model, /compact), which ask the agent for nothing."""
    said, kind = [], ""
    body = Path(entry["entry"]).read_text(encoding="utf-8").partition("\n---\n")[2]
    for line in body.split("\n"):
        stamp, sep, how = line.removeprefix("## ").partition(" · ")
        if line.startswith("## ") and sep and _when(stamp):  # not a heading someone pasted
            said.append("")
            kind = how
        elif said and kind not in ("sdk", "exec"):
            said[-1] += line + "\n"
    said = [t.strip() for t in said]
    return [t for t in said if t and (not t.startswith("/") or len(t.split()) > 1)]


def _when(stamp) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except (TypeError, ValueError):
        return 0.0


def first_in(dirs: dict[str, str], since: dict[str, float] | None = None) -> dict[str, dict]:
    """{dir: the first top-level session started there} for each dir of `dirs` (dir -> the
    harness) that has one, at or after its time in `since` if any."""
    found: dict[str, dict] = {}
    for e in sorted(_entries(), key=lambda e: _when(e.get("started"))):
        if (not e.get("parent_session") and e.get("harness") == dirs.get(e.get("cwd"), "")
                and _when(e.get("started")) >= (since or {}).get(e.get("cwd"), 0)):
            found.setdefault(e["cwd"], e)
    return found


def recent_dirs(limit: int = 30) -> list[str]:
    """Directories past agent sessions ran in, most recently active first, that still
    exist. Only top-level entries: a subagent runs in its parent's directory."""
    latest: dict[str, str] = {}
    for meta in _entries():
        cwd = meta.get("cwd")
        if isinstance(cwd, str) and cwd and not meta.get("parent_session"):
            latest[cwd] = max(latest.get(cwd, ""), str(meta.get("last_active", "")))
    dirs = sorted(latest, key=latest.__getitem__, reverse=True)
    return [d for d in dirs if os.path.isdir(d)][:limit]


def _transcripts(e: dict) -> list[str]:
    """Every file of an entry's conversation. A resumed Codex thread continues in a new
    rollout under the same ID, sessions/<y>/<m>/<d>/rollout-<time>-<id>[_<n>].jsonl, and its
    entry's source is only the latest one (agent-history/codex.go), in one account. A
    Freehand source is the session's metadata; its conversation is the transcript.json
    beside it.
    An opencode source is one database shared by every session, which can't say whose a
    match is, so it has none."""
    source, sid = Path(e["source"]), glob.escape(str(e.get("session_id")))
    if e.get("harness") == "opencode":
        return []
    if e.get("harness") == "freehand":
        return [str(source.parent / "transcript.json")]
    if e.get("harness") != "codex" or len(source.parents) < 5 \
            or source.parents[3].name != "sessions":  # not in a sessions tree: no copies
        return [e["source"]]
    # Every account's copy (Move leaves one in each): the page may be in the older's.
    homes = {source.parents[4], *filter(_codex_account, Path.home().glob(".codex*"))}
    return sorted({e["source"], *(str(p) for home in homes for p in home.glob(
        f"sessions/*/*/*/rollout-*-{sid}*.jsonl"))})


def _root(e: dict, by_id: dict) -> dict:
    """The top-level session a (sub)agent's entry belongs to, as far as the index knows: its
    parent_session, else the session it is filed under (many Codex subagents name none)."""
    seen = set()
    while (parent := by_id.get(e.get("parent_session") or Path(e.get("entry") or "").parent.name)
           ) and id(parent) not in seen:
        seen.add(id(parent))
        e = parent
    return e


def opened() -> dict[str, tuple[str, float]]:
    """{PR link: (the session that opened it, when that began)}, a subagent's counted as its
    parent's. Claude links a PR to every session that works on it, so its opener is the first
    of them to have started, unless even that was after the PR was: then none is known to be."""
    entries = sorted(_entries(), key=lambda e: _when(e.get("started")))
    by_id, first = {e.get("session_id"): e for e in entries}, {}
    for e in entries:
        for link in e.get("prs") or []:
            first.setdefault(link, (_root(e, by_id)["session_id"], _when(e.get("started"))))
    return first


def mentions(pattern: str, files: list[str]) -> set[tuple[str, str]]:
    """{(file, name)} for each match of `pattern` (an ERE) in `files`, and in the files
    under any of them that is a dir, ending in "/<name>"."""
    if not files:
        return set()
    try:  # -Z: a NUL after the file name, which may itself hold a colon
        out = subprocess.run(["grep", "-rsoaHZE", "--", pattern, *files], capture_output=True,
                             timeout=60, check=False, env={**os.environ, "LC_ALL": "C"}).stdout
    except (subprocess.SubprocessError, OSError):
        return set()
    hits = set()
    for line in out.splitlines():
        source, _, match = line.partition(b"\0")
        name = unquote(match.rpartition(b"/")[2].decode(errors="replace"))  # a URL's %20
        hits.add((source.decode(errors="replace"), name))
    return hits


def writers(pattern: str, due: dict[str, float], codex=frozenset(), slack: float = 600) -> dict:
    """{name: the top-level session that wrote it} for each name in `due` (name -> when it
    appeared): the latest-started session active around that time whose transcript has a
    match of `pattern` (an ERE) ending in "/<name>". Latest, because a long-lived session
    that was merely open then (and passed the link on) started before the one that wrote
    it. One grep reads every transcript active at some name's time, and no other: Python's
    re took seconds per gigabyte. Only a Codex session counts for a name in `codex`."""
    entries = sorted(_entries(), key=lambda e: -_when(e.get("started")))
    by_id = {e.get("session_id"): e for e in entries}
    wanted = {}
    for e in entries:
        start, end = _when(e.get("started")) - slack, _when(e.get("last_active")) + slack
        if isinstance(e.get("source"), str) and (
                names := {n for n, t in due.items() if start <= t <= end}):
            for source in _transcripts(e):
                wanted.setdefault(source, (e, names))
    hits = mentions(pattern, list(wanted))
    found: dict[str, dict] = {}
    for source, (e, names) in wanted.items():  # the latest started wins
        for name in names - found.keys():
            if (source, name) in hits and (name not in codex or e.get("harness") == "codex"):
                found[name] = _root(e, by_id)
    return found
