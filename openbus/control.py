"""Which panes printed, and when focus moved, as tmux reports them
(docs/design/control-mode-reads.md).

One control-mode client (`tmux -C`) per watched session. tmux sends each a `%output` line
whenever a pane in its session prints, and every client a line whenever focus moves
anywhere. The watcher then captures only the panes that printed and follows focus without
polling. A session without a live client is simply not covered: the watcher falls back to
tmux's activity clock for its panes, as it does with no control mode at all.
"""

import logging
import subprocess
import threading
import time
from collections.abc import Callable

from . import tmux

logger = logging.getLogger(__name__)

# A client that exits before it starts reporting (an old tmux without `-f`, a session gone
# meanwhile) is not retried on every tick.
RETRY_SECONDS = 60.0
ATTACH_SECONDS = 2.0  # the longest one attach holds up the next
# Focus moved: the active pane of a window, a session's current window, or the session a
# terminal shows, or a terminal left.
_FOCUS = (b"%window-pane-changed ", b"%session-window-changed ", b"%client-session-changed ",
          b"%client-detached ")


class _Client:
    def __init__(self, session: str) -> None:
        self.proc = tmux.control_client(session)
        self.live: float | None = None  # when it started reporting; None once it stops
        self.reported = False  # it ever did
        self.settled = threading.Event()  # attached, or ended trying


class Control:
    def __init__(self, on_focus: Callable[[], None]) -> None:
        self._clients: dict[str, _Client] = {}
        self._retry: dict[str, float] = {}  # session -> when a failed attach may be retried
        self._printed: dict[str, float] = {}  # pane id -> wall time of its latest output
        self._focus = threading.Event()
        self._on_focus = on_focus
        self._closed = False
        self._lock = threading.Lock()  # watch and close take turns: none attaches once closed
        threading.Thread(target=self._follow_focus, daemon=True, name="control-focus").start()

    @property
    def live(self) -> bool:
        """Some client reports focus moves (each reports them for every session)."""
        return any(c.live for c in list(self._clients.values()))

    def watch(self, panes: list[tmux.Pane]) -> None:
        """Keep one client on each session `panes` are filed under, and none on any other.

        tmux counts an attach as use of the session, and with no terminal attached its idea
        of the focused pane is the most recently used session's, so new clients attach least
        recently used first and tmux's own pick last (session activity has whole-second
        resolution): the order tmux had stays the order it has. While that pick has no card
        (another member of its group has, or one pane is watched) nothing attaches, since
        that would put a session ahead of it. Nor to a session with destroy-unattached:
        our client leaving would be its last client leaving, and tmux would kill it."""
        sessions = list(dict.fromkeys(p.session for p in panes))
        with self._lock:  # brief: close() never waits on tmux
            if self._closed:  # a tick still running as the watcher stops
                return
            wanted = self._prune(sessions, {p.id for p in panes})
        if not wanted:
            return
        fmt = "#{session_activity}\t#{destroy-unattached}\t#{session_name}"
        try:
            *rows, picked = tmux.run("list-sessions", "-F", fmt, ";",
                                     "display-message", "-p", "#{session_name}").split("\n")
        except subprocess.CalledProcessError:
            return
        used = {name: int(at) for at, _, name in (r.split("\t", 2) for r in rows)}
        kept = {name for _, kill, name in (r.split("\t", 2) for r in rows) if kill in ("0", "off")}
        later = time.time() + RETRY_SECONDS
        if picked not in sessions or picked not in kept:
            self._retry.update(dict.fromkeys(wanted, later))
            return
        for name in sorted(wanted, key=lambda n: (n == picked, used.get(n, 0))):
            if name not in kept:
                self._retry[name] = later  # until it changes, or the session goes
                continue
            try:
                c = _Client(name)
            except OSError:
                logger.warning("could not start a tmux control client", exc_info=True)
                return
            with self._lock:
                if self._closed:
                    self._detach(c)
                    return
                self._clients[name] = c
            threading.Thread(target=self._read, args=(c,), daemon=True, name="control").start()
            c.settled.wait(ATTACH_SECONDS)  # two attaching at once land in either order

    def _prune(self, sessions: list[str], alive: set[str]) -> list[str]:
        """Let go of clients on sessions gone or ended, forget panes gone; the sessions still
        to attach."""
        for gone in [p for p in list(self._printed) if p not in alive]:
            self._printed.pop(gone, None)
        self._retry = {n: at for n, at in self._retry.items() if n in sessions}
        now = time.time()
        for name in [n for n in self._clients if n not in sessions]:
            self._detach(self._clients.pop(name))
        for name, c in list(self._clients.items()):
            if c.proc.poll() is not None:  # it ended: try again, or later if it never reported
                del self._clients[name]
                if not c.reported:
                    self._retry[name] = now + RETRY_SECONDS
        return [n for n in sessions if n not in self._clients and self._retry.get(n, 0) <= now]

    def silent_since(self, session: str, pane_id: str, at: float) -> bool | None:
        """Whether `pane_id` has printed nothing since `at` (wall time), or None when no client
        has been watching its session since then, so only tmux's activity clock can tell."""
        c = self._clients.get(session)
        if c is None or not c.live or c.live > at:
            return None
        return self._printed.get(pane_id, 0.0) < at

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for c in self._clients.values():
                self._detach(c)
            self._clients.clear()
        self._focus.set()

    def _read(self, c: _Client) -> None:
        """One client's notifications, until it exits. Its output lines carry the pane's
        bytes, octal-escaped, after the id; only the id is read."""
        for line in c.proc.stdout:
            if line.startswith(b"%output "):
                self._printed[line.split(b" ", 2)[1].decode()] = time.time()
            elif line.startswith(_FOCUS):
                self._focus.set()
            elif line.startswith(b"%session-changed "):  # attached: what follows is reported
                c.live, c.reported = time.time(), True
                c.settled.set()
        c.live = None
        c.settled.set()
        c.proc.wait()

    def _follow_focus(self) -> None:
        """Run on_focus once per burst: every client reports the same move."""
        while True:
            self._focus.wait()
            self._focus.clear()
            if self._closed:
                return
            try:
                self._on_focus()
            except Exception:  # a bad check must not end focus following
                logger.debug("focus check failed", exc_info=True)

    @staticmethod
    def _detach(c: _Client) -> None:
        """Closing its stdin detaches a control client; it then exits by itself."""
        try:
            c.proc.stdin.close()
        except OSError:
            pass
