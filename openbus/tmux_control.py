"""One long-lived `tmux -C` client that runs the daemon's tmux reads, so a tick over 200+
panes no longer forks a tmux client for every capture, listing and look.

Why: a forked `tmux` pays an exec, a client handshake and a teardown on every call. On a
228-pane fleet one round of captures cost about 4.7 ms of CPU each across the daemon, the
child and the tmux server, against 0.5 ms over this pipe; at 10 to 30 calls a second that
was most of the daemon's child CPU and much of the server's.

What stays the same: only commands that read (READS) and either name their target or ask a
server-wide question go this way, so the client's own session never stands in for the one
tmux calls current. Everything else, and anything while the client is down, forks as before
(tmux._run). TMUXRC_TMUX_CONTROL=0 turns it off.

A control client is an attached client, which kept control mode out before. This one only
ever sits beside a person: it attaches, read-only, without a size, output or the session's
update-environment, to the session of the most recently active real terminal, and leaves as
soon as any terminal detaches or changes session (it comes back beside whoever is left).
So it never makes a session look attached that no person is on: a plain `tmux attach`,
exit-unattached and destroy-unattached behave as without it. With no terminal attached
anywhere it does not connect, and reads fork. Where the daemon asks whether a person is
attached (list_panes, fit) it discounts this client by name (own()).

Rejected: reading %output to skip silent panes (needs a terminal emulator to be worth it,
and covers only the attached session); speaking tmux's private client protocol on the
socket (no attach at all, but its messages change between releases)."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque

READS = frozenset({"capture-pane", "display-message", "list-panes", "list-windows",
                   "list-sessions", "show-options", "show-environment", "has-session"})
_SERVER_WIDE = frozenset({"#{pid}", "#{version}", "#{socket_path}"})  # the same from any client
_PEOPLE = "#{client_control_mode} #{client_activity} #{session_id}"
RETRY_SECONDS = 5.0  # after a client that would not start, or had to leave, fork until then


def _commands(args: list[str]) -> list[list[str]]:
    out: list[list[str]] = [[]]
    for arg in args:
        if arg == ";":
            out.append([])
        else:
            out[-1].append(arg)
    return out


def eligible(args: list[str]) -> bool:
    """A read whose answer cannot depend on which client asks."""
    if any("\n" in a or "\r" in a for a in args):  # a newline would end the command line
        return False
    for cmd in _commands(args):
        name = cmd[0] if cmd else ""
        if name not in READS or "-c" in cmd:  # -c names a client
            return False
        if name in ("display-message", "capture-pane") and "-p" not in cmd:
            return False  # a status-line message, a buffer: not reads
        if "-t" in cmd or "-a" in cmd or name == "list-sessions":
            continue
        if name in ("show-options", "show-environment") and "-g" in cmd:
            continue
        if name == "display-message" and (cmd[-1] in _SERVER_WIDE or ("#" not in cmd[-1]
                                          and not cmd[-1].startswith("-"))):
            continue  # the same from any client: the server's, or no format at all
        return False
    return True


def _text(lines: list[bytes]) -> str:
    """As subprocess's text mode reads a forked tmux: universal newlines."""
    return b"".join(lines).decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _quote(arg: str) -> str:
    return arg if arg == ";" else "'" + arg.replace("'", "'\\''") + "'"


class _Call:
    """One command line and its marker: a line answers in one block per command, fewer when
    one fails (tmux skips the rest of the line), so the marker's block says where it ends."""

    __slots__ = ("cut", "done", "error", "gone", "marker", "out")

    def __init__(self) -> None:
        self.marker = os.urandom(8).hex().encode()
        self.out: list[bytes] = []
        self.error = b""
        self.cut = self.gone = False  # framing went wrong; the client went away
        self.done = threading.Event()


class Client:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._pending: deque[_Call] = deque()
        self._socket: str | None = None
        self._retry = 0.0
        self.name = ""  # tmux's name for this client, while one is attached
        self.session = ""  # the session it is attached to

    def run(self, args: list[str], timeout: float = 10.0) -> str | None:
        """The command's stdout, as a forked tmux prints it; None when it must fork."""
        if os.environ.get("TMUXRC_TMUX_CONTROL") == "0" or not eligible(args):
            return None
        call = _Call()
        line = f"{' '.join(map(_quote, args))}\ndisplay-message -p {call.marker.decode()}\n"
        with self._lock:
            if not (proc := self._attached()):
                return None
            self._pending.append(call)
            try:  # never blocks: a server that stops reading is a client to drop
                data = line.encode()
                while data:
                    data = data[os.write(proc.stdin.fileno(), data):]
            except OSError:
                self._drop(proc)
                return None
        if not call.done.wait(timeout):
            with self._lock:
                self._drop(proc)  # where the stream stands is unknown now
            raise subprocess.CalledProcessError(124, ["tmux", *args])
        if call.gone or call.cut:
            return None
        if call.error:
            raise subprocess.CalledProcessError(1, ["tmux", *args], _text(call.out),
                                                _text([call.error]))
        return _text(call.out)

    def own(self) -> tuple[str, str]:
        """(client name, session) of the attached client, ("", "") with none."""
        with self._lock:
            alive = self._proc is not None and self._proc.poll() is None
            return (self.name, self.session) if alive else ("", "")

    def _attached(self) -> subprocess.Popen | None:
        sock = os.environ.get("TMUXRC_TMUX_SOCKET")
        if self._proc is not None and (self._proc.poll() is not None or sock != self._socket):
            self._drop(self._proc)
        if self._proc is None and time.monotonic() >= self._retry:
            self._start(sock)
            self._retry = time.monotonic() + RETRY_SECONDS
        return self._proc

    def _start(self, sock: str | None) -> None:
        base = ["tmux", "-N", *(["-L", sock] if sock else [])]  # -N: never start a server
        try:  # the most recently active real terminal's session, if any
            clients = subprocess.run([*base, "list-clients", "-F", _PEOPLE], capture_output=True,
                                     text=True, timeout=10, check=False)
            people = sorted(row.split(" ")[1:] for row in clients.stdout.splitlines()
                            if row.startswith("0 ") and row.count(" ") == 2)
            if not people:
                return
            proc = subprocess.Popen(
                [*base, "-C", "attach-session", "-E", "-f", "no-output,ignore-size,read-only",
                 "-t", people[-1][1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return
        os.set_blocking(proc.stdin.fileno(), False)
        self._proc, self._socket, self._pending = proc, sock, deque()
        self.name, self.session = f"client-{proc.pid}", ""
        threading.Thread(target=self._read, args=(proc, self._pending), daemon=True,
                         name="tmux-control").start()

    def _drop(self, proc: subprocess.Popen) -> None:
        if proc is self._proc:
            self._proc, self.name, self.session = None, "", ""
        proc.kill()  # its reader then fails whatever is still pending

    def _read(self, proc: subprocess.Popen, pending: deque[_Call]) -> None:
        begin, lines = b"", []
        for raw in proc.stdout:
            line = raw.rstrip(b"\n")
            if begin:
                if line not in (b"%end " + begin, b"%error " + begin):
                    lines.append(raw)
                    continue
                mine, begin = begin.endswith(b" 1"), b""
                if not (mine and pending):  # the attach's own reply
                    continue
                call = pending[0]
                if lines == [call.marker + b"\n"]:
                    pending.popleft()
                    call.done.set()
                elif line.startswith(b"%error"):
                    call.error = call.error or b"".join(lines).rstrip() or b"error"
                else:
                    call.out += lines
            elif line.startswith(b"%begin "):
                begin, lines = line[7:], []
            elif line.startswith((b"%end ", b"%error ")) or not line.startswith(b"%"):
                if pending:  # pane text that read as a reply's end cut the reply short
                    pending[0].cut = True
            elif line.startswith(b"%session-changed "):  # attached: "$id name"
                self.session = line.split(b" ", 2)[2].decode(errors="replace")
            elif line.startswith(b"%session-renamed "):
                self.session = line.split(b" ", 1)[1].decode(errors="replace")
            elif line.startswith((b"%client-detached ", b"%client-session-changed ")) and (
                    not line.split(b" ")[1].startswith(b"client-")):  # a terminal, not a pipe
                proc.kill()  # a person left or moved: come back beside whoever is left
        proc.wait()
        with self._lock:  # no call joins this queue after it is emptied
            if proc is self._proc:
                self._drop(proc)
                self._retry = time.monotonic() + RETRY_SECONDS
        while pending:
            call = pending.popleft()
            call.gone = True  # fork it
            call.done.set()


client = Client()
