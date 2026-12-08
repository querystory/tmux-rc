"""Desktop notifications, through notify-send, on the machine the daemon runs on.

A sender with PushSender's shape (send/close), so PushManager hands it the very payloads
it pushes to phones: a pane blocked on the user reaches the desktop under the same settle,
once-per-turn and rate rules, for every agent the watcher reads. Only those blocks
(`block:<pane>` tags) are its business; a chat card or a landed page is the app's.

It notifies even when the pane is on screen. tmux cannot say which client the user is
looking at: with one terminal tab per client, every client reports itself focused (with
`focus-events` off, and with it on for clients attached before), so "in front" guesses
wrong exactly when the user has switched tabs, the case a notification is for. A banner
too many is cheaper than a block missed.

A click shows the pane in the terminal already showing its window, never in another: a
Ghostty client's environment names its surface (GHOSTTY_SURFACE_ID), which Ghostty's
present-surface action brings forward, switching tab and split. In any other terminal, or
when no client is on the pane's session, the click only dismisses.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

from . import tmux

logger = logging.getLogger(__name__)

ICON = Path(__file__).resolve().parent.parent / "web" / "icon.svg"
# notify-send --wait holds a thread until the notification is clicked or dismissed. GNOME
# keeps unclicked ones in its tray indefinitely, so a wait is cut off after an hour: a
# click later than that only clears it, which is no loss for a question that old.
WAIT_SECONDS = 3600.0
GHOSTTY = ("com.mitchellh.ghostty", "/com/mitchellh/ghostty")


def _background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="tmux-rc-desktop", daemon=True).start()


def _ghostty_surface(client_pid: str) -> str | None:
    try:
        env = Path(f"/proc/{client_pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return None
    return next((e.split(b"=", 1)[1].decode() for e in env
                 if e.startswith(b"GHOSTTY_SURFACE_ID=")), None)


def show_pane(pane_id: str) -> bool:
    """Bring `pane_id` forward in the Ghostty surface whose tmux client is on its window,
    preferring one already showing that window. False when no Ghostty surface is."""
    window = tmux.run("display-message", "-p", "-t", pane_id, "#{window_id}")
    clients = [row.split("\t") for row in tmux.run(
        "list-clients", "-F", "#{client_pid}\t#{session_name}\t#{window_id}").splitlines()]
    sessions = {row.split("\t")[0] for row in tmux.run(
        "list-windows", "-a", "-F", "#{session_name}\t#{window_id}").splitlines()
        if row.endswith(f"\t{window}")}
    candidates = sorted((c for c in clients if c[1] in sessions), key=lambda c: c[2] != window)
    for pid, session, _ in candidates:
        if surface := _ghostty_surface(pid):
            tmux.run("select-window", "-t", f"={session}:{window}")
            tmux.run("select-pane", "-t", pane_id)
            subprocess.run(
                ["gdbus", "call", "--session", "--dest", GHOSTTY[0], "--object-path",
                 GHOSTTY[1], "--method", "org.gtk.Actions.Activate", "present-surface",
                 f"[<uint64 {int(surface, 16)}>]", "{}"],
                capture_output=True, timeout=5, check=True)
            return True
    return False


class DesktopSender:
    def __init__(self, start: Callable[[Callable[[], None]], None] = _background):
        self.start = start
        self.available = shutil.which("notify-send") is not None
        if not self.available:
            logger.warning("desktop notifications on, but notify-send is not on PATH")

    def send(self, payload: dict) -> bool:
        tag = str(payload.get("tag", ""))
        if not self.available or not tag.startswith("block:"):
            return False
        self.start(lambda: self.notify(tag.removeprefix("block:"), payload))
        return True

    def close(self) -> None:
        pass  # a notification still on screen outlives the daemon; its wait thread does not

    def notify(self, pane_id: str, payload: dict) -> None:
        try:
            clicked = subprocess.run(
                ["notify-send", "--app-name=tmux-rc", f"--icon={ICON}", "--wait",
                 "--action=default=Show", "--", payload.get("title") or pane_id,
                 payload.get("body") or ""],
                capture_output=True, text=True, timeout=WAIT_SECONDS, check=False,
            ).stdout.strip() == "default"
            if clicked and not show_pane(pane_id):
                logger.info("desktop notification for %s clicked; no Ghostty tab shows it",
                            pane_id)
        except subprocess.TimeoutExpired:
            pass
        except (OSError, ValueError, subprocess.SubprocessError):
            logger.warning("desktop notification for %s failed", pane_id, exc_info=True)
