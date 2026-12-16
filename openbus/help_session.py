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
from collections.abc import Callable
from pathlib import Path

from . import accounts, help_page, live, mentions, scratch, side_by_side, tmux
from .history import AGENT_TOOLS

PAGE = "help"  # its scratch folder
MARK = "@tmuxrc_help"  # the tmux pane option on the session started here
SETTLE = 60  # seconds a request just typed may take to show as work
PROMPT = ("The person tapped Help. Follow {brief}\nThe app is at {app}\nYour data file is {data}\n"
          "Draw the page with: {draw}")
AGAIN = "Help was tapped again. Follow the same brief from the start and draw the page anew."
_ONE = threading.Lock()  # two taps, one session
_asked = 0.0


def session() -> tuple[str, str] | None:
    """(pane id, pid) of the Help session, while it is open."""
    if not tmux.server_running():
        return None
    rows = tmux.rows("list-panes", f"#{{{MARK}}}\t#{{pane_dead}}\t#{{pane_id}}\t#{{pane_pid}}")
    return next(((pane, pid) for mark, dead, pane, pid in rows if mark == "1" and dead != "1"),
                None)


def start(launcher: dict, root: Path, states: list[dict], app: str,
          send: Callable[[str, str, str], None]) -> tuple[str, str]:
    """The Help session's pane, and what the tap did: "started" it, asked it "again", or found
    it "working". Its page's meta.json is written here, so the link shows something at once.
    `send(pane, pid, text)` types, and only ever into the session started here."""
    global _asked  # noqa: PLW0603 - one session, so one clock
    with _ONE:
        folder, how = root / PAGE, "working"
        if folder.exists() and scratch.load(folder / "meta.json", {}).get("made_by") != PAGE:
            raise ValueError(f"Scratch has a page named {PAGE} that Help did not make. Rename it.")
        if found := session():
            pane, pid = found
            state = next((s for s in states if (s.get("pane_id"), s.get("birth")) == found), {})
            if state.get("tool") not in AGENT_TOOLS or state.get("activity") != "idle" \
                    or state.get("agents") or time.time() - _asked < SETTLE:
                if folder.exists():
                    return pane, how
            else:
                send(pane, pid, AGAIN)
                how = "again"
        else:
            # Where most sessions of its kind sit: a folder that agent has already been let into.
            homes = Counter(s["cwd"] for s in states if s.get("tool") == launcher["icon"]
                            and os.path.isdir(s.get("cwd") or ""))
            data = accounts.store_path().with_name("help.json")
            # -P: never an openbus of the folder it runs in.
            prompt = PROMPT.format(
                brief=Path(__file__).with_name("help_prompt.txt"), app=app, data=data,
                draw=shlex.join([sys.executable, "-P", "-m", "openbus.help_page", str(data),
                                 str(folder), app]))
            pane, _ = live.open_window("Help", mentions.argv(
                launcher["command"], *side_by_side.AGENTS[launcher["icon"]][0], prompt),
                homes.most_common(1)[0][0] if homes else os.path.expanduser("~"))
            tmux.run("set-option", "-p", "-t", pane, MARK, "1")
            how = "started"
        if how != "working":  # else its page was deleted meanwhile
            _asked = time.time()
        folder.mkdir(exist_ok=True)
        drawn = (folder / "index.html").exists()
        help_page.note(folder, pane, made_by=PAGE,
                       updating="Reading every session" if drawn else "",
                       **({} if drawn else {"description": "What to decide, what is stuck behind "
                                            "it and what you get. Reading every session now."}))
        return pane, how
