"""One long-lived `tmux -C` client that runs the daemon's tmux reads, so a tick over 200+
panes no longer forks a tmux client for every capture, listing and look.

Why: a forked `tmux` pays an exec, a client handshake and a teardown on every call. On a
228-pane fleet one round of captures cost about 4.7 ms of CPU each across the daemon, the
child and the tmux server, against 0.5 ms over this pipe; at 10 to 30 calls a second that
was most of the daemon's child CPU and much of the server's.

What stays the same: only commands that read (READS) and either name their target or ask a
server-wide question go this way, so the client's own session never stands in for the one
tmux calls current. Everything else, and anything while the client is down, forks as before
(tmux._run).

Off unless TMUXRC_TMUX_CONTROL=1, because one cost cannot be designed away: tmux has no way
to keep an attached client out of its choice of "current client". A command run outside
tmux that needs a client (switch-client, a status-line message, display-popup) goes to the
most recently active one, and an attached control client counts from the moment it
attaches, so while the terminal beside it sits idle such a command lands on this client
instead. It holds no read-only flag for the same reason: tmux checked that flag on the
chosen client and refused every `send-keys` from the command line.

A control client is an attached client, which kept control mode out before. This one only
ever sits beside a person: it attaches without a size, output or the session's
update-environment, to the session of the most recently active real terminal, and leaves as
soon as any terminal detaches or changes session (it comes back beside whoever is left).
So it never makes a session look attached that no person is on: a plain `tmux attach`,
exit-unattached and destroy-unattached behave as without it. With no terminal attached
anywhere it does not connect, and reads fork; nor beside a session that is not tmux's
current one, or one that exit-unattached or destroy-unattached could end, and it leaves if
either setting turns on. Where the daemon asks whether a person is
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
# Each client: a person's or a pipe's, last active, its session and how that one ends.
_ENDS = "#{exit-unattached} #{destroy-unattached}"  # "0 off" unless the session may end
_PEOPLE = f"#{{client_control_mode}} #{{client_activity}} #{{session_id}} {_ENDS}"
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
        rest = cmd[-1]
        for token in _SERVER_WIDE:
            rest = rest.replace(token, "")
        if name == "display-message" and "#" not in rest and not cmd[-1].startswith("-"):
            continue  # the same from any client: only the server's formats, or none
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


def _forsake(pending: deque[_Call]) -> None:
    while pending:
        call = pending.popleft()
        call.gone = True  # fork it
        call.done.set()


class Client:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._pending: deque[_Call] = deque()
        self._socket: str | None = None
        self._retry = 0.0
        self.name = ""  # tmux's name for this client, while one is attached
        self.session = self._session_id = ""  # the session it is attached to

    def run(self, args: list[str], timeout: float = 10.0) -> str | None:
        """The command's stdout, as a forked tmux prints it; None when it must fork."""
        if os.environ.get("TMUXRC_TMUX_CONTROL") != "1" or not eligible(args):
            return None
        with self._lock:
            if not (proc := self._attached()):
                return None
            call = self._send(proc, args)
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

    def _send(self, proc: subprocess.Popen, args: list[str]) -> _Call:
        call = _Call()
        self._pending.append(call)
        line = f"{' '.join(map(_quote, args))}\ndisplay-message -p {call.marker.decode()}\n"
        try:  # never blocks: a server that stops reading is a client to drop
            data = line.encode()
            while data:
                data = data[os.write(proc.stdin.fileno(), data):]
        except OSError:
            self._drop(proc)
            call.gone = True  # fork it
            call.done.set()
        return call

    def _attached(self) -> subprocess.Popen | None:
        sock = os.environ.get("TMUXRC_TMUX_SOCKET")
        if self._proc is not None and (self._proc.poll() is not None or sock != self._socket):
            self._drop(self._proc)
        if self._proc is None and time.monotonic() >= self._retry:
            try:
                self._start(sock)
            finally:  # counted from the attempt's end, a timed-out one too
                self._retry = time.monotonic() + RETRY_SECONDS
        return self._proc

    def _start(self, sock: str | None) -> None:
        """Attach beside the most recently active real terminal, only where that changes
        nothing tmux decides: its session must already be tmux's current one (the last
        used, which attaching makes it), and neither exit-unattached nor destroy-unattached
        may apply (a daemon that stalls must not keep a server or session alive)."""
        base = ["tmux", "-N", *(["-L", sock] if sock else [])]  # -N: never start a server
        try:
            out = subprocess.run([*base, "list-clients", "-F", _PEOPLE, ";", "display-message",
                                  "-p", "#{session_id}"], capture_output=True, text=True,
                                 timeout=10, check=False).stdout.splitlines()
            clients = [row.split(" ") for row in out[:-1] if row.count(" ") == 4]
            people = sorted(c[1:] for c in clients if c[0] == "0")
            if not people:
                return
            _, session, *ends = people[-1]
            if session != out[-1] or set(ends) - {"0", "off"}:  # booleans print 0
                return
            proc = subprocess.Popen(
                [*base, "-C", "attach-session", "-E", "-f", "no-output,ignore-size",
                 "-t", session], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:  # a wedged server: this read times out too
            raise subprocess.CalledProcessError(124, e.cmd) from e
        except (OSError, subprocess.SubprocessError):
            return
        os.set_blocking(proc.stdin.fileno(), False)
        self._proc, self._socket, self._pending = proc, sock, deque()
        self.name, self.session, self._session_id = f"client-{proc.pid}", "", session
        threading.Thread(target=self._read, args=(proc, self._pending), daemon=True,
                         name="tmux-control").start()
        # The terminal may have left before the attach: from here on its leaving is told, as
        # is either shutdown setting turning on (a subscription).
        check = self._send(proc, ["refresh-client", "-B", f"guard::{_ENDS}", ";",
                                  "list-clients", "-t", session, "-F", "#{client_control_mode}"])
        if not check.done.wait(10):  # it stopped answering: this read times out too
            self._drop(proc)
            raise subprocess.CalledProcessError(124, ["tmux", "list-clients"])
        if check.gone or check.cut or b"0\n" not in check.out:
            self._drop(proc)

    def _drop(self, proc: subprocess.Popen) -> None:
        if proc is self._proc:
            self._proc, self.name, self.session = None, "", ""
            self._retry = time.monotonic() + RETRY_SECONDS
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
            elif line.startswith(b"%session-changed "):  # attached, or moved: "$id name"
                sid, _, name = line[17:].decode(errors="replace").partition(" ")
                if sid != self._session_id:  # moved off the person's session: leave
                    proc.kill()
                self.session = name
            elif line.startswith(b"%session-renamed "):
                self._renamed(line[17:].decode(errors="replace"))
            elif line.startswith(b"%subscription-changed guard ") and set(
                    line.rpartition(b" : ")[2].split()) - {b"0", b"off"}:
                proc.kill()  # the session may now end with its last person: never hold it
            elif line.startswith((b"%client-detached ", b"%client-session-changed ")) and (
                    not line.split(b" ")[1].startswith(b"client-")):  # a terminal, not a pipe
                proc.kill()  # a person left or moved: come back beside whoever is left
        proc.wait()
        _forsake(pending)
        with self._lock:  # no call joins this queue after this
            self._drop(proc)
        _forsake(pending)

    def _renamed(self, said: str) -> None:
        """Its session's new name, from "$id name", or a bare name from an older tmux."""
        sid, _, name = said.partition(" ")
        if not (sid.startswith("$") and name):
            self.session = said
        elif sid == self._session_id:
            self.session = name


client = Client()
