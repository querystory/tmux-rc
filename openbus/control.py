"""Which panes printed, and when focus moved, as tmux reports them
(docs/design/control-mode-reads.md).

One control-mode client (`tmux -C`) per watched session. tmux sends each a `%output` line
whenever a pane in its session prints, and every client a line whenever focus moves
anywhere. The watcher then captures only the panes that printed and follows focus without
polling. A session without a live client is simply not covered: the watcher falls back to
tmux's activity clock for its panes, as it does with no control mode at all.
"""

import logging
import os
import subprocess
import threading
import time
from collections.abc import Callable
from select import POLLIN, poll

from . import tmux

logger = logging.getLogger(__name__)

# A client that fails to attach (an old tmux without `-f`, a session gone meanwhile) is not
# retried on every tick.
RETRY_SECONDS = 60.0
ATTACH_SECONDS = 2.0  # the longest one attach holds up the next
# Focus moved: the active pane of a window, a session's current window, or the session a
# terminal shows, or a terminal left.
_FOCUS = (b"%window-pane-changed ", b"%session-window-changed ", b"%client-session-changed ",
          b"%client-detached ")


def _harmless(destroy_unattached: str, detach_on_destroy: str, exit_unattached: str) -> bool:
    """Our client leaving changes nothing (flag options read 0/1, newer choices off/on)."""
    return (destroy_unattached in ("off", "0") and detach_on_destroy in ("on", "1")
            and exit_unattached in ("off", "0"))


def _pending(f, timeout_ms: int | None = None) -> bool:
    """Whether `f` has something to read (or has ended), waiting up to `timeout_ms`.
    poll, not select: select fails on a descriptor past 1023."""
    p = poll()
    p.register(f, POLLIN)
    return bool(p.poll(timeout_ms))


class _Client:
    def __init__(self, session_id: str) -> None:
        self.proc = tmux.control_client(session_id)
        self.live: float | None = None  # when it started reporting; None once it stops
        self.rest = b""  # a line read in part
        self.settled = threading.Event()  # attached, or ended trying


class Control:
    def __init__(self, on_focus: Callable[[], None]) -> None:
        self._clients: dict[str, _Client] = {}  # session id -> its client
        self._ids: dict[str, str] = {}  # session name -> id, as last listed
        self._until = 0.0  # after a failed attach: when to try again
        self._printed: dict[str, float] = {}  # pane id -> wall time of its latest output
        # Held while a client's read is handled: none half-heard, and a pane that several
        # clients report (grouped sessions) never goes back to an earlier time.
        self._reading = threading.Lock()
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
        """Keep one client on every session while there are `panes` to read, or on none;
        forget printed panes not among them.

        None while leaving would change anything: with destroy-unattached a session would
        die with our client, its last; with detach-on-destroy other than on tmux would move
        our client into another session when its own ends; with exit-unattached the server
        would wait for us to exit. Watching only some would reorder the sessions tmux picks
        from: it counts an attach as use, and with no terminal attached its focused pane is
        the most recently used session's. So clients attach least recently used first and
        tmux's own pick last (session activity has whole-second resolution), and any that
        fails to attach lets all go for RETRY_SECONDS."""
        if not panes:  # nothing to read, whatever tmux would answer now
            self._release()
            return
        fmt = ("#{session_activity}\t#{destroy-unattached} #{detach-on-destroy} "
               "#{exit-unattached}\t#{session_id}\t#{session_name}")
        try:
            *rows, picked = tmux.run("list-sessions", "-F", fmt, ";",
                                     "display-message", "-p", "#{session_id}").split("\n")
        except subprocess.CalledProcessError:
            return
        listed = [r.split("\t", 3) for r in rows]
        used = {sid: int(at) for at, _, sid, _ in listed}
        ok = time.time() >= self._until and all(
            _harmless(*ends.split()) for _, ends, _, _ in listed)
        alive = {p.id for p in panes}
        with self._lock:  # brief: close() never waits on tmux
            if self._closed:  # a tick still running as the watcher stops
                return
            self._ids = {name: sid for _, _, sid, name in listed}
            for gone in [p for p in list(self._printed) if p not in alive]:
                self._printed.pop(gone, None)
            had = {sid: i for i, sid in enumerate(self._clients)}  # in the order they attached
            lost = any(c.proc.poll() is not None for sid, c in self._clients.items() if sid in used)
            for sid in list(self._clients):  # one lost: all again, in their order
                if not ok or lost or sid not in used:
                    self._detach(self._clients.pop(sid))
            wanted = [sid for sid in used if ok and sid not in self._clients]
            if wanted and picked in self._clients:  # attached after them, it stays tmux's pick
                wanted.append(picked)
        for sid in sorted(wanted, key=lambda s: (s == picked, used[s], had.get(s, len(had)))):
            if not self._attach(sid):
                self._until = time.time() + RETRY_SECONDS
                self._release()  # first, so the retry has what the batch held
                if picked in used:  # put tmux's pick back in front (once more, if it was it)
                    self._attach(picked)
                self._release()
                return

    def _attach(self, sid: str) -> bool:
        """Attach a client to `sid` and wait for it: two attaching at once land in either
        order. Whether it is reporting."""
        with self._lock:  # never one started after close()
            if self._closed:
                return False
            if old := self._clients.pop(sid, None):  # its replacement goes last, as attached
                self._detach(old)
            try:
                c = self._clients[sid] = _Client(sid)
            except OSError:
                logger.warning("could not start a tmux control client", exc_info=True)
                return False
        threading.Thread(target=self._read, args=(c,), daemon=True, name="control").start()
        return c.settled.wait(ATTACH_SECONDS) and bool(c.live)

    def _release(self) -> None:
        with self._lock:
            for c in self._clients.values():
                self._detach(c)
            self._clients.clear()

    def silent_since(self, session: str, pane_id: str, at: float) -> bool | None:
        """Whether `pane_id` has printed nothing since `at` (wall time), or None when only
        tmux's activity clock can tell: no client has been watching its session since then,
        or its client has sent output not read yet (a flood backs it up)."""
        c = self._clients.get(self._ids.get(session, ""))
        live = c and c.live
        if not live or live > at:
            return None
        with self._reading:
            if c.rest or _pending(c.proc.stdout, 0):
                return None
        return self._printed.get(pane_id, 0.0) < at

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._release()
        self._focus.set()

    def _read(self, c: _Client) -> None:
        """One client's notifications, until it exits. Its output lines carry the pane's
        bytes, octal-escaped, after the id; only the id is read."""
        while _pending(c.proc.stdout):
            with self._reading:
                if not (chunk := os.read(c.proc.stdout.fileno(), 1 << 16)):
                    break
                *lines, c.rest = (c.rest + chunk).split(b"\n")
                now = time.time()
                for line in lines:
                    if line.startswith(b"%output "):
                        self._printed[line.split(b" ", 2)[1].decode()] = now
                    elif line.startswith(_FOCUS):
                        self._focus.set()
                    elif line.startswith(b"%session-changed "):  # attached: what follows is read
                        c.live = now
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
        """Closing its stdin detaches a control client; it then exits by itself, or is killed
        once ATTACH_SECONDS pass (a hung one, so its reader ends too). The daemon's exit waits
        for that."""
        try:
            c.proc.stdin.close()
        except OSError:
            pass

        def reap() -> None:
            try:
                c.proc.wait(ATTACH_SECONDS)
            except subprocess.TimeoutExpired:
                c.proc.kill()

        threading.Thread(target=reap, name="control-reap").start()
