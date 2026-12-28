"""Help: one tap has an agent map what needs the person (docs/design/help.md). It is one
session, marked in tmux, that writes one scratch page: the agent follows help_prompt.txt and
help_page.py draws what it finds."""
from __future__ import annotations

import os
import shlex
import sys
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import accounts, help_page, live, mentions, scratch, side_by_side, tmux
from .agents import AGENTS

PAGE = "help"  # its scratch folder
WINDOW = "tmuxrc-catchup"  # its window, in the app's own session (live.INTERNAL)
MARK = "@tmuxrc_help"  # the tmux pane option on the session started here
SETTLE = 60  # seconds a request just typed may take to show as work
PROMPT = ("The person tapped Catch up. Follow {brief}\nThe app is at {app}\n"
          "Your data file is {data}\nDraw the page with: {draw}")
_ONE = threading.RLock()  # two taps, one session
_asked = 0.0


def session() -> tuple[str, str] | None:
    """(pane id, pid) of the Help session, while it is open: a marked pane in the app's own
    session only. A mark elsewhere (an older build opened it among the person's sessions) is
    a session of theirs by now, never restarted and never Catch up's (help.md)."""
    if not tmux.server_running():
        return None
    rows = tmux.rows("list-panes", f"#{{{MARK}}}\t#{{pane_dead}}\t"
                     f"#{{==:#{{session_name}},{live.INTERNAL}}}\t#{{pane_id}}\t#{{pane_pid}}")
    return next(((pane, pid) for mark, dead, home, pane, pid in rows
                 if mark == "1" and dead != "1" and home == "1"), None)


def account(launcher: dict, cwd: str, usage: list[dict]) -> str | None:
    """Another signed-in account (its config dir) when the plan of the one the launcher would
    start on in `cwd`, in the app's own session, is used up, as plan usage has it; None to
    leave that be."""
    provider = launcher.get("provider")
    until = {d: max(ends) / 1000 for a in usage if a["provider"] == provider for d in a["dirs"]
             if (ends := [w["resets_at"] for w in a["windows"]  # "7d Fable" limits one model
                          if w["pct"] >= 100 and " " not in w["window"]])}
    env = {**tmux.show_env(fresh=True), **tmux.show_env(live.INTERNAL, fresh=True)}  # {}: missing
    if side_by_side.starts_on(cwd, env).get(provider) not in until:
        return None
    names = {p["dir"]: p["name"] for p in accounts.profiles()
             if p["provider"] == provider and p["signed_in"]}
    known = {d for a in usage if a["windows"] for d in a["dirs"]}  # one read to have some, first
    if free := min((d for d in names if d not in until), key=lambda d: d not in known,
                   default=None):
        return free
    raise ValueError("no account has plan left: " + ", ".join(
        f"{names.get(d, accounts.tilde(d))} is out until "
        f"{datetime.fromtimestamp(at).astimezone():%A %-I:%M %p}" for d, at in until.items()))


def _ours(folder: Path | None) -> None:
    """Refuse a folder Catch up did not make (None: one found not to be)."""
    if not (folder and help_page.made_here(folder)):
        raise ValueError(f"Scratch has a page named {PAGE} that Catch up did not make. "
                         "Rename it.")


def _still_idle(pane: str, state: dict) -> bool:
    """Whether nothing was drawn in the pane since its idle reading, as a message someone just
    sent it would be. A hint, to the second: a restart may still replace one (help.md)."""
    drawn = tmux.run("display-message", "-p", "-t", pane, "#{window_activity}")
    return float(drawn or 0) <= (state.get("parsed_at") or 0)


def _anew(folder: Path, data: Path, pane: str | None = None) -> str:
    """Before a run is asked for: clear the last one's data and page (under the folder's lock,
    which a publisher holds while it exports), so the link waits for this run's (help.md).
    Returns the run's `created`."""
    data.unlink(missing_ok=True)
    folder.mkdir(exist_ok=True)
    with scratch.locked(folder) as fd:
        # Again, and on the folder locked: another page may have taken its place meanwhile.
        moved = folder.stat().st_ino != os.fstat(fd).st_ino
        if moved or (any(folder.iterdir()) and not help_page.made_here(folder)):
            _ours(None)
        try:  # in the folder locked, whatever its path names by now
            os.unlink("index.html", dir_fd=fd)
            drawn = True
        except FileNotFoundError:
            drawn = False
        # Dated from this run, which scratch times its placeholder from; an update all the same.
        # To the microsecond: a page announced a moment before is the last run's.
        created = datetime.now().astimezone().isoformat("T")
        help_page.note(folder, pane, held=True, made_by="help",
                       updating="Reading every session" if drawn else "", created=created,
                       description="What to decide, what is stuck behind it and what you get. "
                                   "Reading every session now.")
    return created


def tap(launcher: dict, root: Path, states: list[dict], app: str, usage: list[dict]) -> dict:
    """A tap's answer (start), read in one go with the run it started or found: its pane and
    process, when it was asked for, which its page's news names too, and whether it is drawn."""
    with _ONE:
        pane, how = start(launcher, root, states, app, usage)
        asked, drawn = run(root)
        return {"pane": pane, "how": how, "birth": tmux.pane_pid(pane), "asked": asked,
                "ready": how == "working" and drawn}


def run(root: Path) -> tuple[float, bool]:
    """When the last run was asked for (its meta.json's `created`, which _anew writes before
    it starts, so a restart keeps it; 0 for none), and whether it has drawn its page since."""
    folder = root / PAGE
    started = scratch.when(scratch.load(folder / "meta.json", {}).get("created")) or 0.0
    try:
        return started, started > 0 and (folder / "index.html").stat().st_mtime >= started
    except OSError:
        return started, False


def start(launcher: dict, root: Path, states: list[dict], app: str,
          usage: list[dict]) -> tuple[str, str]:
    """The Catch up session's pane, and what the tap did: "started" it, started it "again" as a
    fresh conversation in the same pane, or found it "working". Its page's meta.json is written
    here before the run is asked for, and its page waits for that run, so the link shows the
    scratch placeholder at once. The only pane it restarts is the one it started (MARK)."""
    global _asked  # noqa: PLW0603 - one session, so one clock
    with _ONE:
        folder, how = root / PAGE, "working"
        _ours(folder)
        # Each run starts with none: handed the last one's, an agent edits it, and what it held
        # then is on the new page unchecked. help_page.py keeps what that one asked.
        data = accounts.store_path().with_name("help.json")
        found = session()
        state = next((s for s in states if (s.get("pane_id"), s.get("birth")) == found), {})
        if state.get("activity") == "quota_blocked":
            raise ValueError("its session is out of plan. Close it, and Catch up starts on an "
                             "account that has some left")
        if found and (state.get("tool") not in AGENTS or state.get("activity") != "idle"
                      or state.get("agents") or time.time() - _asked < SETTLE
                      or not _still_idle(found[0], state)):
            pane = found[0]
            if folder.exists():
                return pane, how
        else:
            # Where most sessions of its kind sit: a folder that agent has already been let into.
            homes = Counter(s["cwd"] for s in states if s.get("tool") == launcher["icon"]
                            and os.path.isdir(s.get("cwd") or ""))
            cwd = homes.most_common(1)[0][0] if homes else os.path.expanduser("~")
            config = account(launcher, cwd, usage)
            created = _anew(folder, data, found and found[0])
            # -P: never an openbus of the folder it runs in. Its run, so a page drawn after
            # another run began is refused (help_page.main).
            prompt = PROMPT.format(
                brief=Path(__file__).with_name("help_prompt.txt"), app=app, data=data,
                draw=shlex.join([sys.executable, "-P", "-m", "openbus.help_page", str(data),
                                 str(folder), app, created]))
            command = mentions.argv(launcher["command"],
                                    *AGENTS[launcher["icon"]]["prompt"], prompt)
            if config:
                command = accounts.command(launcher["provider"], config, command)
            if found:  # a fresh conversation: the last one's history is only cost (help.md)
                pane, how = found[0], "again"
                # Still Catch up's: _anew may have waited while the user took the pane for theirs.
                ours = f"#{{&&:#{{{MARK}}},#{{==:#{{session_name}},{live.INTERNAL}}}}}"
                if not tmux.respawn(found[0], command, cwd, found[1], ours):
                    raise tmux.PaneChangedError(f"{found[0]} is no longer Catch up's {found[1]}")
            else:
                pane, _ = live.open_window(WINDOW, command, cwd, home=live.INTERNAL, outright=True)
                tmux.run("set-option", "-p", "-t", pane, MARK, "1")
                how = "started"
            _asked = time.time()
        if how != "again":  # its pane, now that it has one (or its page, deleted meanwhile)
            folder.mkdir(exist_ok=True)
            help_page.note(folder, pane, made_by="help")
        return pane, how
