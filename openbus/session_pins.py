"""Sessions pinned to the top of the list (docs/design/sidebar.md, "Pinned sessions"), kept by
the daemon so every device shows the same ones. Not the scratch pages pinned to the app's
menu, which are scratch.pin, /api/pins and pins.json."""
from __future__ import annotations

import threading
import time
from contextlib import suppress
from pathlib import Path

from . import accounts, scratch
from .history import pane_key


def store() -> Path:
    return accounts.store_path().with_name("session_pins.json")


def _load() -> list[dict]:
    return [p for p in scratch.load(store(), [])
            if isinstance(p, dict) and {"pane", "session", "agent", "at"} <= p.keys()]


class SessionPins:
    """Each pin is `pane`, the pane_key it was last seen in; `session`, the agent session it
    belongs to once known; `agent`, whether it waits for one (a shell's pin stays the pane's,
    whatever is run in it later); and `at`, when, its order."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shown: dict[tuple, float] = {}  # (pane id, birth) -> at

    def at(self, card: dict) -> float | None:
        """When the card's pane was pinned, None if it is not."""
        return self._shown.get((card.get("pane_id"), card.get("birth")))

    def set(self, uid: str, card: dict, on: bool) -> None:
        """Pin or unpin the pane on `card`. Its session is left for the next sample
        (resolve): the last one can be a minute old, from before a /clear."""
        with self._lock:
            if on and self.at(card):
                return
            now = time.time()
            pins = [p for p in _load() if p["pane"] != uid]
            if on:
                pins.append({"pane": uid, "session": None, "at": now,
                             "agent": card.get("tool") != "shell"})
            scratch.save(store(), pins)
            key = card["pane_id"], card["birth"]
            shown = {k: at for k, at in self._shown.items() if k != key}
            self._shown = {**shown, key: now} if on else shown

    def resolve(self, server: str, panes: list, sessions: dict[tuple, str],
                sampled: float) -> None:
        """Find each pin's pane among the open ones. `sessions` is the agent session each
        (pane id, birth) held at `sampled` (restore.Recorder); one absent from it is not
        known to hold any. A pin follows its session to whichever pane holds it; with the
        session in none, it stays on its pane until that is seen holding another. Closed,
        it is kept, for the session's return."""
        with self._lock:
            pins = _load()
            before = [dict(p) for p in pins]
            here = {pane_key(server, p.id, p.pid): (p.id, p.pid) for p in panes}
            homes = {sessions[key]: uid for uid, key in here.items() if key in sessions}
            shown: dict[tuple, float] = {}
            for pin in pins:
                held = sessions.get(here.get(pin["pane"]))
                if pin["agent"] and not pin["session"] and sampled >= pin["at"]:
                    pin["session"] = held
                if pin["session"] and held != pin["session"]:
                    pin["pane"] = homes.get(pin["session"]) or (None if held else pin["pane"])
                if key := here.get(pin["pane"]):
                    shown.setdefault(key, pin["at"])
            self._shown = shown
            if pins != before:
                with suppress(OSError):  # tried again next tick: the file is unchanged
                    scratch.save(store(), pins)
