"""Sessions pinned to the top of the list (docs/design/sidebar.md, "Pinned sessions"), kept by
the daemon so every device shows the same ones. Not the scratch pages pinned to the app's
menu, which are scratch.pin, /api/pins and pins.json."""
from __future__ import annotations

import threading
import time
from math import inf
from pathlib import Path

from . import accounts, scratch
from .history import pane_key


def store() -> Path:
    return accounts.store_path().with_name("session_pins.json")


def _load() -> list[dict]:
    def sound(p: object) -> bool:  # a damaged one must not fail every tick of the watcher
        return (isinstance(p, dict) and {"pane", "session", "at"} <= p.keys()
                and isinstance(p["pane"], str) and isinstance(p["session"], str | None)
                and isinstance(p["at"], float) and 0 < p["at"] < inf)
    return [p for p in scratch.load(store(), []) if sound(p)]


class SessionPins:
    """Each pin is `pane`, the pane_key it is on or was last; `session`, the latest agent
    session seen there, if any; and `at`, when it was made: its order, and its name to the app.
    An open pane has one at most."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shown: dict[tuple, float] = {}  # (pane id, birth) -> at
        self._gone: dict[str, float] = {}  # pane_key of a pin's closed pane -> when first missed

    def at(self, card: dict) -> float | None:
        """When the card's pane was pinned, None if it is not."""
        return self._shown.get((card.get("pane_id"), card.get("birth")))

    def pin(self, uid: str, card: dict, session: str | None) -> None:
        """Pin the pane on `card`, holding `session` if that can be told."""
        with self._lock:
            saved = _load()
            if self.at(card) or any(p["pane"] == uid for p in saved):
                return
            now = time.time()
            scratch.save(store(), [*saved, {"pane": uid, "session": session, "at": now}])
            self._shown = {**self._shown, (card["pane_id"], card["birth"]): now}

    def unpin(self, at: float) -> None:
        """Drop the pin made `at`, wherever it is now."""
        with self._lock:
            scratch.save(store(), [p for p in _load() if p["at"] != at])
            self._shown = {k: v for k, v in self._shown.items() if v != at}

    def resolve(self, server: str, panes: list, sessions: dict[str, str],
                sampled: float) -> bool:
        """Keep each pin on its pane while that is open, noting the latest session there.
        `sessions` is the one each pane_key held at `sampled` (restore.Recorder), on the tmux
        server it was then, which may be gone; a sample older than the pin says nothing of it.
        Once the pane closes the pin waits for that session, and takes the pane it comes back
        in, unless that has a pin already, by a sample taken since it closed (an older one may
        have seen that session in a pane that has moved on). True when a pin's pane has closed
        since the last call, so that sample is taken at once."""
        with self._lock:
            saved = _load()
            here = {pane_key(server, p.id, p.pid): (p.id, p.pid) for p in panes}
            homes = {session: uid for uid, session in sessions.items() if uid in here}
            now, before = time.time(), self._gone
            self._gone = {p["pane"]: before.get(p["pane"], now) for p in saved
                          if p["pane"] not in here}
            taken, pins = {p["pane"] for p in saved} & here.keys(), []
            for pin in saved:
                uid, session = pin["pane"], pin["session"]
                # A sample older than the pin says nothing of it: not its session, nor its home.
                if sampled >= pin["at"]:  # a pane closed since the sample, too
                    session = sessions.get(uid, session)
                    if (uid not in here and sampled >= self._gone[uid]
                            and (home := homes.get(session))):
                        if home in taken:
                            continue
                        taken.add(uid := home)
                pins.append({**pin, "pane": uid, "session": session})
            if pins != saved:
                try:
                    scratch.save(store(), pins)
                except OSError:  # tried again next tick, shown as the file still has them
                    pins = [p for p in saved if p["pane"] in here]
            self._shown = {here[p["pane"]]: p["at"] for p in pins if p["pane"] in here}
            return not self._gone.keys() <= before.keys()
