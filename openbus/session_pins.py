"""Sessions pinned to the top of the list (docs/design/sidebar.md, "Pinned sessions"), kept by
the daemon so every device shows the same ones. Not the scratch pages pinned to the app's
menu, which are scratch.pin, /api/pins and pins.json."""
from __future__ import annotations

import threading
import time
from contextlib import suppress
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

    def at(self, card: dict) -> float | None:
        """When the card's pane was pinned, None if it is not."""
        return self._shown.get((card.get("pane_id"), card.get("birth")))

    def pin(self, uid: str, card: dict, session: str | None) -> None:
        """Pin the pane on `card`, holding `session` if that can be told: not one suspended
        behind the shell on screen."""
        with self._lock:
            if self.at(card):
                return
            now = time.time()
            scratch.save(store(), [*_load(), {
                "pane": uid, "session": None if card.get("tool") == "shell" else session,
                "at": now}])
            self._shown = {**self._shown, (card["pane_id"], card["birth"]): now}

    def unpin(self, at: float) -> None:
        """Drop the pin made `at`, wherever it is now."""
        with self._lock:
            scratch.save(store(), [p for p in _load() if p["at"] != at])
            self._shown = {k: v for k, v in self._shown.items() if v != at}

    def resolve(self, server: str, panes: list, sessions: dict[tuple, str],
                sampled: float) -> None:
        """Keep each pin on its pane while that is open, noting the latest session there.
        `sessions` is the one each (pane id, birth) held at `sampled` (restore.Recorder); a
        sample older than the pin says nothing of it. Once the pane closes the pin waits for
        that session, and takes the pane it comes back in, unless that has a pin already."""
        with self._lock:
            saved = _load()
            here = {pane_key(server, p.id, p.pid): (p.id, p.pid) for p in panes}
            homes = {sessions[key]: uid for uid, key in here.items() if key in sessions}
            taken, pins = {p["pane"] for p in saved} & here.keys(), []
            for pin in saved:
                uid, session = pin["pane"], pin["session"]
                if uid in here:
                    if sampled >= pin["at"]:
                        session = sessions.get(here[uid], session)
                elif home := homes.get(session):
                    if home in taken:
                        continue
                    taken.add(uid := home)
                pins.append({**pin, "pane": uid, "session": session})
            self._shown = {here[p["pane"]]: p["at"] for p in pins if p["pane"] in here}
            if pins != saved:
                with suppress(OSError):  # tried again next tick: the file is unchanged
                    scratch.save(store(), pins)
