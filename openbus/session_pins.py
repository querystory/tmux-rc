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
from .agent_history import RESUMABLE
from .history import pane_key


def store() -> Path:
    return accounts.store_path().with_name("session_pins.json")


def _load() -> list[dict]:
    def sound(p: object) -> bool:  # a damaged one must not fail every tick of the watcher
        return (isinstance(p, dict) and {"pane", "session", "agent", "at"} <= p.keys()
                and all(isinstance(p[k], str | None) for k in ("pane", "session"))
                and isinstance(p["at"], float) and 0 < p["at"] < inf)
    return [p for p in scratch.load(store(), []) if sound(p)]


class SessionPins:
    """Each pin is `pane`, the pane_key it was last seen in; `session`, the agent session it
    belongs to; `agent`, whether it waits for one, put on an agent with no conversation yet (any
    other pin without a session stays the pane's, whatever is run there later); and `at`, when:
    its order, and its name to the app."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shown: dict[tuple, float] = {}  # (pane id, birth) -> at

    def at(self, card: dict) -> float | None:
        """When the card's pane was pinned, None if it is not."""
        return self._shown.get((card.get("pane_id"), card.get("birth")))

    def pin(self, uid: str, card: dict, session: str | None) -> None:
        """Pin the pane on `card`, or the `session` it holds now if that can be told: not one
        suspended behind the shell on screen. A session has one pin, this one if it had another
        (closed, and resumed here a moment ago)."""
        with self._lock:
            if self.at(card):
                return
            now, agent = time.time(), card.get("tool") in RESUMABLE
            held = session if agent else None
            others = [p for p in _load() if not held or p["session"] != held]
            scratch.save(store(), [*others, {"pane": uid, "session": held, "agent": agent,
                                             "at": now}])
            self._shown = {**self._shown, (card["pane_id"], card["birth"]): now}

    def unpin(self, uid: str, card: dict, at: float) -> None:
        """Drop the pin made `at`, wherever its session is now. While the card still shows that
        one, its pane's own pin goes too (a session resumed in a pinned shell)."""
        with self._lock:
            pane = uid if self.at(card) == at else ""
            scratch.save(store(), [p for p in _load() if p["at"] != at
                                   and (p["session"] or p["pane"] != pane)])
            self._shown = {k: v for k, v in self._shown.items() if v != at}

    def resolve(self, server: str, panes: list, sessions: dict[tuple, str],
                sampled: float) -> None:
        """Find each pin's pane among the open ones. `sessions` is the agent session each
        (pane id, birth) held at `sampled` (restore.Recorder); one absent from it is not
        known to hold any, and a pin made since waits for the next sample. A pin follows its
        session to whichever pane holds it; with the session in none, it stays on its pane
        until that is seen holding another. Closed, it is kept, for the session's return."""
        with self._lock:
            pins = _load()
            before = [dict(p) for p in pins]
            here = {pane_key(server, p.id, p.pid): (p.id, p.pid) for p in panes}
            homes = {sessions[key]: uid for uid, key in here.items() if key in sessions}
            shown: dict[tuple, float] = {}
            for pin in pins:
                held = sessions.get(here.get(pin["pane"]))
                current = sampled >= pin["at"]
                if current and pin["agent"] and not pin["session"]:
                    pin["session"] = held
                if current and pin["session"] and held != pin["session"]:
                    pin["pane"] = homes.get(pin["session"]) or (None if held else pin["pane"])
                if key := here.get(pin["pane"]):
                    shown.setdefault(key, pin["at"])
            self._shown = shown
            if pins != before:
                with suppress(OSError):  # tried again next tick: the file is unchanged
                    scratch.save(store(), pins)
