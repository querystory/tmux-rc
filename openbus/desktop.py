"""Desktop notifications, through notify-send, on the machine the daemon runs on.

A sender with PushSender's shape (send/close), so PushManager hands it the very payloads
it pushes to phones: a pane blocked on the user reaches the desktop under the same settle,
once-per-turn and rate rules, for every agent the watcher reads. Only those blocks
(`block:<pane>` tags) are its business; a chat card or a landed page is the app's.

A block is skipped when its pane is already in front of the user: the active pane of the
most recently used focused tmux client. Without tmux's `focus-events` every client counts
as focused, so that is the most recently used client of all. A skipped block counts as
delivered: the user saw the question, so it must not pop up later when they look away.

Clicking the notification switches the most recently used client to the pane. It cannot
raise the terminal window itself; Wayland gives that to the compositor alone.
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
_CLIENT_FORMAT = "#{client_activity}\t#{client_flags}\t#{client_name}\t#{pane_id}"


def _background(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="tmux-rc-desktop", daemon=True).start()


def _clients() -> list[tuple[int, bool, str, str]]:
    """(last activity, focused, client name, active pane) for each attached client,
    most recently used first."""
    clients = []
    for row in tmux.run("list-clients", "-F", _CLIENT_FORMAT).splitlines():
        activity, flags, name, pane = row.split("\t")
        clients.append((int(activity), "focused" in flags.split(","), name, pane))
    return sorted(clients, reverse=True)


class DesktopSender:
    def __init__(self, start: Callable[[Callable[[], None]], None] = _background):
        self.start = start
        self.available = shutil.which("notify-send") is not None
        if not self.available:
            logger.warning("desktop notifications on, but notify-send is not on PATH")

    def send(self, payload: dict) -> bool:
        pane_id = str(payload.get("tag", "")).removeprefix("block:")
        if not self.available or pane_id == payload.get("tag"):
            return False
        self.start(lambda: self.show(pane_id, payload))
        return True

    def close(self) -> None:
        pass  # a notification still on screen outlives the daemon; its wait thread does not

    def show(self, pane_id: str, payload: dict) -> None:
        try:
            focused = [client for client in _clients() if client[1]]
            if focused and focused[0][3] == pane_id:
                return
            clicked = subprocess.run(
                ["notify-send", "--app-name=tmux-rc", f"--icon={ICON}", "--wait",
                 "--action=default=Open", "--", payload.get("title") or pane_id,
                 payload.get("body") or ""],
                capture_output=True, text=True, timeout=WAIT_SECONDS, check=False,
            ).stdout.strip() == "default"
            if clicked and (clients := _clients()):
                tmux.run("switch-client", "-c", clients[0][2], "-t", pane_id)
                tmux.select_pane(pane_id)
        except subprocess.TimeoutExpired:
            pass
        except (OSError, ValueError, subprocess.CalledProcessError):
            logger.warning("desktop notification for %s failed", pane_id, exc_info=True)
