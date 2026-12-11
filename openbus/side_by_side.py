"""Side-by-side runs (docs/design/side-by-side.md): one prompt sent to several agents, each
in its own git worktree of one commit, so the user can compare what they did and keep one.
Nothing here judges, merges or discards by itself: the user picks, and confirms a discard."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import accounts, live, mentions, scratch, tmux

logger = logging.getLogger(__name__)
MOST = 4  # entries in a run: each is a full agent on the user's own plan, and a card on a phone
NONE = -1  # the pick that keeps no entry: an answer too, and what lets every one be discarded
PROMPT_BYTES = 12_000  # tmux refuses a command over 16 KB, and the prompt travels in one
DIFF_CHARS = 200_000
MODELS_TTL = 600
# How each agent takes an opening prompt and stays interactive (the flags before it), and
# the arguments that make it list its own models. Every one of them takes `--model`.
AGENTS = {
    "claude": ([], None),
    "codex": ([], ["debug", "models"]),
    "gemini": ([], None),
    "omp": ([], ["models", "--json"]),
    "opencode": (["--prompt"], ["models"]),
    "antigravity": (["--prompt-interactive"], ["models"]),
}
PROMPT = ("{prompt}\n\n---\nYou are in a new git worktree of this repository, on a branch of "
          "its own made for this task. Work only inside this folder, and commit your changes "
          "to that branch when you finish, if you are able to. Do not push, open a pull request, "
          "send messages, deploy, or change anything outside this folder.")
_LOCK = threading.RLock()  # the store's read-modify-write, and one discard at a time


def root() -> Path:
    """The folder holding the record and every worktree: the user's alone, since both carry
    what a private repository and its prompts say."""
    folder = accounts.store_path().with_name("side-by-side")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def store() -> Path:
    return root() / "runs.json"


def runs() -> list[dict]:
    return scratch.load(store(), [])


def _find(listed: list[dict], run_id: str) -> dict:
    run = next((r for r in listed if r["id"] == run_id), None)
    if run is None:
        raise LookupError("no such run")
    return run


def get(run_id: str) -> dict:
    return _find(runs(), run_id)


def _git(cwd: str | Path, *args: str, env: dict | None = None) -> str:
    """git's output; a failure is a ValueError carrying its last line, for the phone. Run in
    what a tmux session may see: a repository's hooks and filters run under it, so they get
    none of the daemon's keys, and no GIT_DIR of its own points it at another repository."""
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, errors="replace",
            timeout=120, check=True, env={**tmux.safe_env(), **(env or {})}).stdout
    except subprocess.CalledProcessError as e:
        said = (e.stderr or "").strip().splitlines()
        raise ValueError(said[-1] if said else f"git {args[0]} failed") from e
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"git {args[0]}: {type(e).__name__}") from e


def solo(entry: dict) -> str | None:
    """Why a launcher cannot join a run, or None."""
    return None if entry["icon"] in AGENTS else "takes no opening prompt, so it can't be compared"


def source(cwd: str) -> dict:
    """The checkout a run would start from: what the phone shows before launch."""
    top = _git(cwd, "rev-parse", "--show-toplevel").strip()
    try:
        base = _git(top, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except ValueError as e:
        raise ValueError("this repository has no commit to start from") from e
    return {"repo": top, "base": base,
            # What later git calls use: `top` may be a linked worktree, removed before the run is.
            "git": _git(top, "rev-parse", "--path-format=absolute", "--git-common-dir").strip(),
            "from": _git(top, "rev-parse", "--abbrev-ref", "HEAD").strip(),
            "uncommitted": len(_changed(top))}


def _changed(top: str | Path) -> list[str]:
    """Each changed or untracked file. No optional locks: an agent may be using git there."""
    return _git(top, "--no-optional-locks", "status", "--porcelain").splitlines()


def models(entry: dict, cwd: str) -> list[str]:
    """The models a launcher may be given: those its configuration names, else those the
    agent itself lists, run in that repository, whose own configuration may add some, and in
    the environment of the tmux session a run from `cwd` opens in, so signed in to the same
    account. Empty when it lists none (Claude Code): its default."""
    if entry.get("models"):
        return entry["models"]
    _, listing = AGENTS.get(entry["icon"], ([], None))
    if not listing:
        return []
    with contextlib.suppress(ValueError):  # no repository: create refuses it anyway
        cwd = _git(cwd, "rev-parse", "--show-toplevel").strip()  # what create opens near
    if tmux.server_running():
        env = {**tmux.show_env(), **tmux.show_env(live.session_for(tmux.list_panes(), cwd))}
    else:
        env = tmux.server_env()
    return _listed(entry["command"], tuple(listing), cwd, tuple(sorted(env.items())),
                   int(time.time() // MODELS_TTL))


@functools.lru_cache(maxsize=32)
def _listed(command: str, args: tuple[str, ...], cwd: str, env: tuple,
            _when: int) -> list[str]:
    out = subprocess.run(mentions.argv(command, *args), capture_output=True, text=True,
                         timeout=30, check=True, env=dict(env), cwd=cwd,
                         stdin=subprocess.DEVNULL).stdout
    if not out.lstrip().startswith("{"):  # one a line, a display name after a tab
        names = (line.split("\t")[0].strip() for line in out.splitlines())
        return [m for m in names if m and " " not in m]
    return [m.get("selector") or m["slug"] for m in json.loads(out)["models"]
            if m.get("visibility", "list") == "list" and m.get("kind", "chat") == "chat"]


def create(cwd: str, prompt: str, picks: list[tuple[dict, str | None]]) -> dict:
    """Start a run: one worktree and window per (launcher, model). Every worktree exists
    before any agent starts, so a failure there undoes them all with nothing lost; the
    record is saved before the windows open, so none is ever unaccounted for."""
    if len(PROMPT.format(prompt=prompt).encode()) > PROMPT_BYTES:
        raise ValueError(f"the prompt is too long (over {PROMPT_BYTES // 1000} KB)")
    src, run_id = source(cwd), secrets.token_hex(4)
    folder = root() / run_id
    entries = []
    for n, (launcher, model) in enumerate(picks, 1):
        name = f"{n}-{launcher['icon']}"
        entries.append({"label": launcher["label"], "icon": launcher["icon"], "model": model,
                        "branch": f"side-by-side/{run_id}/{name}",
                        "worktree": str(folder / f"{Path(src['repo']).name}-{name}")})
    run = {"id": run_id, "prompt": prompt, **src, "created": time.time(), "entries": entries,
           "pick": None}
    # Held until each window is on record: a discard in between could not find its pane.
    with _LOCK:
        made = []
        folder.mkdir()  # outside the undo: if it exists it is another run's
        try:
            for e in entries:
                _git(src["repo"], "worktree", "add", "-b", e["branch"], e["worktree"], src["base"])
                made.append(e)
            _update(lambda listed: listed.append(run))
        except (ValueError, OSError):
            for e in made:  # minutes old at most and no agent has seen them
                _git(src["git"], "worktree", "remove", "--force", e["worktree"])
                _git(src["git"], "branch", "-D", e["branch"])
            shutil.rmtree(folder, ignore_errors=True)
            raise
        for n, (launcher, model) in enumerate(picks):
            started = _open(launcher, model, entries[n], prompt, src["repo"])
            try:
                run = change(run_id, lambda r, n=n, s=started: r["entries"][n].update(s))
            except OSError:  # an agent the record can't name could never be found or closed from it
                if started.get("birth"):
                    tmux.kill_pane(started["pane"], started["birth"])
                raise
    return run


def _open(launcher: dict, model: str | None, entry: dict, prompt: str, repo: str) -> dict:
    flags = AGENTS[launcher["icon"]][0]
    command = mentions.argv(launcher["command"], *(["--model", model] if model else []), *flags,
                            PROMPT.format(prompt=prompt))
    name = " ".join(filter(None, [launcher["label"], model]))[:40]
    try:
        pane, _ = live.open_window(name, command, entry["worktree"], near=repo)
        return {"pane": pane, "birth": tmux.pane_pid(pane), "server": tmux.server_uid(),
                "started": time.time()}
    except Exception as e:  # the others still start, and this one's card says why
        logger.warning("side-by-side window failed", exc_info=True)
        return {"error": f"Its window did not open: {type(e).__name__}"}


def _update(edit) -> None:
    with _LOCK:
        listed = runs()
        edit(listed)
        scratch.save(store(), listed)


def change(run_id: str, edit) -> dict:
    with _LOCK:
        listed = runs()
        run = _find(listed, run_id)
        edit(run)
        scratch.save(store(), listed)
        return run


def _entry(run: dict, n: int) -> dict:
    if not 0 <= n < len(run["entries"]):
        raise LookupError("no such entry")
    return run["entries"][n]


def pick(run_id: str, n: int | None) -> dict:
    """Record the user's choice: an entry, NONE of them, or None to take a choice back. The
    pick's branch, worktree and window all stay as they are, and merging is the user's."""
    def edit(run):
        if n not in (None, NONE) and _entry(run, n).get("discarded"):
            raise ValueError("that one was discarded; its branch is kept")
        run.update(pick=n, picked=time.time() if n is not None else None)
    return change(run_id, edit)


def _tree(wt: str, objects: str) -> str:
    """The worktree's files as a git tree, uncommitted and untracked ones included, by way
    of a copy of its index and with new blobs going to `objects`, so a look changes neither
    the agent's index nor the repository."""
    top, index, shared = _git(wt, "rev-parse", "--path-format=absolute", "--show-toplevel",
                              "--git-path", "index", "--git-path", "objects").splitlines()
    if not os.path.samefile(top, wt):  # its .git is gone, and git found a repository above it
        raise ValueError("its folder is no longer a worktree")
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": shutil.copy(index, tmp), "GIT_OBJECT_DIRECTORY": objects,
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": shared}
        _git(wt, "add", "-A", env=env)
        return _git(wt, "write-tree", env=env).strip()


def facts(run: dict, n: int) -> dict:
    """What an entry changed since the run's commit, measured with git, never taken from
    what the agent says it did."""
    e = _entry(run, n)
    here = os.path.isdir(e["worktree"])
    at = e["worktree"] if here else run["git"]
    with tempfile.TemporaryDirectory() as objects:
        now = _tree(at, objects) if here else f"refs/heads/{e['branch']}"
        diff = functools.partial(_git, at, "diff", "--no-color", "--no-ext-diff", "--no-textconv",
                                 "--no-renames", env={"GIT_ALTERNATE_OBJECT_DIRECTORIES": objects})
        files = []
        for row in filter(None, diff("--numstat", "-z", run["base"], now).split("\0")):
            added, removed, path = row.split("\t", 2)
            files.append({"path": path, "added": None if added == "-" else int(added),
                          "removed": None if removed == "-" else int(removed)})
        text = diff(run["base"], now)
    head = "HEAD" if here else now
    return {"files": files, "diff": text[:DIFF_CHARS], "cut": len(text) > DIFF_CHARS,
            "commits": int(_git(at, "rev-list", "--count", f"{run['base']}..{head}")),
            "uncommitted": len(_changed(at)) if here else 0}


def _ours(entry: dict) -> tmux.Pane | None:
    """The pane this run opened, if it is still that one: ids are reused, by this server
    and by the next."""
    if not entry.get("birth") or not tmux.server_running() or tmux.server_uid() != entry["server"]:
        return None
    pane = tmux.find_pane(entry["pane"])
    return pane if pane and pane.pid == entry["birth"] else None


# What git leaves in a worktree's own git dir while an operation is unfinished.
UNFINISHED = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "sequencer",
              "rebase-merge", "rebase-apply")


def _only_here(wt: str) -> str | None:
    """Why removing the worktree would lose something, or None. It asks whether anything at
    all exists only there, and saves nothing itself: each kind of state saved is one more to
    get wrong. Branches, tags and stashes are the repository's, so what is on them is safe."""
    top, own = _git(wt, "rev-parse", "--path-format=absolute", "--show-toplevel",
                    "--git-dir").splitlines()
    if not os.path.samefile(top, wt):  # its .git is gone, and git found a repository above it
        return "it is no longer a worktree"
    if any(os.path.lexists(f"{own}/{name}") for name in UNFINISHED):
        return "a merge, rebase or the like is unfinished"
    # Every option spelled out: the user's own settings may hide untracked files or submodules.
    if left := _git(wt, "--no-optional-locks", "status", "--porcelain", "--ignored",
                    "--untracked-files=normal", "--ignore-submodules=none").splitlines():
        return ("it holds files git ignores" if all(x.startswith("!!") for x in left)
                else "it has uncommitted changes")
    if any(not x.startswith("H ") for x in _git(wt, "ls-files", "-v").splitlines()):
        return "some files are marked for git to overlook"  # assume-unchanged: status hides edits
    # Every commit HEAD has been at here: that log goes with the folder.
    been = {"HEAD", *_git(wt, "log", "-g", "--format=%H", "HEAD").split()}
    if int(_git(wt, "rev-list", "--count", *been, "--not", "--branches", "--tags")):
        return "it has commits that are on no branch"
    return None


def discard(run_id: str, n: int) -> str | None:
    """Close the one pane this entry was given, and remove its worktree if nothing is only
    there; otherwise the folder stays, with why in `kept`, and discarding again looks again.
    Its branch stays either way. Returns the pane closed. The user's pick is refused."""
    with _LOCK:
        run = get(run_id)
        e = _entry(run, n)
        if run["pick"] is None or run["pick"] == n:
            raise ValueError("pick the one to keep first" if run["pick"] is None
                             else "that is the one you picked")
        pane = _ours(e)
        closed = pane.id if pane and tmux.kill_pane(pane.id, pane.pid) else None
        kept = None
        if os.path.isdir(e["worktree"]):
            try:
                if not (kept := _running(e["worktree"]) or _only_here(e["worktree"])):
                    # Never --force: git looks once more itself, and refuses submodules.
                    _git(run["git"], "worktree", "remove", e["worktree"])
            except ValueError as why:
                kept = f"git would not remove it ({why})"
        change(run_id, lambda r: r["entries"][n].update(discarded=time.time(), kept=kept))
        return closed


def _working_in(folder: str) -> list[str]:
    """The processes whose directory is in `folder`, by name."""
    found = []
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if Path(os.readlink(proc / "cwd")).is_relative_to(folder):
                found.append((proc / "comm").read_text().strip())
        except OSError:  # ended since the listing, or another user's
            continue
    return found


def _running(folder: str, wait: float = 5) -> str | None:
    """What still runs in the worktree once the closed agent has had time to end: it could
    write there after the look at what it holds."""
    until = time.monotonic() + wait
    while (names := _working_in(os.path.realpath(folder))) and time.monotonic() < until:
        time.sleep(0.05)
    return f"{names[0]} is still running in it" if names else None


def observe(states: list[dict]) -> bool:
    """Note, for each entry, when its first turn began and ended, whether it stopped to ask
    in between, and what model and cost its own status line gives. The first turn is what a
    one-shot comparison is about: a trust prompt before it and the turns after it are not."""
    by_pane = {(s.get("pane_id"), s.get("birth")): s for s in states}
    noted, server = [], tmux.server_uid()
    for run in runs():
        for n, e in enumerate(run["entries"]):
            s = by_pane.get((e.get("pane"), e.get("birth")))
            if not s or e.get("discarded") or e["server"] != server:
                continue
            new = {k: v for k, v in (("ran", s.get("model")), ("cost", s.get("cost"))) if v}
            at, doing = s.get("state_since") or time.time(), s.get("activity")
            if not e.get("finished"):
                if doing == "running" and not e.get("began"):
                    new["began"] = at
                elif doing == "waiting" and s.get("waiting_on") != "external" and e.get("began"):
                    new["asked"] = True
                elif doing == "idle" and e.get("began"):
                    new["finished"] = at
            if any(e.get(k) != v for k, v in new.items()):
                noted.append((run["id"], n, new))
    for run_id, n, new in noted:
        change(run_id, lambda r, n=n, new=new: r["entries"][n].update(new))
    return bool(noted)


async def run(watcher) -> None:
    seen = 0
    while True:
        seen = await watcher.wait_for_state_change(seen, 60)
        try:
            await asyncio.to_thread(observe, list(watcher.states))
        except Exception:  # one bad look must not end the loop
            logger.warning("side-by-side watch failed", exc_info=True)
