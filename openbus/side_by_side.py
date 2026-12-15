"""Side-by-side runs (docs/design/side-by-side.md): one prompt sent to several agents, each
in its own git worktree of one commit, so the user can compare what they did and keep one.
Nothing here judges, merges or discards by itself: the user picks, and confirms a discard."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote

from . import (
    accounts,
    agent_history,
    first_task,
    live,
    mentions,
    plan_usage,
    scratch,
    tmux,
    transcript,
)

logger = logging.getLogger(__name__)
MOST = 4  # entries in a run: each is a full agent on the user's own plan, and a card on a phone
NONE = -1  # the pick that keeps no entry: an answer too, and what lets every one be discarded
PROMPT_BYTES = 12_000  # tmux refuses a command over 16 KB, and the prompt travels in one
MODELS_TTL = 600
PROC = Path("/proc")
RETRY, YOUNG = 60, 86400  # seconds between looks for an entry's transcript, and until when
# How each agent takes an opening prompt and stays interactive (the flags before it), and
# the arguments that make it list its own models. Every one of them takes `--model`.
AGENTS = {
    "claude": ([], ["-p", "--safe-mode", "--verbose", "--no-session-persistence",
                    "--strict-mcp-config", "--input-format", "stream-json",
                    "--output-format", "stream-json"]),
    "codex": ([], ["debug", "models"]),
    "freehand": ([], ["models"]),
    "gemini": ([], ["--list-models", "--output-format", "json"]),
    "omp": ([], ["models", "--json"]),
    "opencode": (["--prompt"], ["models"]),
    "antigravity": (["--prompt-interactive"], ["models"]),
}
# It opens on a word of ours: an agent reads an argument starting with "-", as a bullet list
# does, as an option, and exits.
PROMPT = ("Task:\n\n{prompt}\n\n---\nYou are in a new git worktree of this repository, on a branch "
          "of its own made for this task. Work only inside this folder, and commit your changes "
          "to that branch when you finish, if you are able to. Do not push, open a pull request, "
          "send messages, deploy, or change anything outside this folder.")
# Its scratch page is what the run's card shows (docs/scratch.md), so its agent is asked to
# leave one, in a folder of its own: the entry's branch name.
REPORT = ("\n\nWhen you finish, write a short report of what you did and how to see or try it, "
          "as a scratch page in {folder}/. Follow your scratch-page instructions: meta.json "
          'first, with title, description and "pane": "$TMUX_PANE", then the page, in the '
          "house page style.")
# Of a prompt, in bytes; with room for the report's folder, a path in the user's home.
LONGEST = PROMPT_BYTES - len((PROMPT + REPORT).encode()) - 512
_LOCK = threading.RLock()  # the store's read-modify-write, and one discard at a time


def root() -> Path:
    """The folder holding the record and every worktree: the user's alone, since both carry
    what a private repository and its prompts say."""
    return accounts.store_path().with_name("side-by-side")


def store() -> Path:
    return root() / "runs.json"


def runs() -> list[dict]:
    return scratch.load(store(), [])


def stamp() -> str:
    """Changes with the record, so a client elsewhere knows to read it again."""
    # An exit capture, a page or its thumbnail changes what listing() says.
    seen, pages = [], [d for r in runs() for e in r["entries"] for d in _folders(e)]
    for p in [store(), *root().glob("*/*.exit"), *pages]:
        with contextlib.suppress(OSError):  # gone as it is read, or not readable
            seen += [(str(f), f.stat().st_mtime_ns) for f in ([p, *p.iterdir()] if p in pages
                                                              else [p])]
    return str(hash(tuple(sorted(seen))))  # not the newest time: one gone is a change too


def listing(states: list[dict] = (), shoot=lambda _pages: None) -> list[dict]:
    """Every run, newest first, each entry whose agent has exited with how that went, and
    each with what it produced: the cards of its scratch pages, its report first and then the
    newest; with none ready, its agent's latest message, and with none at all the words that
    ask for a report. `states`, the panes, say whether a page in progress is still coming;
    `shoot` is handed the pages with no thumbnail yet, which otherwise wait for the gallery."""
    listed = runs()[::-1]
    for r in listed:
        for e in r["entries"]:
            with contextlib.suppress(OSError, ValueError):
                code, _, said = _exit_file(e).read_text(errors="replace").partition("\n")
                lines = [x for x in said.splitlines() if x.strip()]
                e["exit"] = {"code": int(code), "output": "\n".join(lines[-20:])[-2000:]}
            folder, made = report(e), e.pop("made", {})
            found = [p for d in _folders(e | {"made": made}) if (p := scratch.read(d.parent, d))
                     # a name taken since by another folder is not what this agent made
                     and (d == folder or made[d.name] == p["inode"])
                     and not scratch.stopped(p, states)]
            found.sort(key=lambda p: (p["folder"] != folder, -p["updated"]))
            shoot([p for p in found if not (p["pending"] or p["thumb"])])
            e["pages"] = [scratch.thumbed(p) | {"description": p["description"]} for p in found]
            source = e.pop("source", None)  # a path the client has no use for
            e["resumes"] = bool(e.pop("session", None))
            work = e.pop("work", {})
            e |= {"took": work.get("seconds"), "tokens": work.get("tokens")}
            if all(p["pending"] for p in found):
                e["reply"] = source and transcript.reply(Path(source))
            if folder and not found:  # what the card sends an idle agent, on a tap
                e["ask"] = REPORT.strip().format(folder=folder)
        r |= {"name": _name(r), "about": next((e["about"] for e in r["entries"] if e.get("about")),
                                              None)}
    return listed


def _name(run: dict) -> str:
    """What the run is called: they all did one task, so the first name any of its sessions
    has, else a page's own title, and the prompt's first line until there is either."""
    titles = (p["title"] for e in run["entries"] for p in e["pages"] if not p["pending"])
    return next((e["name"] for e in run["entries"] if e.get("name")), None) or next(
        titles, None) or run["prompt"].split("\n")[0]


def shown(run_id: str, states: list[dict] = ()) -> dict:
    """One run as listing() has it: what a change to it answers."""
    return _find(listing(states), run_id)


def report(entry: dict) -> Path | None:
    """The scratch folder its agent is asked to report in, while scratch is served."""
    top = scratch.configured()  # flat, as scratch is: an older run's branch holds slashes
    return Path(top) / entry["branch"].replace("/", "-") if top else None


def _folders(entry: dict) -> list[Path]:
    """Its scratch folders, written yet or not: its report's, then each page noted as its own."""
    if not (asked := report(entry)):
        return []
    return list(dict.fromkeys([asked, *(asked.parent / name for name in entry.get("made", ()))]))


def _exit_file(entry: dict) -> Path:
    folder = Path(entry["worktree"])  # ends in the entry's number and its agent
    return folder.with_name(folder.name.rsplit("-", 2)[1] + ".exit")


def _ended(entry: dict) -> int | None:
    """Which exit capture it has now, if any: a later agent in its folder writes another."""
    with contextlib.suppress(OSError):
        return _exit_file(entry).stat().st_mtime_ns
    return None


def _find(listed: list[dict], run_id: str) -> dict:
    run = next((r for r in listed if r["id"] == run_id), None)
    if run is None:
        raise LookupError("no such run")
    return run


def get(run_id: str) -> dict:
    return _find(runs(), run_id)


def _git(cwd: str | Path, *args: str, env: dict | None = None, wait: float = 120,
         lines: int = 1) -> str:
    """git's output; a failure is a ValueError carrying its last `lines`, for the phone. Run in
    what a tmux session may see: a repository's hooks and filters run under it, so they get
    none of the daemon's keys, and no GIT_DIR of its own points it at another repository; on
    the PATH its shells have, as those hooks and filters may need the user's tools."""
    path = {"PATH": p} if (p := tmux.server_path()) else {}
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, errors="replace",
            timeout=wait, check=True, env={**tmux.safe_env(), **path, **(env or {})}).stdout
    except subprocess.CalledProcessError as e:
        said = (e.stderr or e.stdout or "").strip().splitlines()
        raise ValueError("\n".join(said[-lines:]) or f"git {args[0]} failed") from e
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"git {args[0]}: {type(e).__name__}") from e


def solo(entry: dict) -> str | None:
    """Why a launcher cannot join a run, or None."""
    return None if entry["icon"] in AGENTS else "takes no opening prompt, so it can't be compared"


def home(repo: str) -> str:
    """The tmux session a run opens in when none is working in its repository: one named
    after it, as tmux would spell it, rather than whichever the user has open."""
    return Path(repo).name.replace(".", "_").replace(":", "_")


def repos(folders: list[str]) -> list[str]:
    """The main checkouts among them, in order: what the sheet offers to start from."""
    return [d for d in dict.fromkeys(folders) if os.path.isdir(f"{d}/.git")][:8]


def source(cwd: str) -> dict:
    """The checkout a run would start from, and what of it the copies will not have: what the
    phone shows before launch."""
    try:
        top = _git(cwd, "rev-parse", "--show-toplevel").strip()
        inside = _git(cwd, "rev-parse", "--show-prefix").strip().rstrip("/")
    except ValueError as e:
        raise ValueError("That is not a folder in a git repository.") from e
    try:
        base = _git(top, "rev-parse", "--verify", "HEAD^{commit}").strip()
    except ValueError as e:
        raise ValueError("That repository has no commit to start from.") from e
    ignored = _git(top, "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                   "--directory").split("\0")[:-1]
    return {"repo": top, "base": base,
            # What later git calls use: `top` may be a linked worktree, removed before the run is.
            "git": _git(top, "rev-parse", "--path-format=absolute", "--git-common-dir").strip(),
            "from": _git(top, "rev-parse", "--abbrev-ref", "HEAD").strip(),
            "uncommitted": len(_changed(top)),
            "inside": inside,
            "submodules": os.path.exists(f"{top}/.gitmodules"),
            # A missing .env is what stops a project from running, so it is named first.
            "ignored": sorted(ignored, key=lambda p: not Path(p).name.startswith(".env"))[:3]}


def _changed(top: str | Path, untracked: str = "normal", *more: str,
             env: dict | None = None) -> list[str]:
    """Each changed or untracked file, also where the user's settings hide the untracked. No
    optional locks: an agent may be using git there."""
    return _git(top, "--no-optional-locks", "status", "--porcelain",
                f"--untracked-files={untracked}", *more, env=env).splitlines()


def models(entry: dict, cwd: str) -> list[str]:
    """The models a launcher may be given: those its configuration names, else those the
    agent itself lists, run in that repository, whose own configuration may add some, and in
    the environment of the tmux session a run from `cwd` opens in, so signed in to the same
    account. Empty when it lists none: its default."""
    if entry.get("models"):
        return entry["models"]
    if entry["icon"] not in AGENTS:
        return []
    with contextlib.suppress(ValueError):  # no repository: create refuses it anyway
        cwd = _git(cwd, "rev-parse", "--show-toplevel").strip()  # what create opens near
    if tmux.server_running():
        there = live.session_for(tmux.list_panes(), cwd, home(cwd))
        env = {**tmux.show_env(), **tmux.show_env(there)}
    else:
        env = tmux.server_env()
    return _listed(entry["command"], entry["icon"], cwd, tuple(sorted(env.items())),
                   int(time.time() // MODELS_TTL))


@functools.lru_cache(maxsize=32)
def _listed(command: str, icon: str, cwd: str, env: tuple, _when: int) -> list[str]:
    # Claude's SDK initialization returns its picker. Close stdin after that one control
    # request: no user message, model turn, or session to resume.
    request = '{"type":"control_request","request_id":"1","request":{"subtype":"initialize"}}\n'
    out = subprocess.run(mentions.argv(command, *AGENTS[icon][1]), capture_output=True, text=True,
                         timeout=30, check=True, env=dict(env), cwd=cwd,
                         input=request if icon == "claude" else "").stdout
    if icon == "claude":
        for line in out.splitlines():
            event = json.loads(line)
            if event.get("type") == "control_response" and event["response"]["request_id"] == "1":
                models = event["response"]["response"]["models"]
                return [m.get("resolvedModel") or m["value"] for m in models
                        if m["value"] != "default"]
        return []
    if icon == "gemini":
        return [m["id"] for m in json.loads(out)]
    if not out.lstrip().startswith("{"):  # one a line, display names after a tab or in parentheses
        separator = "  (" if icon == "freehand" else "\t"
        names = (line.partition(separator)[0].strip() for line in out.splitlines())
        return [m for m in names if m and " " not in m]
    return [m.get("selector") or m["slug"] for m in json.loads(out)["models"]
            if m.get("visibility", "list") == "list" and m.get("kind", "chat") == "chat"]


def create(cwd: str, prompt: str, picks: list[tuple[dict, str | None]],
           seen: tuple[str, int] | None = None) -> dict:
    """Start a run: one worktree and window per (launcher, model). Every worktree exists
    before any agent starts, so a failure there undoes them all with nothing lost; the
    record is saved before the windows open, so none is ever unaccounted for. `seen` is the
    commit and count of uncommitted changes the user was shown: refused if either moved."""
    if (over := len(prompt.encode()) - LONGEST) > 0:
        raise ValueError(f"The prompt is too long, by about {over} characters.")
    src, run_id = source(cwd), secrets.token_hex(4)
    if seen and seen != (src["base"], src["uncommitted"]):
        raise ValueError(f"The repository changed while this was open: {src['from']} is now at "
                         f"{src['base'][:8]}, with {src['uncommitted']} uncommitted. Check the "
                         "notes above, then start again.")
    folder = root() / run_id
    entries = []
    for n, (launcher, model) in enumerate(picks, 1):
        name = f"{n}-{launcher['icon']}"
        entries.append({"label": launcher["label"], "icon": launcher["icon"], "model": model,
                        # Flat: under "side-by-side/", a branch side-by-side would block them all.
                        "branch": f"side-by-side-{run_id}-{name}",
                        "worktree": str(folder / f"{Path(src['repo']).name}-{name}")})
    run = {"id": run_id, "prompt": prompt, **{k: src[k] for k in ("repo", "base", "git", "from")},
           "created": time.time(), "entries": entries, "pick": None}
    # Held until each window is on record: a discard in between could not find its pane.
    with _LOCK:
        made = []
        root().mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir()  # outside the undo: if it exists it is another run's
        try:
            for e in entries:
                made.append(e)  # first: an add that fails may still have made its branch
                _git(src["repo"], "worktree", "add", "-b", e["branch"], e["worktree"], src["base"])
            _update(lambda listed: listed.append(run))
        except (ValueError, OSError):
            for e in made:  # minutes old at most and no agent has seen them
                with contextlib.suppress(ValueError):  # the last may have neither
                    _git(src["git"], "worktree", "remove", "--force", e["worktree"])
                with contextlib.suppress(ValueError):  # at base only: one with work isn't ours
                    _git(src["git"], "update-ref", "-d", f"refs/heads/{e['branch']}", src["base"])
            shutil.rmtree(folder, ignore_errors=True)
            raise
        for n, (launcher, model) in enumerate(picks):
            started = _open(launcher, model, entries[n], n, prompt, src["repo"])
            try:
                run = change(run_id, lambda r, n=n, s=started: r["entries"][n].update(s))
            except OSError:  # an agent the record can't name could never be found or closed from it
                if started.get("birth"):
                    tmux.kill_pane(started["pane"], started["birth"])
                raise
    return run


def _open(launcher: dict, model: str | None, entry: dict, n: int, prompt: str, repo: str) -> dict:
    return _window(launcher, model, entry, n, repo, *AGENTS[launcher["icon"]][0],
                   PROMPT.format(prompt=prompt)
                   + (REPORT.format(folder=folder) if (folder := report(entry)) else ""))


def _window(launcher: dict, model: str | None, entry: dict, n: int, repo: str,
            *args: str) -> dict:
    # A window closes with its agent, taking the reason along: so as the agent exits, how it
    # went and what the window last showed are written to $0. In a subshell, as a launcher may
    # `exec` its agent.
    script = ("( " + launcher["command"] + ' "$@" ); code=$?; { echo "$code"; '
              'tmux capture-pane -p -S -200 -t "$TMUX_PANE"; } > "$0"; exit "$code"')
    command = ["sh", "-c", script, str(_exit_file(entry)),
               *(["--model", model] if model else []), *args]
    # Numbered, and the model without its provider: a long one is cut where they differ.
    short = model.split("/")[-1] if model else ""
    name = f"{n + 1} {launcher['label']} {short}".strip()[:40]
    try:
        try:
            pane, at = live.open_window(name, command, entry["worktree"], repo, home(repo))
        except subprocess.CalledProcessError as e:
            # An agent before it quit at once, and tmux, with no other window, went with it:
            # asked again, this starts the server. Not if it still runs: a timeout may have
            # opened the window all the same.
            if e.returncode == 124 or tmux.server_running():  # 124: tmux timed out
                raise
            pane, at = live.open_window(name, command, entry["worktree"], repo, home(repo))
        # The account its tmux session gives a Codex: its transcript is in there.
        account = {"home": str(plan_usage.home("codex", {**tmux.show_env(), **tmux.show_env(at)}))
                   } if launcher["icon"] == "codex" else {}
        return {"pane": pane, "birth": tmux.pane_pid(pane), "server": tmux.server_uid(),
                "started": time.time(), **account}
    except Exception as e:  # noqa: BLE001 - the others still start, and this card says why
        # Not the exception itself: tmux's carries the command line, and so the prompt.
        logger.warning("side-by-side window failed: %s", type(e).__name__)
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


_carrying = asyncio.Lock()  # a second tap finds the window the first one opened


async def carry_on(run_id: str, n: int, launchers: list[dict], watcher) -> tuple[str, str]:
    """Go on with the pick: its pane while that is open, else its session resumed in its
    worktree, in a new window that is then the entry's, else a fresh agent of its kind and model
    there. The pane, and which of the three. Only ever the user's tap, and nothing is sent."""
    async with _carrying:
        run = get(run_id)
        e = _entry(run, n)
        if run["pick"] != n:
            raise ValueError("Pick it first.")
        # Not one tmux was told to keep after its agent left.
        if (pane := await asyncio.to_thread(_ours, e)) and not await asyncio.to_thread(
                tmux.pane_dead, pane.id):
            return pane.id, "open"
        if not os.path.isdir(e["worktree"]):
            raise ValueError("Its folder is gone, so there is nothing to continue in.")
        last = await asyncio.to_thread(_ended, e)
        if e.get("session") and e["icon"] in agent_history.RESUMABLE:
            # Freehand keeps no list of what runs: whether anything does in its folder says.
            alone = e["icon"] == "freehand"
            if alone and (why := await asyncio.to_thread(_running, e["worktree"], 0)):
                raise ValueError(f"Not resumed: {why}.")
            got = await live.resume(e["session"], watcher, {}, near=run["repo"],
                                    home=home(run["repo"]), model=e["model"], alone=alone)
            if not got.get("pane_id"):
                raise ValueError(f"Its session could not be resumed: {got['reason']}.")
            pane_id, how = got["pane_id"], "resumed"
            if got["status"] != "opened":  # open already, by hand say: shown, never made ours
                return pane_id, "open"
            opened = await asyncio.to_thread(lambda: {
                "pane": pane_id, "birth": tmux.pane_pid(pane_id), "server": tmux.server_uid(),
                "started": time.time()})
        else:
            launcher = next((x for x in launchers if x["label"] == e["label"]), None)
            if not launcher:
                raise ValueError(f"{e['label']} is no longer in the New session list.")
            args = ["--conversation", e["session"]] if e.get("session") else []  # Antigravity's
            opened = await asyncio.to_thread(_window, launcher, e["model"], e, n, run["repo"],
                                             *args)
            if not opened.get("birth"):
                raise ValueError(opened.get("error") or "Its window closed at once.")
            how = "resumed" if args else "started"

        def tie(r: dict) -> None:  # unless the pick moved on while its window opened
            if r["pick"] != n or r["entries"][n].get("discarded"):
                tmux.kill_pane(opened["pane"], opened["birth"])
                raise ValueError("It is no longer the pick.")
            r["entries"][n].update(opened)
            if _ended(e) == last:  # how the last one did, not the one just opened
                _exit_file(e).unlink(missing_ok=True)
        await asyncio.to_thread(change, run_id, tie)
        return opened["pane"], how


def facts(run: dict, n: int) -> dict:
    """Where an entry's work is since the run's commit, measured with git, never taken from
    what the agent says it did: all three zero when it changed nothing."""
    e = _entry(run, n)
    here, branch = os.path.isdir(e["worktree"]), f"refs/heads/{e['branch']}"
    try:
        _git(run["git"], "rev-parse", "--verify", "--quiet", branch)
    except ValueError:
        if not here:
            raise ValueError("Its branch was deleted, so there is nothing left to show.") from None
        branch = run["base"]
    at = e["worktree"] if here else run["git"]
    if here and not os.path.samefile(_git(at, "rev-parse", "--show-toplevel").strip(), at):
        raise ValueError("its folder is no longer a worktree")  # git found one above it
    inert = _inert(at)
    rows = [x.partition("\t") for x in _git(at, "ls-files", "-svz", env=inert).split("\0")
            ] if here else []
    def since(ref: str) -> int:
        return int(_git(at, "rev-list", "--count", *ref.split(), f"^{run['base']}"))
    # Its branch is what a merge takes: work not committed, or committed elsewhere, is not on it.
    return {"commits": since(branch), "elsewhere": since(f"HEAD ^{branch}") if here else 0,
            "uncommitted": len(_changed(at, "normal", "--ignore-submodules=dirty",
                                        env=inert)) if here else 0,
            # Never read: git would run what each one's own configuration names.
            "submodules": any(tag[2:].startswith("160000") and os.path.exists(f"{at}/{x}/.git")
                              for tag, _, x in rows),
            # assume-unchanged (a small letter) and skip-worktree (S) hide edits from it. One a
            # sparse checkout left out is not here to be edited.
            "overlooked": any(tag[:1].islower() or (tag[:1] == "S" and os.path.lexists(f"{at}/{x}"))
                              for tag, _, x in rows),
            # Somewhere to push its branch to, where it is not yet.
            "pushable": bool(_git(run["git"], "remote").strip()) and not _git(
                run["git"], "for-each-ref", "--count=1", f"refs/remotes/*/{e['branch']}").strip(),
            "on": _git(at, "rev-parse", "--abbrev-ref", "HEAD").strip() if here else None}


def _inert(wt: str) -> dict[str, str]:
    """What keeps git from running a program the repository configures, for a look made
    without the user asking: its fsmonitor, hooks and content filters (git has no switch for all of
    those). The user's own, such as Git LFS's, are theirs and still run."""
    listed = _git(wt, "config", "--includes", "--show-scope", "--name-only", "--list", "-z")
    fields = listed.split("\0")[:-1]
    off = {"core.fsmonitor": "false", "core.hooksPath": os.devnull}
    for scope, key in zip(fields[::2], fields[1::2], strict=True):
        if scope in ("local", "worktree") and key.startswith("filter."):
            off[key] = "false" if key.endswith(".required") else ""
    had = int(tmux.safe_env().get("GIT_CONFIG_COUNT") or 0)
    return {"GIT_CONFIG_COUNT": str(had + len(off)), "GIT_NO_LAZY_FETCH": "1",
            **{f"GIT_CONFIG_{part}_{n}": text for n, pair in enumerate(off.items(), had)
               for part, text in zip(("KEY", "VALUE"), pair, strict=True)}}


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


def _only_here(wt: str) -> tuple[str | None, list[str], str]:
    """Why removing the worktree would lose something, or None. It asks whether anything at
    all exists only there, and saves nothing itself: each kind of state saved is one more to
    get wrong. Branches, tags and stashes are the repository's, so what is on them is safe.
    When files are all it would lose, those too, for the user to decide on, and an id that
    changes with any name in them, also inside a folder git shows as one name, and with any
    save of one or staged version."""
    top, own = _git(wt, "rev-parse", "--path-format=absolute", "--show-toplevel",
                    "--git-dir").splitlines()
    if not os.path.samefile(top, wt):  # its .git is gone, and git found a repository above it
        return "it is no longer a worktree", [], ""
    if _unfinished(own):
        return "a merge, rebase or the like is unfinished", [], ""
    if os.path.exists(f"{own}/locked"):  # git worktree lock: git itself wants it forced twice
        return "it is locked", [], ""
    if any(not x.startswith("H ") for x in _git(wt, "ls-files", "-v").splitlines()):
        # assume-unchanged hides edits
        return "some files are marked for git to overlook", [], ""
    # Every commit HEAD has been at here: that log goes with the folder.
    been = {"HEAD", *_git(wt, "log", "-g", "--format=%H", "HEAD").split()}
    if int(_git(wt, "rev-list", "--count", *been, "--not", "--branches", "--tags")):
        return "it has commits that are on no branch", [], ""
    staged = _git(wt, "ls-files", "-s")
    if any(x.startswith("160000") for x in staged.splitlines()):
        return "it has a submodule", [], ""
    # Every option spelled out: the user's own settings may hide untracked files or submodules.
    left = _git(wt, "--no-optional-locks", "status", "--porcelain", "-z",
                "--ignored", "--no-renames", "--untracked-files=normal",
                "--ignore-submodules=none").split("\0")[:-1]
    names = [x[3:] for x in left]
    folders, inside = tuple(f"{wt}/{x}" for x in names if x.endswith("/")), []
    for at, dirs, files in os.walk(wt):  # a repository in a tracked folder is not in status
        # A bare one has no .git: its own folder is what one holds.
        here = {*dirs, *files}
        if at != wt and (".git" in here or here >= {"HEAD", "objects", "refs"}):
            return f"{os.path.relpath(at, wt)}/ holds a repository of its own", [], ""
        if f"{at}/".startswith(folders):
            inside += (os.path.relpath(f"{at}/{x}", wt) for x in dirs + files)
    seen, deleted = [staged], {x[3:] for x in left if "D" in x[:2]}
    for x in names + inside:
        seen.append(x)
        # Any other missing one raises: its name was not read right, so nor would a save be seen.
        if x not in deleted or os.path.lexists(f"{wt}/{x}"):
            at = os.lstat(f"{wt}/{x}")  # ctime: any write moves it, and nothing sets it back
            seen.append(f"{at.st_ino} {at.st_ctime_ns}")
    which = hashlib.sha256("\0".join(seen).encode()).hexdigest()[:16]
    if not left:
        return None, [], which
    return ("it holds files git ignores" if all(x.startswith("!!") for x in left)
            else "it has uncommitted changes"), left, which


def _remove(wt: str, delete: str | None) -> tuple[dict | None, int]:
    """Remove a worktree nothing is only in, or only the files `delete` names (an id the user
    was shown them with): why it stays, or None, and how many files went. It is looked at,
    renamed, then looked at again. By then no process has anything in it open, and the new name
    is on no record of git's, so nothing writes there and that look is what the removal takes."""
    aside = f"{wt}.discarding"
    both = {"why": f"its files are in {aside}, as something was written to its old place"}
    if os.path.isdir(aside):  # it was not finished with, or the daemon stopped in between
        if os.path.lexists(wt):
            return both, 0
        os.rename(aside, wt)
    if not os.path.isdir(wt):
        return None, 0
    for at in (wt, aside):
        if at == aside:
            own = _git(wt, "rev-parse", "--path-format=absolute", "--git-dir").strip()
            pointer, record = Path(f"{wt}/.git").read_bytes(), os.path.join(own, "gitdir")
            listed = os.path.join(own, Path(record).read_text().strip())
            if os.path.islink(wt) or os.path.realpath(listed) != os.path.realpath(f"{wt}/.git"):
                return {"why": "it is no longer a worktree"}, 0  # its .git is another's
            os.utime(record)  # or git, run in a renamed one, notes the new name after a day
            os.rename(wt, aside)
        why, left, which = _running(at), [], ""
        if not why:
            why, left, which = _only_here(at)
        if why and not (left and delete == which):
            if at == aside:
                if os.path.lexists(wt):
                    return both, 0
                os.rename(aside, wt)
            # Every name: `delete` removes all of them, so the user sees all.
            names = [x[3:] for x in left]
            return {"why": why, "left": names, "count": len(names), "id": which}, 0
    try:
        shutil.rmtree(aside)
    except OSError as e:  # what is left is still a worktree, to look at again
        Path(f"{aside}/.git").write_bytes(pointer)
        if not os.path.lexists(wt):
            os.rename(aside, wt)
        return {"why": f"not all of it could be deleted ({e.strerror or e})"}, 0
    shutil.rmtree(own)  # its record in the repository, as `git worktree remove` does
    return ({"why": "something was written to it as it was removed"} if os.path.lexists(wt)
            else None), len(left)


def _unfinished(own: str) -> bool:
    return any(os.path.lexists(f"{own}/{name}") for name in UNFINISHED)


def commit(run_id: str, n: int) -> dict:
    """Commit what an entry left uncommitted to its branch, as the user would: their identity,
    their hooks. Some agents' sandboxes cannot write to a worktree's git dir, so their branch
    is still where it started. Only ever the user's tap."""
    run = get(run_id)
    e = _entry(run, n)
    wt = e["worktree"]
    if not os.path.isdir(wt):
        raise ValueError("Its folder is gone.")
    on = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if on != e["branch"]:
        raise ValueError("Its folder is on " + ("no branch" if on == "HEAD" else on)
                         + ", not its own branch. Open the pane to sort that out.")
    if _unfinished(_git(wt, "rev-parse", "--path-format=absolute", "--git-dir").strip()):
        raise ValueError("A merge, rebase or the like is unfinished there. Open the pane.")
    rows = _changed(wt, "all", "--no-renames")  # inside an untracked folder too
    # A staged file changed again, or a staged deletion made again (git lists it twice).
    if any(x[0] not in " ?" and x[1] != " " for x in rows) or (
            {x[3:] for x in rows if x[0] == "D"} & {x[3:] for x in rows if x[:2] == "??"}):
        raise ValueError("Some files were staged, then changed again: committing would lose "
                         "the staged version. Open the pane to sort that out.")
    _git(wt, "add", "-A")
    # Not the prompt: the user never sees this message, and a push would carry it off.
    _git(wt, "commit", "-q", "-m", f"Work by {e['label']} in a side-by-side run",
         wait=600, lines=8)  # a hook may run a whole test suite, and says why it refused
    return change(run_id, lambda r: r["entries"][n].update(committed=time.time()))


def discard(run_id: str, n: int, delete: str | None = None) -> str | None:
    """Close the one pane this entry was given, and remove its worktree if nothing is only
    there; otherwise the folder stays, with why in `kept`, and discarding again looks again.
    When files are all that keeps it, `kept` names them, and `delete` naming that very list
    deletes them with the folder. Its branch stays whatever happens. Returns the pane closed.
    The user's pick is refused."""
    with _LOCK:
        run = get(run_id)
        e = _entry(run, n)
        if run["pick"] is None or run["pick"] == n:
            raise ValueError("pick the one to keep first" if run["pick"] is None
                             else "that is the one you picked")
        pane = _ours(e)
        closed = pane.id if pane and tmux.kill_pane(pane.id, pane.pid) else None
        try:
            kept, deleted = _remove(e["worktree"], delete)
        except (ValueError, OSError) as no:
            kept, deleted = {"why": f"it could not be removed ({no})"}, 0
        change(run_id, lambda r: r["entries"][n].update(
            discarded=time.time(), kept=kept, deleted=deleted or e.get("deleted", 0)))
        return closed


def _working_in(folder: str) -> list[str]:
    """The processes whose directory, or a file they hold open or mapped, is in `folder`, by
    name. A mapping outlives its descriptor, and is written through without one."""
    found = []
    for proc in PROC.glob("[0-9]*"):
        with contextlib.suppress(OSError):  # ended since the listing, or another user's
            for link in (proc / "cwd", *(proc / "fd").iterdir()):
                with contextlib.suppress(OSError):
                    if Path(os.readlink(link)).is_relative_to(folder):
                        break
            else:
                if os.fsencode(f"{folder}/") not in (proc / "maps").read_bytes():
                    continue
            found.append((proc / "comm").read_text().strip())
    return found


def _running(folder: str, wait: float = 5) -> str | None:
    """What still runs in the worktree once the closed agent has had time to end: it could
    write there after the look at what it holds."""
    if not (PROC / "self").exists():  # macOS
        return "this system can't tell whether something still runs in it"
    until = time.monotonic() + wait
    while (names := _working_in(os.path.realpath(folder))) and time.monotonic() < until:
        time.sleep(0.05)
    return f"{names[0]} is still running in it" if names else None


_looked: dict[str, float] = {}  # worktree -> when its session was last looked for


def _sessions(entries: list[dict]) -> dict[str, dict]:
    """The session and transcript now found, by worktree, for entries without one. Asked of
    agent-history's index: only that agent ever worked in its worktree, so the first session
    there is its own. Antigravity is not in the index but keeps each folder's conversation."""
    now = time.time()
    due = {e["worktree"]: e["icon"] for e in entries
           if e["icon"] in {*agent_history.RESUMABLE, "antigravity"} and e.get("birth")
           and not e.get("session")
           and ((at := _looked.get(e["worktree"])) is None
                or (now - at > RETRY and now - e["started"] < YOUNG))}
    if not due:
        return {}
    _looked.update(dict.fromkeys(due, now))
    # Codex has no hook that indexes a session as it goes, and each account has its own.
    live_in = [h for e in entries if due.get(e["worktree"]) == "codex" for h in (
        str(plan_usage.home("codex", plan_usage.pane_env(e["birth"], "codex"))), e.get("home"))
        if h]
    for home in dict.fromkeys(live_in and [*live_in, *accounts.codex_homes()]) or [None]:
        agent_history.reconcile(home)
    found = {cwd: {"session": s["session_id"], "source": s.get("source")}
             for cwd, s in agent_history.first_in(due).items()}
    if "antigravity" in due.values():
        kept = Path.home() / ".gemini/antigravity-cli/cache/last_conversations.json"
        ids = scratch.load(kept, {})
        found |= {cwd: {"session": ids[cwd]} for cwd in due if isinstance(ids.get(cwd), str)}
    return found


def _made(e: dict, begun: float, pages: list[dict], taken: set[tuple]) -> dict[str, int]:
    """The scratch pages this entry's agent made since its run began, {name: inode}: those
    whose meta.json names its pane, under its tmux server, which never uses an id twice (an
    agent may round the time it writes, so a minute's slack there). Every Codex session's
    pages name the pane that started Codex's daemon (scratch.resolve), so there it is the
    pages its agent gave the user a link to, but those of another entry's pane (`taken`)."""
    if e["icon"] != "codex":
        return {p["name"]: p["inode"] for p in pages if p["by"] == (e["server"], e["pane"])
                and (p["created"] or 0) >= begun - 60}
    told = transcript.told(Path(e["source"])) if e.get("source") else ""
    return {p["name"]: p["inode"] for p in pages if (p["created"] or 0) >= begun
            and p["by"] not in taken
            and any(f"/scratch/{name}/" in told for name in (p["name"], quote(p["name"])))}


def observe(states: list[dict], kept: dict[str, dict] | None = None) -> None:
    """Note, for each entry, the model and cost its own status line gives, and the pane's
    headline, session name and summary: they go with the pane, and the card still shows them
    after. Name and summary stand once there is a pick, as that session may go on to other
    work; `kept`, those of panes gone by now (kept_cards), serve an entry that has none noted.
    And its transcript and the scratch pages it made, which outlast the pane: what the card
    shows of what it produced, and how long it took (first_task), read while it is not at work."""
    by_pane = {(s.get("pane_id"), s.get("birth")): s for s in states}
    listed, server, top = runs(), tmux.server_uid(), scratch.configured()
    opened = [e for r in listed for e in r["entries"] if e.get("birth")]
    sessions = _sessions(opened)
    # The server as _open notes it, without its start; a page with none noted yet is of now's.
    pages = [p | {"by": ((p["server"] or "").rpartition(":")[0] or server, p["pane"])}
             for p in (scratch.makers(Path(top)) if top and opened else ())]
    taken = {(e["server"], e["pane"]) for e in opened if e["icon"] != "codex"}
    noted = []
    for run in listed:
        for n, e in enumerate(run["entries"]):
            if not e.get("birth"):
                continue
            s = by_pane.get((e["pane"], e["birth"])) if e["server"] == server else None
            new = {**sessions.get(e["worktree"], {})}
            if s and not e.get("discarded"):
                new |= {"ran": s.get("model"), "cost": s.get("cost"), "said":
                        s.get("headline") or s.get("status_line") or s.get("session_summary")}
            card = s or (kept or {}).get(f"{e['server']}:{e['pane']}:{e['birth']}", {})
            new |= {k: card.get(of) for k, of in (("name", "bootstrap_title"),
                                                  ("about", "session_summary"))
                    if not e.get(k) or (s and run["pick"] is None)}
            # Also once its pane is gone: a resumed turn may have ended before this look.
            if e["icon"] == "codex" and e.get("session") and e.get("source"):
                new["source"] = str(transcript.latest(Path(e["source"]), e["session"]))
            if not (s and e["icon"] == "codex" and s.get("activity") == "running"):  # at turn's end
                had = e | {k: v for k, v in new.items() if v}
                old, made = e.get("made", {}), _made(had, run["created"], pages, taken)
                # A link names a page, not which folder: another that took the name stays out.
                new["made"] = made | old if e["icon"] == "codex" else old | made
            if not (s and s.get("activity") == "running"):
                new["work"] = _work(e | {k: v for k, v in new.items() if v})
            new = {k: v for k, v in new.items() if v and e.get(k) != v}
            if new:
                noted.append((run["id"], n, new))
    for run_id, n, new in noted:
        change(run_id, lambda r, n=n, new=new: r["entries"][n].update(new))


def _work(e: dict) -> dict | None:
    """What first_task reads of the entry's record, with the state of the file it was read
    from: read again only once that changes, and never once it is done."""
    had = e.get("work") or {}
    if had.get("done") or not e.get("session"):
        return None
    try:
        path = first_task.record(e["icon"], e["session"], e.get("source"))
        stat = path and path.stat()
    except OSError:
        return None
    at = stat and [stat.st_mtime_ns, stat.st_size]
    return first_task.read(e["icon"], path) | {"at": at} if at and had.get("at") != at else None


def kept_cards(history) -> dict[str, dict]:
    """{pane uid: its last state} as kept across restarts, some longer than their tmux server:
    what a run whose windows closed before it was noted is called. Read before the watcher
    starts, as its first look drops those of panes that closed while the daemon was down."""
    with contextlib.suppress(OSError, ValueError, sqlite3.Error):
        return {uid: (row["card"] or {}).get("state") or {}
                for uid, row in history.load_checkpoints().items()} if history and runs() else {}
    return {}


async def run(watcher, kept: dict[str, dict]) -> None:
    seen = 0
    while True:
        seen = await watcher.wait_for_state_change(seen, 60)
        try:
            await asyncio.to_thread(observe, list(watcher.states), kept)
        except Exception:  # one bad look must not end the loop
            logger.warning("side-by-side watch failed", exc_info=True)
