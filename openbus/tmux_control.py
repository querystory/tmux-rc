"""One long-lived `tmux -C` client that runs the daemon's tmux reads, so a tick over 200+
panes no longer forks a tmux client for every capture, listing and look.

Why: a forked `tmux` pays an exec, a client handshake and a teardown on every call. On a
228-pane fleet one round of captures cost about 4.7 ms of CPU each across the daemon, the
child and the tmux server, against 0.5 ms over this pipe; at 10 to 30 calls a second that
was most of the daemon's child CPU and much of the server's.

What stays the same: only commands that read (READS) and either name their target or ask a
server-wide question go this way, so the client's own session never stands in for the one
tmux calls current. Everything else, and anything while the client is down, forks as before
(tmux._run). It attaches read-only, ignoring its size and pane output, to the session tmux
already counts as current: attaching bumps that session's activity, which must not change
which session is current. Its attachment is not a person's, so list_panes and fit discount
it by name (own()). TMUXRC_TMUX_CONTROL=0 turns it off.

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
RETRY_SECONDS = 5.0  # after a client that would not start, fork until then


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
    __slots__ = ("done", "error", "nonce", "out")

    def __init__(self, nonce: bytes | None):
        self.nonce, self.out, self.error, self.done = nonce, [], b"", threading.Event()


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
        # Several commands answer in several blocks, fewer if one fails: a marker after
        # them says where this call's answer ends.
        nonce = os.urandom(8).hex().encode() if ";" in args else None
        call = _Call(nonce)
        line = " ".join(map(_quote, args)) + "\n"
        if nonce:
            line += f"display-message -p {nonce.decode()}\n"
        with self._lock:
            if not (proc := self._attached()):
                return None
            self._pending.append(call)
            try:
                proc.stdin.write(line.encode())
                proc.stdin.flush()
            except OSError:
                self._drop(proc)
                return None
        if not call.done.wait(timeout):
            with self._lock:
                self._drop(proc)  # where the stream stands is unknown now
            raise subprocess.CalledProcessError(124, ["tmux", *args])
        if call.error is None:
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
            self._retry = time.monotonic() + RETRY_SECONDS
            self._start(sock)
        return self._proc

    def _start(self, sock: str | None) -> None:
        base = ["tmux", *(["-L", sock] if sock else [])]
        try:  # tmux's current session: attaching anywhere else would make that one current
            current = subprocess.run([*base, "display-message", "-p", "#{session_id}"],
                                     capture_output=True, text=True, timeout=10,
                                     check=False).stdout.strip()
            if not current:
                return
            proc = subprocess.Popen(
                [*base, "-C", "attach-session", "-f", "no-output,ignore-size,read-only",
                 "-t", current], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return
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
            if not begin:
                if line.startswith(b"%begin "):
                    begin, lines = line[7:], []
                elif line.startswith(b"%session-changed "):  # attached, or moved on
                    self.session = line.split(b" ", 2)[2].decode(errors="replace")
                continue
            if line not in (b"%end " + begin, b"%error " + begin):
                lines.append(raw)
                continue
            mine, error, begin = begin.endswith(b" 1"), line.startswith(b"%error"), b""
            if not mine or not pending:  # the attach itself, say
                continue
            call = pending[0]
            if call.nonce is None or lines == [call.nonce + b"\n"]:
                pending.popleft()
                if call.nonce is None:
                    call.out = lines
                    call.error = (b"".join(lines).rstrip() or b"error") if error else b""
                call.done.set()
            elif error:  # a failed command ends its line: the marker still answers
                call.error = call.error or b"".join(lines).rstrip() or b"error"
            else:
                call.out += lines
        proc.wait()
        with self._lock:  # no call joins this queue after it is emptied
            if proc is self._proc:
                self._drop(proc)
        while pending:
            call = pending.popleft()
            call.error = None  # gone: fork
            call.done.set()


client = Client()
