"""Desktop notifications, through notify-send, on the machine the daemon runs on.

A sender with PushSender's shape (send/close), so PushManager hands it the very payloads
it pushes to phones: a pane blocked on the user reaches the desktop under the same settle,
once-per-turn and rate rules, for every agent the watcher reads. Only those blocks
(`block:<pane>` tags) are its business; a chat card or a landed page is the app's.

It notifies even when the pane is on screen. tmux cannot say which client the user is
looking at: with one terminal tab per client, every client reports itself focused (with
`focus-events` off, and with it on for clients attached before), so "in front" guesses
wrong exactly when the user has switched tabs, the case a notification is for. A banner
too many is cheaper than a block missed. For the same reason a click does nothing but
dismiss: switching "the" client to the pane would change some other tab's view.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

ICON = Path(__file__).resolve().parent.parent / "web" / "icon.svg"


class DesktopSender:
    def __init__(self):
        self.available = shutil.which("notify-send") is not None
        if not self.available:
            logger.warning("desktop notifications on, but notify-send is not on PATH")

    def send(self, payload: dict) -> bool:
        tag = str(payload.get("tag", ""))
        if not self.available or not tag.startswith("block:"):
            return False
        try:
            # notify-send returns once the notification is handed to the desktop's
            # notification server, so the watcher's push thread is held for milliseconds.
            subprocess.run(
                ["notify-send", "--app-name=tmux-rc", f"--icon={ICON}", "--",
                 payload.get("title") or tag.removeprefix("block:"), payload.get("body") or ""],
                capture_output=True, timeout=5, check=True,
            )
        except (OSError, subprocess.SubprocessError):
            logger.warning("desktop notification failed", exc_info=True)
            return False
        return True

    def close(self) -> None:
        pass
