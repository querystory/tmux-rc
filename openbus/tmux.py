"""Thin wrappers over the tmux CLI.

We observe panes with `capture-pane` (non-disruptive, works from an unrelated
process) and inject input with `send-keys`. Nothing here holds a pty, so a human can
stay attached at the same time. The one attach is `control_client`, a watcher that
sizes nothing and counts as no terminal (openbus/control.py).
"""

from __future__ import annotations

import errno
import hashlib
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import termios
import threading
import time
import unicodedata
import weakref
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property, lru_cache, wraps

from .agents import PROCESS_TOOLS

logger = logging.getLogger(__name__)

_HOSTS = (socket.gethostname(), socket.gethostname().split(".")[0])
# Leading spinner/status glyphs agents prepend to their title (Claude Code: ✳ working,
# braille dots idle). The UI has its own activity indicators — strip them.
_TITLE_GLYPHS = re.compile(r"^[⠀-⣿✳✶✻✽·∗*\s]+")
# omp titles the pane "π", then a one-column state separator, then the session label
# ("π > idle", "π ⠋ working", "π ! needs you", "π: titles off" — title-generator.ts).
# The separator must stand alone, so a "π calculator" title is not omp. classify names its
# state for the model, a hint it weighs, and like the glyphs above it is chrome to strip
# from a display title.
OMP_TITLE_RE = re.compile(r"^π(?::|$| (?P<state>\S)(?: |$))")
# tmux stores any APC string (ESC _ ... ESC \) as the pane title, so a Kitty graphics
# probe ("Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA") lands there — a payload, not a title.
_TITLE_ESCAPE_PAYLOAD = re.compile(r"^G[a-zA-Z]=[^,;]*(?:,[a-zA-Z]=[^,;]*)*;")


def app_title(title: str) -> str:
    """The pane title, or '' where it is tmux's hostname default or an APC payload."""
    return "" if _TITLE_ESCAPE_PAYLOAD.match(title) or title.strip() in _HOSTS else title

# The name the user gave a pane from the phone (rename). A pane option, so it lives in
# tmux with the pane: it survives a daemon restart and goes when the pane closes.
NAME = "@tmuxrc-name"
# Sessions another tool keeps for itself, never a user's: tmux-ide's chrome, app host and
# per-viewer grouped views (github.com/wavyrai/tmux-ide). Hidden from every listing.
INTERNAL_SESSION_PREFIX = "_tmux-ide-"
# The terminals attached to the pane's session, one "1" each. Not tmux's own
# #{session_attached}: that counts ignore-size clients too, which size nothing and are no
# one at a terminal, such as tmux-rc's own watchers (control_client) and other tools' viewers.
TERMINALS = ("#{L:#{?#{&&:#{==:#{client_session},#{session_name}},"
             "#{==:#{m:*ignore-size*,#{client_flags}},0}},1,}}")  # tmux 3.4 has no #{!:}
# Format string for `list-panes -F`. Fields are tab-separated so pane titles /
# commands containing spaces don't break parsing.
# FLY002 is suppressed below: keep fields individually searchable and ordered to
# match the Pane constructor used by list_panes().
_PANE_FMT = "\t".join(  # noqa: FLY002
    [
        "#{session_name}",
        "#{window_index}",
        "#{window_name}",
        "#{pane_index}",
        "#{pane_id}",
        "#{pane_current_command}",
        "#{pane_title}",
        "#{pane_current_path}",
        "#{pane_pid}",
        "#{window_active}",
        "#{pane_active}",
        "#{window_activity}",
        TERMINALS,  # session_attached
        "#{pane_tty}",
        "#{@tmuxrc-fit}",
        "#{@tmuxrc-name}",  # NAME
        "#{pane_width}",
        "#{pane_height}",
        "#{pane_in_mode}",
        "#{pane_dead}",
    ]
)
# The row the cursor sits on asks for a secret: "[sudo] password for x:", "x@host's
# password:", git's "Password for 'https://x@host':", "Enter passphrase for key '…':".
_PASSWORD_PROMPT = re.compile(r"\b(password|passphrase|pin)\b.*:\s*$", re.IGNORECASE)
# TimeoutExpired: a wedged `ps` in the group lookup. Callers treat this whole set as
# "can't tell" and pick their own default, so it needs no remap (unlike _run).
_UNREADABLE = (
    OSError, termios.error, subprocess.CalledProcessError, subprocess.TimeoutExpired,
    ValueError,
)


def _fast_pgrp(tty_fd: int, shell_pid: str) -> int | None:
    """Foreground process group without spawning ps (tcgetpgrp, then Linux /proc)."""
    try:
        return os.tcgetpgrp(tty_fd)
    except OSError:
        pass  # ENOTTY on Linux, and on macOS for an O_NOCTTY fd: fall through
    # proc_stat's [5] is tpgid. Empty when /proc is missing (macOS) or the process is
    # gone; a stat too short to name the group is the same miss.
    stat = proc_stat(shell_pid)
    return int(stat[5]) if len(stat) > 5 else None


def _foreground_pgrp(tty_fd: int, shell_pid: str) -> int:
    """Foreground process group of `shell_pid`'s tty. Linux /proc is not on macOS;
    `ps -o tpgid` is. `tcgetpgrp` is tried first and ignored if it fails: it raises
    ENOTTY unless `tty_fd` is this process's controlling terminal, and the tty is
    opened O_NOCTTY so reading a pane never makes it one."""
    if (pgrp := _fast_pgrp(tty_fd, shell_pid)) is not None:
        return pgrp
    return int(subprocess.check_output(
        ["ps", "-o", "tpgid=", "-p", shell_pid], text=True, timeout=2,
    ))


def _quiet_reader(tty: str, shell_pid: str) -> bool:
    """Something reads `tty` with ECHO off that is not the pane's idle shell: either
    line editing (ICANON) is on, which readline never leaves on, or the foreground
    process group (the shell's tpgid) is not the shell's own."""
    fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        lflag = termios.tcgetattr(fd)[3]
        if lflag & termios.ECHO:
            return False
        if lflag & termios.ICANON:
            return True
        # Hold the fd across the group read: tcgetpgrp needs it. Closing it and then
        # opening /proc made a missing /proc raise here, before the cursor row was
        # checked, and the send path treated that raise as a password prompt.
        pgrp = _foreground_pgrp(fd, shell_pid)
        # Re-read flags after the group lookup (which may fork `ps`): echo returning
        # ends a prompt, while ICANON turning on means readline entered `read -s`.
        lflag = termios.tcgetattr(fd)[3]
        if lflag & termios.ECHO:
            return False
        if lflag & termios.ICANON:
            return True
        return pgrp != int(shell_pid)
    finally:
        os.close(fd)


def _tty_state(tty: str, shell_pid: str) -> tuple[bool, bool, int | None] | None:
    """(echo_off, icanon, fg_pgrp) of `tty` using only local ioctls and Linux /proc
    (never spawns `ps`), or None when the tty cannot be read."""
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            lflag = termios.tcgetattr(fd)[3]
            if lflag & termios.ECHO:
                return False, bool(lflag & termios.ICANON), None
            try:
                int(shell_pid)  # validate so callers compare int(pane.pid) safely
                pgrp = _fast_pgrp(fd, shell_pid)
            except ValueError:
                pgrp = None
            # Re-read flags after the foreground lookup so an echo/icanon change during
            # /proc reading is reflected instead of trusting pre-lookup flags.
            lflag = termios.tcgetattr(fd)[3]
            return not (lflag & termios.ECHO), bool(lflag & termios.ICANON), pgrp
        finally:
            os.close(fd)
    except _UNREADABLE:
        return None


def quiet_reader(tty: str, shell_pid: str) -> bool | None:
    """Whether `tty` has a non-shell reader with ECHO off, or None if unreadable.
    Uses a local termios ioctl plus tcgetpgrp or /proc/<pid>/stat on Linux (falling
    back to `ps -o tpgid=` where /proc is absent, e.g. macOS), with no tmux calls."""
    if not tty or not shell_pid:
        return None
    try:
        return _quiet_reader(tty, shell_pid)
    except _UNREADABLE:
        return None


def _prompt_capture_args(pane_id: str) -> list[str]:
    """tmux command capturing the cursor's whole joined line for _PASSWORD_PROMPT."""
    return ["capture-pane", "-p", "-J", "-t", pane_id, "-S", "-8", "-E", "#{cursor_y}"]


def _agent_draft(tty: str) -> bool:
    """The cursor's row is a draft in an agent's input box: the tty edits no lines and
    passes ^C on as a key, as agents keep it, and one is in its foreground group (not always
    leading it: a script may have started it). Can't tell reads as no."""
    try:
        fd = os.open(tty, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            if termios.tcgetattr(fd)[3] & (termios.ICANON | termios.ISIG):
                return False
        finally:
            os.close(fd)
        rows = subprocess.check_output(
            ["ps", "-ww", "-t", tty.removeprefix("/dev/"), "-o", "pid=,pgid=,tpgid=,args="],
            text=True, timeout=2).splitlines()
    except _UNREADABLE:
        return False
    # /proc has the exact arguments; ps's text, where there is none, splits a path at a space.
    return any(argv and group == foreground and (program(pid) or _program(argv)) in PROCESS_TOOLS
               for pid, group, foreground, *argv in map(str.split, rows))


def _prompt_line(text: str, tty: str) -> bool:
    return bool(_PASSWORD_PROMPT.search(text.removesuffix("\n").rpartition("\n")[2])
                ) and not _agent_draft(tty)


def _password_prompt(
    pane_id: str, tty: str, shell_pid: str, *, quiet: bool | None = None,
) -> bool:
    """A quiet reader (above) and the cursor's row ends in a password prompt (see
    Pane.secret). Raises one of _UNREADABLE when it can't tell; each caller picks its
    own default."""
    if not (_quiet_reader(tty, shell_pid) if quiet is None else quiet):
        return False
    # The cursor's whole line: a narrow pane wraps a long prompt over several rows, which
    # -J joins. From the top of the screen and a few rows of history, so a prompt's start
    # is cut off only if the prompt is taller than the pane.
    line = _run(_prompt_capture_args(pane_id))
    # ECHO again after the screen read: a prompt answered meanwhile left its row behind.
    return _prompt_line(line, tty) and _quiet_reader(tty, shell_pid)


@dataclass(frozen=True)
class Pane:
    """Identity of a tmux pane. `id` (e.g. "%3") is the stable target for tmux commands."""

    session: str
    window_index: str
    window_name: str
    pane_index: str
    id: str
    current_command: str
    title: str
    cwd: str = ""
    # PID of the pane's process. tmux recycles pane ids ("%3") when panes close, so id
    # alone isn't a durable identity — the pid disambiguates a reused id from the
    # original pane, letting the watcher evict stale buffers. (pane_start_time is empty
    # on tmux 3.4; pane_pid is populated and just as unique.)
    pid: str = ""
    # tmux's per-session focus flags: is this the current window of ITS session, and
    # the active pane of its window. Unlike the global "current pane" (active_pane_id),
    # these stay meaningful with several sessions attached at once.
    window_active: str = "0"
    pane_active: str = "0"
    # Epoch (str) of the window's last activity, per tmux. WINDOW-level — a busy sibling
    # pane refreshes it — but for seeding a just-started daemon's idle clocks that bias
    # is the safe one: it can only make a pane look MORE recently active, never park
    # something the user is working in.
    window_activity: str = ""
    # The terminals THIS session (of possibly several sharing the pane — see list_panes)
    # has attached, one "1" each (TERMINALS), "" for none. Only used to pick which group
    # member's name a shared pane is filed under, and whether a fit is given back, via
    # `is_attached`.
    session_attached: str = "0"
    tty: str = ""  # the pane's pts, read for `secret`
    fit: str = ""  # the width tmux-rc fitted the window to (openbus/fit.py), if it did
    name: str = ""  # the user's own name for the pane (rename), if they gave one
    # Screen-shape fields that can change capture-pane output without bumping
    # #{window_activity} (external resize, copy-mode, remain-on-exit): watcher skips
    # capture only when all of these match the last real capture.
    width: str = ""
    height: str = ""
    in_mode: str = ""
    dead: str = ""

    @cached_property  # once per listing: shared by secret_state and watcher's skip guard
    def quiet(self) -> bool | None:
        return quiet_reader(self.tty, self.pid)

    @cached_property  # cached per Pane until invalidated; the send path always rereads
    def secret_state(self) -> bool | None:
        """Password-prompt state for this pane, or None when the check could not be read
        (unreadable tty or tmux timeout/error). `secret` collapses None to False for the
        composer UI; the watcher requires `secret_state is False` before caching a
        negative so a failed check retries on the next tick."""
        if not self.tty or not self.pid or self.quiet is None:
            return None
        if not self.quiet:
            return False
        try:
            return _password_prompt(self.id, self.tty, self.pid, quiet=True)
        except _UNREADABLE:
            return None

    @cached_property  # cached per Pane until invalidated; the send path always rereads
    def secret(self) -> bool:
        """Is the pane at a password prompt? Two deterministic signals, both required.
        The tty's ECHO is off — sudo, ssh, getpass and `read -s` all turn it off, but so
        do agent TUIs, editors and an idle shell's readline, so it only rules out; an
        idle shell is ruled out outright (see _quiet_reader). And
        the row the cursor sits on ends in a password prompt that is not an agent's draft
        (see _agent_draft). ICANON is not a signal:
        sudo keeps whatever mode it finds, and a tty a crashed app left raw (-icanon)
        is common in the field. Cached on the `Pane` until invalidated (the watcher
        clears it before publishing slow-classified updates): `capture_pane(..., pane=p)`
        pre-populates the cache when echo is on/unreadable or when a local pre-capture
        foreground sample stays unchanged across the batched capture, and otherwise
        leaves it uncached for a fresh check here. Unknown reads as no: this only picks
        the composer, and the send path decides for itself."""
        return bool(self.secret_state)

    @property
    def display_title(self) -> str | None:
        """The title the pane's own app set (agents publish their state here: Claude
        Code writes '<glyph> <task summary>' — free, accurate, no LLM needed). tmux
        defaults the title to the hostname, and stores APC payloads (Kitty graphics
        probes) as the title — both noise -> None. A name the user gave the pane beats
        all of it: an agent rewrites its title as it works, and a task outgrows a name."""
        if name := self.name.strip():
            return name
        t = _TITLE_GLYPHS.sub("", OMP_TITLE_RE.sub("", app_title(self.title))).strip()
        return t if t and t not in _HOSTS else None

    @property
    def is_attached(self) -> bool:
        """Does any terminal have this session open? One "1" per terminal, so anything but
        empty means attached ("0" stays no, for a row from an older format)."""
        return self.session_attached not in ("", "0")

    @property
    def session_active(self) -> bool:
        """Is this the focused pane WITHIN its own session (current window's active
        pane)? Every session has exactly one, regardless of which session the user
        touched last — the identity the phone follows so focus changes in one
        session never yank the view out of another."""
        return self.window_active == "1" and self.pane_active == "1"

    @property
    def label(self) -> str:
        """Human label, best identity first. A window the user named (e.g. "Resolve PR
        38") wins outright — it is per-window, so it identifies the row on its own.

        Every other source (session name, cwd) is shared by every window in the session,
        so using one bare turns a fleet into a column of identical headings — the phone's
        list then names nothing. Qualify those with the window INDEX, the number tmux
        already shows in the user's own status bar, so the row points at a real window."""
        if _meaningful(self.window_name):
            return self.window_name
        base = self.session if _meaningful(self.session) else ""
        if not base and self.cwd:
            base = self.cwd.rstrip("/").rsplit("/", 1)[-1]
        return f"{base or self.session}:{self.window_index}"


# tmux auto-assigns these as window names from the running command — not user intent.
_GENERIC_NAMES = {
    "bash",
    "zsh",
    "sh",
    "fish",
    "node",
    "bun",
    "python",
    "python3",
    "tmux",
    "ssh",
    # Agent CLIs. tmux names a window after the command it launched, so a fleet of
    # agents self-names into a wall of "claude" / "codex" rows that identify nothing.
    # Someone who genuinely wants a window called "claude" is better served by the
    # qualified fallback than by three rows sharing one heading.
    *PROCESS_TOOLS,
    "aider",
}


def _meaningful(name: str) -> bool:
    """True if a session/window name looks user-chosen (not a tmux default). Rejects
    empties, generic command names, and pure numbers (tmux's default "0","1",…)."""
    return bool(name) and name.lower() not in _GENERIC_NAMES and not name.isdigit()


_SocketKey = tuple[str | None, str | None, str | None]
# Live server identity: uid, pid, birth_ticks, socket_path, sock_dev, sock_ino.
_ServerIdentity = tuple[str, str, str, str, int, int]


def _socket_key() -> _SocketKey:
    return (
        os.environ.get("TMUXRC_TMUX_SOCKET"),
        os.environ.get("TMUX"),
        os.environ.get("TMUX_TMPDIR"),
    )


def _expected_socket_path(skey: _SocketKey) -> str:
    """Socket path tmux connects to for `skey` (`-L`, `$TMUX`, or default)."""
    sock, tmux_env, tmpdir = skey
    if not sock and tmux_env:
        return tmux_env.partition(",")[0]
    base = tmpdir or "/tmp"
    return os.path.join(base, f"tmux-{os.getuid()}", sock or "default")


_TMUX_BIN_TTL = 60.0
_TMUX_BIN_MAX = 16
_SERVER_UID_TTL = 5.0
_PREFIX_TTL = 30.0
_SHOW_ENV_TTL = 5.0
_ENV_CACHE_MAX = 128

_meta_lock = threading.Lock()
_meta_gen = [0]  # bumped on invalidation so an in-flight read cannot store stale data
_boot_id_cache: list[str] = []
# When each tmux server started, by (uid, socket inode): asked once, as it cannot change.
_started_cache: dict[tuple, int] = {}
_server_uid: str | None = None
_tmux_bin_cache: dict[str | None, tuple[str, float]] = {}
# socket_key -> (uid, verified_identity_or_None, cached_at); identity=None forces re-query
_server_uid_cache: dict[_SocketKey, tuple[str, _ServerIdentity | None, float]] = {}
_prefix_cache: dict[_SocketKey, tuple[str, float, _ServerIdentity]] = {}
_env_cache: dict[tuple[_SocketKey, str | None],
                 tuple[dict[str, str], float, _ServerIdentity]] = {}


def _tmux_bin(path_env: str | None) -> str:
    """Resolve `tmux` per PATH with a short TTL so every _run avoids failed execve PATH
    probes while still picking up newly installed binaries without a daemon restart."""
    now = time.monotonic()
    with _meta_lock:
        hit = _tmux_bin_cache.get(path_env)
        if hit is not None and now - hit[1] < _TMUX_BIN_TTL:
            return hit[0]
    resolved = shutil.which("tmux", path=path_env) or "tmux"
    with _meta_lock:
        if len(_tmux_bin_cache) >= _TMUX_BIN_MAX:
            _tmux_bin_cache.clear()
        _tmux_bin_cache[path_env] = (resolved, time.monotonic())
    return resolved


def clear_metadata_cache() -> None:
    """Drop cached tmux server metadata (for tests and explicit resets)."""
    global _server_uid  # noqa: PLW0603 - reset alongside the structured caches
    with _meta_lock:
        _meta_gen[0] += 1
        _boot_id_cache.clear()
        _started_cache.clear()
        _server_uid = None
        _tmux_bin_cache.clear()
        _server_uid_cache.clear()
        _prefix_cache.clear()
        _env_cache.clear()


def _tmux_server_birth(pid: str) -> str | None:
    """Start ticks (field 22) of `pid` if `/proc/<pid>/stat` shows a live tmux server, else
    None. Checking comm and non-zombie state prevents a recycled PID or a test's fake PID
    (e.g. '1') from passing as a live tmux server."""
    head, sep, tail = proc_read(pid, "stat").rpartition(")")
    if not sep or head.partition("(")[2] not in ("tmux: server", "tmux"):
        return None
    fields = tail.split()
    return fields[19] if len(fields) > 19 and fields[0] not in ("Z", "X") else None


def _sock_stat(path: str) -> tuple[int, int] | None:
    """(st_dev, st_ino) of a tmux socket path, or None if missing/unreadable."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _drop_env_for_socket(skey: _SocketKey) -> None:
    for k in [k for k in _env_cache if k[0] == skey]:
        del _env_cache[k]


def _invalidate_env(skey: _SocketKey, session: str | None = None) -> None:
    with _meta_lock:
        _meta_gen[0] += 1
        if session is None:
            _drop_env_for_socket(skey)
        else:
            _env_cache.pop((skey, session), None)


def _invalidate_server(skey: _SocketKey) -> None:
    with _meta_lock:
        _meta_gen[0] += 1
        _prefix_cache.pop(skey, None)
        _drop_env_for_socket(skey)
        if entry := _server_uid_cache.get(skey):
            _server_uid_cache[skey] = (entry[0], None, 0.0)


def _verified_server(skey: _SocketKey) -> _ServerIdentity | None:
    """The live `(uid, pid, birth_ticks, socket_path, dev, ino)` for `skey` when both
    `/proc/<pid>/stat` and `os.stat(socket_path)` still confirm the same tmux server owns
    that socket path, else None (invalidating stale entries)."""
    with _meta_lock:
        entry = _server_uid_cache.get(skey)
    if entry is None or entry[1] is None:
        return None
    ident = entry[1]
    if _tmux_server_birth(ident[1]) == ident[2] and _sock_stat(ident[3]) == (ident[4], ident[5]):
        return ident
    _invalidate_server(skey)
    return None


def _read_boot_id() -> str:
    """Read this boot's UUID: /proc's, or macOS's from sysctl. OSError if it can't be read (a
    strict server_uid then fails, and the watcher records no history or checkpoints)."""
    if sys.platform != "darwin":
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()
    try:
        boot = subprocess.run(["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"], check=True,
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except subprocess.SubprocessError as error:
        raise OSError("sysctl could not read kern.bootsessionuuid") from error
    if not boot:
        raise OSError("sysctl gave an empty kern.bootsessionuuid")
    return boot


def _boot_id(*, strict: bool) -> str:
    with _meta_lock:
        if _boot_id_cache:
            return _boot_id_cache[0]
    try:
        boot = _read_boot_id()
    except OSError:
        if strict:
            raise
        return "nobootid"
    with _meta_lock:
        if not _boot_id_cache:
            _boot_id_cache.append(boot)
        return _boot_id_cache[0]


def _tmux_argv(binary: str, args: list[str]) -> list[str]:
    sock = os.environ.get("TMUXRC_TMUX_SOCKET")
    return [binary, *(["-L", sock] if sock else []), *args]


def control_client(session_id: str) -> subprocess.Popen:
    """A control-mode client on session `session_id` ("$3"; openbus/control.py), reading it
    as long as its stdin stays open. ignore-size: it never sizes a window, and is no terminal
    to anything that asks which are attached (active_pane_id, Pane.is_attached, fit). -E: the
    session keeps its environment (attaching applies update-environment from ours); -N: a
    server gone meanwhile is not started again."""
    return subprocess.Popen(
        _tmux_argv(_tmux_bin(os.environ.get("PATH")),
                   ["-N", "-C", "attach-session", "-E", "-t", session_id, "-f", "ignore-size"]),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _run(args: list[str], stdin: str | None = None, *, prefix: list[str] | None = None,
         env: dict[str, str] | None = None, path: str | None = None) -> str:
    """Run a tmux command, returning stdout. Raises on non-zero exit.

    Every one-shot tmux call goes through here; control_client's long-lived watchers do not,
    so a test faking this must not start control mode. Both honour TMUXRC_TMUX_SOCKET (a
    `tmux -L` socket name), which points the whole daemon at a server other than the default
    one: a dev daemon or test can then create and kill sessions without touching the user's
    own server. `prefix`
    and `env` exist for new_session alone — see there. `path` is the PATH a command it starts
    runs on: tmux takes that from the client that asks, over the server's and any `-e`, so
    without it an agent would run on the daemon's own, which may not have it.

    Bounded by a timeout so a wedged tmux (server hang, blocked pipe) can't block the poll
    thread forever and silently freeze all cards (the 'stale, no error' failure). A
    timeout is re-raised as CalledProcessError so it flows through the SAME error paths
    callers already handle (server_running/prefix_key/active_pane_id catch only that) —
    otherwise a raw TimeoutExpired would leak past them and fail a tick unexpectedly."""
    try:
        path_env = os.environ.get("PATH") if env is None else env.get("PATH", "")
        # Wrapper launches (systemd-run --scope) resolve tmux themselves against env PATH.
        binary = "tmux" if prefix else _tmux_bin(path_env)
        if path is not None:
            env = {**(os.environ if env is None else env), "PATH": path}
        cmd = [*(prefix or []), *_tmux_argv(binary, args)]
        try:
            return subprocess.run(
                cmd, input=stdin, capture_output=True, text=True, check=True, timeout=10, env=env,
            ).stdout
        except OSError as exc:
            # Drop the cached path and retry once with bare "tmux" so OS PATH search
            # can skip a moved, unreadable, or malformed earlier shim.
            retryable = (
                isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError))
                or exc.errno == errno.ENOEXEC
            )
            if prefix or binary == "tmux" or not retryable:
                raise
            with _meta_lock:
                _tmux_bin_cache.clear()
            cmd[0] = "tmux"
            return subprocess.run(
                cmd, input=stdin, capture_output=True, text=True, check=True, timeout=10, env=env,
            ).stdout
    except subprocess.TimeoutExpired as e:
        raise subprocess.CalledProcessError(returncode=124, cmd=e.cmd) from e


def _cached(cache: dict, skey: _SocketKey, key, ttl: float, read: Callable[[], object],
            *, fresh: bool = False):
    """`read()`, or (unless `fresh`) its answer from under `ttl` seconds ago while the same
    verified server still owns the socket. Stored only if that held throughout the read and
    nothing was invalidated meanwhile; a `read` that raises stores nothing."""
    live = _verified_server(skey)
    now = time.monotonic()
    with _meta_lock:
        if not fresh and live is not None:
            hit = cache.get(key)
            if hit is not None and hit[2] == live and now - hit[1] < ttl:
                return hit[0]
        gen = _meta_gen[0]
    value = read()
    if live is not None and _verified_server(skey) == live:
        with _meta_lock:
            if _meta_gen[0] == gen:
                at = time.monotonic()
                if len(cache) >= _ENV_CACHE_MAX:
                    for k in [k for k, (_, ts, _) in cache.items() if at - ts >= ttl]:
                        del cache[k]
                    if len(cache) >= _ENV_CACHE_MAX:
                        cache.clear()
                cache[key] = (value, at, live)
    return value


def _env_scope(session: str | None) -> list[str]:
    return ["-t", f"={session}"] if session else ["-g"]  # "=": that session exactly


def set_env(name: str, value: str | None, session: str | None = None) -> None:
    """Set (or, given None, remove) a variable in a session's environment, else the
    server's global one, which new panes there inherit. A session's None marks it removed
    (-r) rather than unset, so a global value can't show through."""
    session = session or None
    unset = ["-r" if session else "-u", name]
    arg = unset if value is None else [name, _literal(value)]
    try:
        _run(["set-environment", *_env_scope(session), *arg])
    finally:
        _invalidate_env(_socket_key(), session)


def show_env(session: str | None = None, *, fresh: bool = False) -> dict[str, str]:
    """A session's own environment, else the global one; a variable tmux marks removed
    ("-NAME") reads as empty. {} when tmux can't say. Cached briefly per verified live
    server for display reads; pass fresh=True before mutations, launches, or snapshots."""
    session = session or None
    skey = _socket_key()

    def read() -> dict[str, str]:
        out = _run(["show-environment", *_env_scope(session)])
        return {k.lstrip("-"): v for k, _, v in (line.partition("=") for line in out.splitlines())}
    try:
        return dict(_cached(_env_cache, skey, (skey, session), _SHOW_ENV_TTL, read, fresh=fresh))
    except subprocess.CalledProcessError:
        return {}


def same_server(uid: str, since: float, now: str | None = None) -> bool:
    """Whether `uid`, recorded at `since` (epoch seconds), names the live tmux server (`now`,
    its server_uid). That includes the 'nobootid:<pid>' a Mac recorded before its boot id
    could be read, when the server with that pid has run since before then: a live pid names
    one process. Its start is asked of tmux once a server."""
    now = now or server_uid()
    if uid == now:
        return True
    if uid != f"nobootid:{now.rpartition(':')[2]}":
        return False
    key = (now, _sock_stat(_expected_socket_path(_socket_key())))
    if key not in _started_cache:
        try:
            _started_cache[key] = int(_run(["display-message", "-p", "#{start_time}"]))
        except (OSError, subprocess.CalledProcessError, ValueError):
            return False
    return _started_cache[key] <= since


def server_uid(*, strict: bool = False) -> str:
    """Stable identity of the tmux SERVER: '<boot_id>:<server_pid>'.

    boot_id (a fresh kernel UUID per boot, from /proc, or sysctl on macOS) plus the
    server's pid uniquely pins one tmux server instance: pid can't be reused by two live
    processes within a boot, and boot_id changes on reboot (so a reused pid across reboots
    can't collide).
    No hostname — boot_id already avoids cross-machine collisions. Degrades rather than
    breaking if a read fails: an unreadable boot_id becomes the literal 'nobootid', and
    an unreachable tmux yields the last good uid (or '<boot>:0' if we never had one).

    SUCCESS is cached for non-strict calls while `/proc/<pid>/stat` and the socket inode
    confirm the same tmux server still owns the socket (within _SERVER_UID_TTL);
    `strict=True` always queries the socket directly and refreshes the cache. Failure is
    never cached: started at boot by a systemd unit, the daemon can outlive several tmux
    servers and — the case that bit us — start before any exists. A pid CHANGE also
    re-derives: one tmux server is one identity."""
    global _server_uid  # noqa: PLW0603 - the documented cache this function exists to fill
    boot = _boot_id(strict=strict)
    skey = _socket_key()
    now = time.monotonic()
    with _meta_lock:
        fallback = _server_uid
        entry = _server_uid_cache.get(skey)
        has_any = bool(_server_uid_cache)
    if (
        not strict
        and fallback is not None
        and entry is not None
        and entry[1] is not None
        and entry[0] == f"{boot}:{entry[1][1]}"
        and now - entry[2] < _SERVER_UID_TTL
        and _verified_server(skey) == entry[1]
    ):
        return entry[0]
    expected_sock = _expected_socket_path(skey)
    before_stat = _sock_stat(expected_sock)
    try:
        pid, _, sock_path = _run(
            ["display-message", "-p", "#{pid}\t#{socket_path}"],
        ).strip().partition("\t")
    except (OSError, subprocess.CalledProcessError):
        _invalidate_server(skey)
        if strict:
            raise
        # No server (yet). Serve the last good identity for this socket if we have one
        # rather than inventing a ':0' that would look like a different server to the backend.
        if fallback is not None and (entry is not None or not has_any):
            return entry[0] if entry is not None else fallback
        return f"{boot}:0"
    uid = f"{boot}:{pid}"
    birth = _tmux_server_birth(pid)
    after_stat = _sock_stat(sock_path) if birth is not None else None
    same_sock = (
        before_stat is not None
        and after_stat == before_stat
        and os.path.realpath(sock_path) == os.path.realpath(expected_sock)
    )
    ident = (uid, pid, birth, expected_sock, *after_stat) if birth and same_sock else None
    with _meta_lock:
        prev = _server_uid_cache.get(skey)
        _server_uid = uid
        _server_uid_cache[skey] = (uid, ident, time.monotonic())
        if prev is not None and (prev[0] != uid or prev[1] != ident):
            _meta_gen[0] += 1
            _prefix_cache.pop(skey, None)
            _drop_env_for_socket(skey)
    return uid


def pane_uid(pane: Pane) -> str:
    """Stable per-pane identity: '<boot_id>:<server_pid>:<pane_id>'. The tmux pane_id
    ('%3') is stable for the pane's whole life — across reorder, resize, moving windows,
    and restarting the program INSIDE it — and only recycled after the pane closes, which
    the watcher marks with pane_removed/created events. So this uid identifies one pane
    instance for real-world telemetry grouping ('which panes are active')."""
    return f"{server_uid()}:{pane.id}"


def no_server(error: subprocess.CalledProcessError) -> bool:
    """The failure is tmux finding no server to talk to (after a reboot, say)."""
    message = (error.stderr or "").lower()
    return error.returncode == 1 and (
        "no server running" in message
        or ("no such file or directory" in message and "connect" in message)
    )


def server_running() -> bool:
    """False only for a confirmed absent server; collection failures must remain gaps."""
    try:
        _run(["list-sessions"])
        return True
    except subprocess.CalledProcessError as error:
        if no_server(error):
            _invalidate_server(_socket_key())
            return False
        raise


def prefix_key() -> str:
    """The tmux prefix key (e.g. 'C-a'), sent in `/api/state` as a compatibility fallback
    for older peers/clients (current clients use `send_prefix`). Falls back to C-b."""
    def read() -> str:
        parts = _run(["show-options", "-g", "prefix"]).split()  # e.g. "prefix C-a"
        return parts[1] if len(parts) >= 2 and parts[1] != "None" else "C-b"
    skey = _socket_key()
    try:
        return _cached(_prefix_cache, skey, skey, _PREFIX_TTL, read)
    except subprocess.CalledProcessError:
        return "C-b"


def active_pane_id() -> str | None:
    """The pane id tmux currently has focused (active window's active pane), so the
    phone can default its selection to the pane the user is actually on: the most recently
    used terminal's, else tmux's own pick. Not an ignore-size client's: tmux counts its
    attach as use, so one of tmux-rc's own watchers would otherwise take focus."""
    try:
        fmt = "#{client_activity}\t#{m:*ignore-size*,#{client_flags}}\t#{pane_id}"
        *clients, picked = _run(["list-clients", "-F", fmt, ";",
                                 "display-message", "-p", "#{pane_id}"]).strip().split("\n")
    except subprocess.CalledProcessError:
        return None
    used = [c.split("\t") for c in clients if c.split("\t")[1:2] == ["0"]]
    if not used:
        return picked or None
    # Activity is in whole seconds: among terminals used in the same second, tmux's own pick
    # (by its precise clock) where it is one of theirs.
    top = max(int(c[0]) for c in used)
    tied = [c[2] for c in used if int(c[0]) == top]
    return picked if picked in tied else tied[0]


def list_panes() -> list[Pane]:
    """Every (session, pane) row tmux reports.

    A pane in a session GROUP appears once per member — see dedupe_grouped — and that is
    deliberate here: a grouped session is a real session with a real name, so
    `find_pane("gtm-1:0")` must resolve and `/api/windows` must accept `session=gtm-1`
    even when the deck files that pane under `gtm-0`. Callers that show panes to a human
    want dedupe_grouped(); callers that RESOLVE a name want these rows. Another tool's
    internal sessions (INTERNAL_SESSION_PREFIX) are left out. No server running is no
    panes, not an error: after a reboot that is the fleet's normal state."""
    try:
        out = _run(["list-panes", "-a", "-F", _PANE_FMT])
    except subprocess.CalledProcessError as error:
        if no_server(error):
            return []
        raise
    panes: list[Pane] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != _PANE_FMT.count("\t") + 1 or parts[0].startswith(INTERNAL_SESSION_PREFIX):
            continue
        panes.append(Pane(*parts))
    return panes


def run(*args: str) -> str:
    """One tmux command's stripped output, for a caller driving a layout directly
    (reboot restore builds sessions, windows and splits through it)."""
    return _run(list(args)).strip()


def rows(command: str, fmt: str) -> list[list[str]]:
    """`tmux <command> -a -F <fmt>` (list-windows, list-panes, ...), as tab-split rows."""
    return [r.split("\t") for r in _run([command, "-a", "-F", fmt]).splitlines() if r]


def dedupe_grouped(panes: list[Pane]) -> list[Pane]:
    """One entry per pane, for anything that DISPLAYS panes.

    `tmux new-session -t <name>` does not attach — it creates a session GROUPED with the
    target, and grouped sessions share their windows. `list-panes -a` reports per session,
    so a pane in a group of N sessions arrives N times under N session names, every copy
    carrying the same pane id. That id keys the watcher's per-pane buffers and every card,
    so on a deck the copies collide rather than merely repeat.

    Applied at the point of display, NOT inside list_panes: the extra rows are not junk,
    they are how a grouped session is addressable by its own name, and dropping them
    globally broke `find_pane("gtm-1:0")` and `/api/windows?session=gtm-1`.

    The survivor is the ATTACHED member when the group has one, so a card names the session
    you would actually land in; otherwise the first row tmux emits. Insertion order is the
    dict's, so replacing a row keeps the pane's original position and the deck doesn't
    reshuffle when you attach elsewhere."""
    by_id: dict[str, Pane] = {}
    for pane in panes:
        seen = by_id.get(pane.id)
        if seen is None or (pane.is_attached and not seen.is_attached):
            by_id[pane.id] = pane
    return list(by_id.values())


def find_pane(target: str | None) -> Pane | None:
    """Resolve a target pane. None picks the first pane; returns None if nothing matches.

    Always resolvable:
      - a pane id ("%3")
      - a tmux address using NUMERIC indices ("session:window_index[.pane_index]",
        e.g. "work:0.0"). A window *name* is never accepted after the colon.

    Also matched, but derived: `Pane.label`, optionally ".pane_index". The label is a
    precedence chain, not "the window/session name" — it is the window name if that is
    meaningful (non-empty, not a generic command name, not purely numeric), else
    "<session or cwd basename>:window_index". So the session name alone does NOT match
    any window, and callers should not have to reason about which rung won: prefer a
    pane id or numeric address.

    The label preferring a user-named window over the session name is exactly why the
    canonical address is matched separately here — otherwise "work:0.0" resolves to
    nothing on exactly the sessions people name.

    NOTE the UI renders `title || label`, and classify.py may refine `label` to the
    agent's own session name, so what a card displays is not always resolvable here.
    """
    panes = list_panes()
    if not panes:
        return None
    # Only a canonical `session:window[.pane]` address NAMES a session, so only it keeps
    # the raw rows — that is what makes a grouped session addressable as `gtm-1:0`, and it
    # is unambiguous because the session is spelled out. Everything else (a pane id, a
    # window label, no target at all) names a PANE or a WINDOW, which a group shares, so it
    # resolves through the deck's attached-member preference. Otherwise `TMUXRC_TARGET=%3`
    # or a label would stamp its single card with a session nobody is attached to.
    addresses = {f"{p.session}:{p.window_index}" for p in panes}
    addresses |= {f"{p.session}:{p.window_index}.{p.pane_index}" for p in panes}
    if target not in addresses:
        panes = dedupe_grouped(panes)
    if target is None:
        return panes[0]
    for p in panes:
        addr = f"{p.session}:{p.window_index}"
        if target in (
            p.id,
            addr,
            f"{addr}.{p.pane_index}",
            p.label,
            f"{p.label}.{p.pane_index}",
        ):
            return p
    return None


def select_pane(pane_id: str) -> None:
    """Make this pane the active one in tmux (focus its window + the pane within it),
    so tapping a card on the phone focuses the same pane on the host."""
    _run(["select-window", "-t", pane_id, ";", "select-pane", "-t", pane_id])


def _owned(pid: str) -> str:
    """The guard for _run_if: process `pid` still owns the pane. tmux reuses pane ids."""
    return f"#{{==:#{{pane_pid}},{int(pid)}}}"


def _run_if(pane_id: str, guard: str, command: str,
            path: str | None = None) -> list[str] | None:
    """The output lines of tmux `command`, or None if `guard` declined it. The server checks
    and runs in one command, so nothing can change in between."""
    lines = [line for line in _run(["if-shell", "-F", "-t", pane_id, guard, command,
                                    "display-message -p kept"], path=path).splitlines()
             if line]
    return None if lines == ["kept"] else lines


def kill_window(pane_id: str, pid: str | None = None) -> list[tuple[str, str]]:
    """Close the WINDOW that contains this pane (kill-window targets the pane's window),
    matching the phone's mental model: rows and cards are titled by window, and windows —
    not bare panes — are what "+ New window" creates. Any split panes in the window go with
    it, and whatever is running there is killed. The server unpublishes what this returns at
    once (watcher.drop_panes) and the next tick evicts it (watcher._gc); a tick already
    running may publish it once more, which the client hides by birth (app.js endPane).

    With `pid`, only while that process still owns the pane. Returns the panes it killed as
    (id, pid), listed in the same command as the kill so the set is exact, or [] when it
    declined."""
    kill = (shlex.join(["list-panes", "-t", pane_id, "-F", "#{pane_id} #{pane_pid}"])
            + " ; " + shlex.join(["kill-window", "-t", pane_id]))
    killed = _run_if(pane_id, "1" if pid is None else _owned(pid), kill)
    return [tuple(line.split(" ", 1)) for line in killed or ()]


def kill_pane(pane_id: str, pid: str) -> bool:
    """Close this one pane, only while `pid` owns it, leaving any other the user has put in
    its window. Whether it was closed."""
    return _run_if(pane_id, _owned(pid), shlex.join(["kill-pane", "-t", pane_id])) is not None


def _literal(arg: str) -> str:
    """tmux ends a command at an argument ending in ';' (after `--` too): escape that ';' as
    tmux's literal one."""
    return arg[:-1] + "\\;" if arg.endswith(";") else arg


def _plain(arg: str) -> str:
    """tmux expands formats in a name or a directory it is given, and `#(...)` in one runs a
    shell command: a folder or a title is text, so its # is doubled, tmux's own escape."""
    return arg.replace("#", "##")


def verbatim(arg: str) -> str:
    """A name or a directory as tmux takes it in an argument of its own."""
    return _literal(_plain(arg))


def _argv(command: str | list[str] | None) -> list[str]:
    return [_literal(a) for a in ([command] if isinstance(command, str) else command or [])]


def rename(pane: Pane, session: str | None, name: str | None) -> bool:
    """Rename the pane's session, then name the pane (Pane.display_title; "" gives it back to
    its app's title); None leaves that name alone. False, renaming nothing, when the pane at
    session:window.pane is no longer this one (tmux reuses %N): that address also pins the
    member of a session group the pane was listed under.

    Plain argv calls: a pid-guarded if-shell would be one atomic command, but its commands
    are text tmux re-reads, and tmux 3.4 keeps a backslash it adds before `$` there."""
    at = f"={pane.session}:{pane.window_index}.{pane.pane_index}"
    if _run(["display-message", "-p", "-t", at, "#{pane_id} #{pane_pid}"]).split() != [
            pane.id, pane.pid]:
        return False
    if session:
        _run(["rename-session", "-t", _literal(at), "--", verbatim(session)])
    if name is not None:
        _run(["set-option", "-p", "-t", pane.id, "--", NAME, _literal(name)] if name
             else ["set-option", "-pu", "-t", pane.id, NAME])
    return True


# Where the known agents' own installers and Homebrew put programs. The PATH of a tmux server
# or a service often lacks some: a Mac's service PATH has no Homebrew, and Claude Code's local
# install is only ever a shell alias, which no PATH lookup sees.
AGENT_DIRS = ("~/.local/bin", "~/.claude/local", "~/.opencode/bin", "~/.bun/bin",
              "/opt/homebrew/bin", "/usr/local/bin")


def widened(path: str) -> str:
    """`path`, then the folders it lacks of AGENT_DIRS and of the daemon's own PATH (but its
    virtualenv, as in server_env): last, so what the user's own PATH finds always wins."""
    # A Python outside any virtualenv shares its folder with other programs: /usr/local/bin.
    venv = os.environ.get("VIRTUAL_ENV") or (sys.prefix if sys.prefix != sys.base_prefix else "")
    own = os.environ.get("PATH", "").split(os.pathsep)
    return _extended(path, [*map(os.path.expanduser, AGENT_DIRS),
                            *(d for d in own if not venv or d != os.path.join(venv, "bin"))])


def _extended(path: str, more: list[str]) -> str:
    """`path`, then each folder of `more` that exists and it lacks."""
    have = path.split(os.pathsep)
    extra = [d for d in dict.fromkeys(more) if d and d not in have and os.path.isdir(d)]
    return os.pathsep.join([path, *extra] if path else extra)


def session_path(session: str) -> str | None:
    """The PATH a command tmux-rc starts in `session` is looked up in, and runs on: the
    session's own if it sets one, else the server's, widened. None if tmux can't say."""
    env = show_env(session, fresh=True)
    return widened(env["PATH"]) if "PATH" in env else server_path()


def server_path() -> str | None:
    """The PATH a command tmux-rc starts is looked up in: the tmux server's, widened to where
    agents install."""
    path = _server_path()
    return None if path is None else widened(path)


def _server_path() -> str | None:
    """PATH from the tmux SERVER's global environment, or None if tmux can't say.

    The daemon rarely starts the server (only new_session with none running, after a
    reboot); it normally connects to whatever is already running. A server started from a
    login shell therefore carries that shell's PATH, which is
    typically far wider than the daemon's own — nvm, ~/bin — and is the difference between
    a launcher that works and one the daemon would swear does not exist.

    The global environment, not a session's. A session CAN override PATH with
    `set-environment`, and one that did would be missed here — but reading it costs a tmux
    call per session and the menu that consumes this has no session in hand at all, while
    the override itself is vanishingly rare. The approximation errs the same way the whole
    check does: an unmodelled PATH can only cause a launcher to be doubted, never a bad
    one to be trusted. None means "don't know", which the caller must not read as "empty":
    the window's shell also runs its rc files and can prepend more, so a hit here is only
    ever "can't say it's missing" rather than proof of anything."""
    try:
        out = _run(["show-environment", "-g", "PATH"]).strip()
    except Exception:  # noqa: BLE001 - no server, old tmux, wedged: just don't know
        return None
    # An EMPTY value is still an answer ("the server's PATH is empty"), and must not be
    # folded into None, which means "no answer" and makes the caller decline entirely.
    return out[len("PATH="):] if out.startswith("PATH=") else None


def new_window(session: str, name: str, command: str | list[str], cwd: str | None = None) -> str:
    """Open a new window in `session` running `command`, and return its pane id.
    The trailing ':' pins the target to the session (a bare name could match a window).
    -d: the phone asked, so the phone decides focus — the daemon must not yank the
    host user's tmux client to the new window.
    -c: without it tmux starts the window in the *client's* cwd, and here the client is
    the daemon (its WorkingDirectory), not the user's session. #{session_path} is the
    directory the session was created in, which is what a hand-typed `prefix c` gets;
    `cwd` overrides it for a command that must start somewhere specific (a resumed
    agent session only exists in the directory it was started in).
    A `command` given as a list is executed directly by tmux, with no shell, so its
    arguments are never parsed as shell syntax, but each still goes through _literal."""
    return _run(
        ["new-window", "-d", "-P", "-F", "#{pane_id}",
         "-c", verbatim(cwd) if cwd else "#{session_path}",
         "-t", f"{session}:", "-n", verbatim(name), "--", *_argv(command)],
        path=session_path(session)).strip()


def respawn(pane_id: str, command: str | list[str], cwd: str, pid: str, only: str = "") -> bool:
    """Restart the pane on `command` in `cwd`, killing what runs in it (-k): the same pane,
    so its place and card stay. Only while `pid` still owns it and `only` (a tmux format)
    holds, so a second tap cannot kill the restarted agent. False when it declined."""
    restart = shlex.join(["respawn-pane", "-k", "-c", _plain(cwd), "-t", pane_id, "--",
                          *([command] if isinstance(command, str) else command)])
    guard = _owned(pid)
    if only:
        guard = f"#{{&&:{guard},{only}}}"
    session = _run(["display-message", "-p", "-t", pane_id, "#{session_name}"]).strip()
    return _run_if(pane_id, guard, restart, path=session_path(session)) is not None


# What a tmux server this daemon STARTS may inherit. The server's environment becomes every
# future shell's, and the daemon's is not a user's: `uv run` puts the daemon's virtualenv
# first on PATH (so `python` in every pane would be tmux-rc's), and the daemon holds .env
# and the provider API keys in os.environ. An allowlist, because a denylist misses
# whatever gets loaded next. SSH_AUTH_SOCK is a socket path, not a secret, and without it
# an agent started here could not push over SSH. TMUX and TMUX_TMPDIR pick the server, so
# dropping them would send this one call somewhere other than every other _run.
_SERVER_ENV = re.compile(r"HOME|USER|LOGNAME|SHELL|LANG|LC_\w+|TZ|PATH|XDG_\w+"
                         r"|DBUS_SESSION_BUS_ADDRESS|SSH_AUTH_SOCK|TMUX|TMUX_TMPDIR")


# What every server the daemon starts begins with in its global environment, beyond
# server_env's own (the scratch dir, when advertised): the pane that starts a server is
# too early for any later set-environment to reach.
SERVER_EXTRA: dict[str, str] = {}


def safe_env() -> dict[str, str]:
    """The daemon's environment cut to what a tmux session may see (_SERVER_ENV)."""
    return {k: v for k, v in os.environ.items() if _SERVER_ENV.fullmatch(k)}


def server_env() -> dict[str, str]:
    """The environment new_session hands tmux — see _SERVER_ENV — with PATH taken from
    the user's LOGIN shell. The daemon's unit PATH is deliberately minimal, and a launcher
    runs via `sh -c` with whatever PATH the server holds, so without this an agent
    installed under nvm or ~/bin would be "not found" in a session started after a
    reboot, though it runs fine in one the user starts by hand. `exec env` rather than
    echoing $PATH, which fish would space-join; the LAST PATH= line wins, past anything
    the profile prints. If the shell fails, the scrubbed PATH stands."""
    env = {**safe_env(), **SERVER_EXTRA}
    venv = os.environ.get("VIRTUAL_ENV")
    if venv:
        dirs = env.get("PATH", "").split(os.pathsep)
        env["PATH"] = os.pathsep.join(d for d in dirs if d != os.path.join(venv, "bin"))
    try:
        out = subprocess.run([env.get("SHELL") or "/bin/sh", "-lc", "exec env"], env=env,
                             capture_output=True, text=True, timeout=5, check=True,
                             stdin=subprocess.DEVNULL).stdout
        paths = [line[5:] for line in out.splitlines() if line.startswith("PATH=")]
        if paths:
            env["PATH"] = paths[-1]
    except (OSError, subprocess.SubprocessError):
        logger.warning("Login shell did not report a PATH; the new tmux server gets the "
                       "daemon's", exc_info=True)
    return env | {"PATH": widened(env.get("PATH", ""))}


def new_session(name: str, cwd: str, command: str | list[str] | None = None, window: str = "",
                env: dict[str, str] | None = None, size: tuple[int, int] | None = None) -> str:
    """Create detached session `name` in `cwd` and return its first pane's id. Starts the
    tmux server if none is running (after a reboot, nothing else will), which is why this
    is the one tmux call with a scrubbed environment (server_env).

    Under systemd it also runs in its own transient scope: a server forked from this
    daemon would otherwise live in the daemon unit's cgroup, and the next
    `systemctl --user restart tmux-rc` would kill it along with every session in it.
    `command` (a configured launcher's) runs in the first window, as in new_window; None
    leaves tmux's default, the user's login shell. `env` is server_env() if the caller
    already has it. On a server already running, the command gets that server's PATH, where it
    was looked up, then `env`'s. `size` (columns, rows) sizes a session no client is attached
    to, which tmux would otherwise make 80x24; it becomes the session's default-size too."""
    scope = []
    if os.environ.get("INVOCATION_ID"):  # set by systemd for the units it runs
        # Absolute: _run resolves argv[0] on the login shell's PATH, which may lack it.
        if systemd_run := shutil.which("systemd-run"):
            scope = [systemd_run, "--user", "--scope", "--quiet", "--collect"]
        else:  # still start it: a session that dies on restart beats no session at all
            logger.warning("systemd-run not found: a tmux server started now lives in the "
                           "daemon's cgroup and dies on the next tmux-rc restart")
    # -E: on a server already running, the session takes its global environment as is,
    # rather than update-environment marking every variable env scrubbed (DISPLAY) removed.
    argv = ["new-session", "-d", "-E", "-P", "-F", "#{pane_id}", "-s", verbatim(name),
            "-c", verbatim(cwd)]
    if window:
        argv += ["-n", verbatim(window)]
    if size:
        argv += ["-x", str(size[0]), "-y", str(size[1])]
    env = server_env() if env is None else env
    if (path := _server_path()) is not None:
        env = {**env, "PATH": _extended(path, env.get("PATH", "").split(os.pathsep))}
    try:
        return _run([*argv, *_argv(command)], prefix=scope, env=env).strip()
    finally:
        _invalidate_server(_socket_key())


# OSC 8 hyperlink: ESC]8;params;URL(BEL|ESC\) LABEL ESC]8;;(BEL|ESC\). Terminals show
# only LABEL; a plain capture (no -e) drops the URL entirely.
# The OSC 8 grammar reads worse split across lines.
_OSC8 = re.compile(
    r"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]*)(?:\x07|\x1b\\)(.*?)\x1b\]8;;(?:\x07|\x1b\\)",
    re.DOTALL,
)
# Everything else escape-shaped, stripped after links are materialized: CSI (colors,
# cursor), other OSC, and single-char escapes.
_ANSI = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")


def _materialize_links(text: str) -> str:
    """Turn OSC 8 hyperlinks into markdown — '[label](url)' — so the URL terminals
    embed invisibly survives in plain text. Markdown because BOTH consumers know it:
    the LLM parser reads it natively, and the web linkifier collapses it back to a
    label-only anchor (terminal-like rendering, URL hidden). A label that already IS
    the url passes through bare."""

    def repl(m: re.Match) -> str:
        url, label = m.group(1), m.group(2)
        # Bare-URL labels pass through as-is (the linkifier catches them); anything
        # else keeps its href via markdown — including labels that merely CONTAIN a URL.
        return label if not url or label.strip() == url else f"[{label}]({url})"

    return _OSC8.sub(repl, text)


# SGR (style) sequences, inspected before _ANSI erases them. Agent TUIs render UNSENT
# text — the input-box draft after ❯, queued messages, ghost autocomplete/history
# suggestions — plus hints/borders/chrome distinguishably only by COLOR: faint (SGR 2)
# or a grayscale foreground (observed live in Claude Code: 38;5;239/244/246 chrome and
# borders, SGR 2 ghost suggestions, vs default/near-white 38;5;231 for real content).
# Stripping colors blinds the parser LLM to that difference, and it reports drafts as
# executed work. So for the LLM payload, dim runs are wrapped in ⟪dim⟫…⟪/dim⟫ markers
# (glyphs chosen for near-zero collision with pane text) that survive the ANSI strip.
_SGR = re.compile(r"\x1b\[([0-9;:]*)m")
DIM_OPEN, DIM_CLOSE = "⟪dim⟫", "⟪/dim⟫"
# C0 record/unit separators are inserted after capture, not terminal cells:
# a pane printing the readable label cannot impersonate this capture boundary.
VISIBLE_SCREEN = "\x1e[visible screen]\x1f"
# History rows a capture reaches above the screen by default: enough for the parser and
# the live frame, small enough to resend on every screen change. The live view pages
# further back on demand (capture_history).
LIVE_ROWS = 200
# A faint run sitting right after a prompt glyph in an EMPTY input box is the agent's
# greyed suggestion text (a placeholder) — categorically NOT the user's typed input,
# which renders near-white. Marking it distinctly stops every LLM path from reading the
# suggestion as a real, pending instruction. Glyphs: ❯ (U+276F, Claude Code) and › (Codex),
# each followed by a space (regular, or the non-breaking space Claude Code uses).
# _mark_dim merges a run across rows, and Claude's gray box border sits on both sides of
# that row, so live the row opens with the border's ⟪/dim⟫ and the run after the glyph
# goes on into the border below: the suggestion ends at the close or at its row's end.
# It is the rest of the row: a picker's highlighted row ("❯ 1. Apple") draws only its
# digit gray, and with the label after it that run is the option's number, left unmarked,
# since the parser reads a ⟪dim⟫ digit behind the ❯ as no digit and the menu as a cursor list.
PLACEHOLDER_OPEN, PLACEHOLDER_CLOSE = "⟪placeholder⟫", "⟪/placeholder⟫"
PROMPT_GLYPHS = "❯›"  # Claude Code (U+276F), Codex (U+203A)
_PROMPT_DIM = re.compile(
    "(?m)^((?:" + re.escape(DIM_CLOSE) + ")?[" + PROMPT_GLYPHS + r"][ \xa0]?)"
    + re.escape(DIM_OPEN) + "(.*?)(?:(" + re.escape(DIM_CLOSE) + r")(?=[ \t]*([^\s⟪])?)"
    + r"|([ \t]*)$)"
)


def _mark_placeholder(text: str) -> str:
    """Promote the dim run right after a prompt glyph to a ⟪placeholder⟫ run, reopening
    ⟪dim⟫ after it when the run carried on past the row; unmark it when its row goes on."""
    return _PROMPT_DIM.sub(lambda m: m[1] + m[2] if m[4] else m[1] + PLACEHOLDER_OPEN + m[2]
                           + PLACEHOLDER_CLOSE + ("" if m[3] else DIM_OPEN + m[5]), text)


def strip_dim(text: str) -> str:
    """Collapse a marked capture back to the plain text the phone renders."""
    text = _SIDE_PANEL_BLOCK.sub("", text)
    for a, b in ((DIM_OPEN, DIM_CLOSE), (PLACEHOLDER_OPEN, PLACEHOLDER_CLOSE)):
        text = text.replace(a, "").replace(b, "")
    return text.replace(VISIBLE_SCREEN + "\n", "").replace(VISIBLE_SCREEN, "")


_OPENS = (DIM_OPEN, PLACEHOLDER_OPEN)
_CLOSES = (DIM_CLOSE, PLACEHOLDER_CLOSE)
_MARKERS = _OPENS + _CLOSES
# A panel an agent TUI draws beside its conversation (Claude Code's file/changes list) is
# appended to every row by the capture, so the agent's message, its offers and questions
# read the panel too. split_side_panel moves it into its own block above the viewport,
# which strip_dim drops: the phone shows the conversation column only. It reads the raw
# capture, where escapes (OSC 8 links included) fill no cells, so columns are the screen's.
SIDE_PANEL = "\x1e[side panel]\x1f"
_SIDE_PANEL_BLOCK = re.compile(
    re.escape(SIDE_PANEL) + ".*?(?=" + re.escape(VISIBLE_SCREEN) + r"|\Z)", re.DOTALL)
_VERTICALS = "│┃║"
_JUNCTIONS = "".join(  # where a table's rule meets its column bar: ┬ ┼ ╇ ╬ …
    c for c in map(chr, range(0x2500, 0x2580)) if re.search(r"\b(?:UP|DOWN|VERTICAL)\b", n := (
        unicodedata.name(c, ""))) and ("HORIZONTAL" in n or ("LEFT" in n and "RIGHT" in n)))
_PANEL_MIN_ROWS = 3  # a bar on one or two rows of a sparse screen is output, not a panel
_CELL_RE = re.compile(_ANSI.pattern + "|.")
_TRAILING_BLANK = re.compile(r"[ \t]+(?=(?:" + _SGR.pattern + r"|[ \t])*$)")


# The watcher captures every pane every tick, nearly all unchanged, and reading a screen (here
# and in watcher._screen_print) walks it a character at a time: so the last readings are kept.
# More of them than a big fleet has panes, or the oldest would go just before its turn; only
# of a tick's captures, since the 800 rows a first summary reads would add up, read once.
SCREENS_KEPT = 256
SCREEN_MAX = 1 << 16  # bytes it holds: one emoji makes every character take four


def kept(read: Callable[..., str]) -> Callable[..., str]:
    cached = lru_cache(maxsize=SCREENS_KEPT)(read)

    @wraps(read)
    def look(screen: str, *args: int) -> str:
        return (cached if sys.getsizeof(screen) <= SCREEN_MAX else read)(screen, *args)
    return look


def _cell_width(ch: str) -> int:
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):  # marks, selectors, joiners
        return 0
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def text_width(text: str) -> int:
    """The screen cells plain `text` takes: VS16 widens the one-cell glyph before it."""
    col = last = 0
    for ch in text:
        width = _cell_width(ch)
        col += width + (ch == "\ufe0f" and last == 1)
        last = width or last
    return col


def _bars(row: str) -> dict[int, int]:
    """Screen column -> string index of each bar or junction in a raw row."""
    if row.isascii():
        return {}
    bars, col, last = {}, 0, 0
    for m in _CELL_RE.finditer(row):
        if m[0] in _VERTICALS + _JUNCTIONS:
            bars[col] = m.start()
        width = _cell_width(m[0]) if len(m[0]) == 1 else 0
        # VS16 asks for emoji presentation: tmux widens a one-cell glyph before it to two.
        col += width + (m[0] == "\ufe0f" and last == 1)
        last = width or last
    return bars


def _panel_halves(rows: list[str], bars, width: int, col: int) -> dict[int, tuple[str, str]] | None:
    """Each bar row's two sides at `col`, if that column divides a panel from the rest: a
    bar on most inked rows (three at least), right of the screen's middle (a line-number
    gutter is left of it), text on both sides, and no table's rule crossing it nor a bar
    closing the right side (a box or a table stays whole)."""
    at = [i for i, b in enumerate(bars) if col in b]
    if any(rows[i][bars[i][col]] in _JUNCTIONS for i in at) or len(at) < _PANEL_MIN_ROWS:
        return None
    if len(at) * 2 <= sum(bool(_ANSI.sub("", row).strip()) for row in rows) or col * 2 < width:
        return None
    halves = {i: (rows[i][: bars[i][col]], rows[i][bars[i][col] + 1 :]) for i in at}
    lefts, rights = ([_ANSI.sub("", h[k]).rstrip() for h in halves.values()] for k in (0, 1))
    closed = any(r.endswith(tuple(_VERTICALS)) for r in rights)
    return halves if any(lefts) and any(rights) and not closed else None


@kept
def split_side_panel(text: str, width: int) -> str:
    """Move a side panel out of the raw viewport rows into a SIDE_PANEL block above it,
    trying each column of bars, most common first (a gutter may tie with the panel's).
    `width` is the pane's, in cells."""
    head, mark, screen = text.rpartition(VISIBLE_SCREEN)
    if not mark or screen.isascii() or not any(v in screen for v in _VERTICALS):
        return text
    rows = screen.split("\n")
    bars = list(map(_bars, rows))
    counts = Counter(col for row in bars for col in row)
    halves = next(filter(None, (_panel_halves(rows, bars, width, col)
                                for col, _ in counts.most_common())), None)
    if not halves:
        return text
    for i, (left, right) in halves.items():  # the panel's styles stay, so later rows keep theirs
        rows[i] = _TRAILING_BLANK.sub("", left + "".join(m[0] for m in _SGR.finditer(right)))
    panel = "\n".join(_ANSI.sub("", _materialize_links(r)).rstrip() for _, r in halves.values())
    return f"{head}{SIDE_PANEL}\n{panel.strip(chr(10))}\n{mark}" + "\n".join(rows)


def _first_marker(s: str) -> tuple[int, str] | None:
    """(index, token) of the earliest whole ⟪…⟫ marker in s, or None."""
    hits = [(s.find(m), m) for m in _MARKERS if m in s]
    return min(hits) if hits else None


def tail_marked(text: str, max_chars: int) -> str:
    """Last <=max_chars of MARKED text, kept whole-marker clean for the LLM. A raw slice
    can split a ⟪dim⟫/⟪placeholder⟫ token or start inside a marked run; the marker TOKENS
    contain no newline, so cutting to a LINE boundary at/after the budget never splits one,
    then re-open the run if the kept tail begins inside one (a close precedes any open)."""
    if len(text) <= max_chars:
        return text
    # Drop whole leading lines while more than one remains over budget — a line-boundary
    # cut can't split a token (tokens are intraline, even if a marked RUN spans lines).
    lines = text.splitlines()
    while len(lines) > 1 and len("\n".join(lines)) > max_chars:
        lines.pop(0)
    cut = "\n".join(lines)
    # A single surviving line can still exceed the budget (a long wrapped capture line);
    # char-slice it rather than drop it to empty, then discard any leading marker fragment
    # the slice created — resync to the first WHOLE marker (a clean, marker-free head stays).
    if len(cut) > max_chars:
        cut = cut[-max_chars:]
        first = _first_marker(cut)
        # A ⟪ or ⟫ before the first whole marker means the slice began mid-token: drop that
        # fragment. No whole marker at all + a stray glyph ⇒ drop through it to clean text.
        head = cut[: first[0]] if first else cut
        if "⟪" in head or "⟫" in head:
            cut = cut[first[0] :] if first else cut[max(cut.rfind("⟪"), cut.rfind("⟫")) + 1 :]
    return _reopened(cut)


def _reopened(cut: str) -> str:
    """A tail of marked text that opens inside a marked run (a close comes before any
    open), re-opened with the matching open so the run stays balanced for the LLM."""
    first = _first_marker(cut)
    return _OPENS[_CLOSES.index(first[1])] + cut if first and first[1] in _CLOSES else cut


def _open_run(s: str) -> str:
    """The open marker of the run marked text `s` ends inside, else ""."""
    end, last = max((s.rfind(m), m) for m in _MARKERS)
    return last if end >= 0 and last in _OPENS else ""


def _balanced(before: str, cut: str) -> str:
    """A slice of marked text that follows `before`, opened in the run `before` ends inside
    and closed in the one it ends inside itself."""
    cut = _open_run(before) + cut
    return cut + _CLOSES[_OPENS.index(run)] if (run := _open_run(cut)) else cut


def _mark_dim(text: str) -> str:
    """Wrap faint/gray runs in DIM markers: a state machine over SGR codes, leaving
    every escape byte in place for _ANSI to strip afterwards."""
    out: list[str] = []
    faint = gray = marked = False
    pos = 0

    def emit(chunk: str) -> None:
        nonlocal marked
        # Flip the marker only at inked text — whitespace-only chunks inherit the
        # open state, so adjacent dim runs merge instead of spraying empty pairs.
        if (faint or gray) != marked and chunk.strip():
            out.append(DIM_CLOSE if marked else DIM_OPEN)
            marked = not marked
        out.append(chunk)

    for m in _SGR.finditer(text):
        emit(text[pos : m.start()])
        pos = m.end()
        codes = [int(c or 0) for c in m.group(1).replace(":", ";").split(";")]
        i = 0
        while i < len(codes):
            c = codes[i]
            if c == 0:
                faint = gray = False
            elif c == 2:
                faint = True
            elif c == 22:
                faint = False
            elif c in (38, 48, 58):  # extended fg/bg/underline: ;5;N or ;2;R;G;B —
                # consume the args so they can't be misread as style codes
                is256 = codes[i + 1 : i + 2] == [5]
                if c == 38:
                    n = codes[i + 2] if is256 and len(codes) > i + 2 else -1
                    gray = 232 <= n <= 250  # xterm grayscale ramp, up to mid-gray
                i += 2 if is256 else 4
            elif c == 39 or 30 <= c <= 37 or 91 <= c <= 97:
                gray = False  # default/basic colors replace a gray fg
            elif c == 90:
                gray = True  # bright black IS gray
            i += 1
    emit(text[pos:])
    s = "".join(out)
    if marked:
        # Close after the last ink, not after trailing whitespace/newlines — a marker
        # at the very end would shield them from capture_pane's trailing-\n rstrip — and
        # before an empty screen's boundary, whose separators str.rstrip() takes for space.
        head, mark, screen = s.rpartition(VISIBLE_SCREEN)
        body = (head if mark and not screen.strip() else s).rstrip()
        s = body + DIM_CLOSE + s[len(body) :]
    return s


# Agent windows run hundreds of rows tall so the browser can scroll an app that keeps no
# tmux history, and then the whole screen reads as current: old, answered turns included.
# For the parser only the last VIEWPORT_ROWS inked rows down to the last one are labeled
# the visible screen; the rows above it are relabeled history, and the model still reads
# some of them (llm_view): it writes better headlines with context than from a crop. Blank
# rows count for nothing: Claude Code pins its input box to the window's bottom, and the
# empty rows it leaves above must not push the reply just written into history.
VIEWPORT_ROWS = 150
# The parser reads the visible screen whole and the HISTORY_ROWS inked rows above it.
# History is context for the headline and for an ask that starts just above the screen, not
# the live screen. A fixed allowance, rather than topping every screen up to 200 rows: that
# gave a 52-row window three times a tall window's history, and a screen of wrapped lines
# more than one of short ones, read again in each of a read's frames. Fifty is what a tall
# window's 150-row viewport left. Rows are counted as captured, a wrapped line as one: the
# cut is for cost, and agent TUIs hard-wrap their output.
HISTORY_ROWS = 50
# Past the cut, the current turn's first TURN_ROWS inked rows go too: the row the user sent
# and the start of the reply, where an agent puts the ask or the PR it opened before a long
# audit or test log. The log's middle is what the cut drops; the whole turn would keep a
# running command's output whole, which is most of a tall pane's reads.
TURN_ROWS = 20


def llm_view(text: str, turn: int = 0) -> str:
    """A marked capture as the model reads it: the history above the VISIBLE_SCREEN
    boundary cut to its last HISTORY_ROWS inked rows, and above them the first TURN_ROWS of
    a current turn begun `turn` inked rows above the boundary. A row is inked by its text,
    not its style markers. A side panel above the screen goes whole, uncounted, as does a
    capture without a boundary, which is all screen."""
    head, mark, screen = text.rpartition(VISIBLE_SCREEN)
    head, panel, side = head.rpartition(SIDE_PANEL)
    head, side = (head, side) if panel else (side, "")
    rows = head.split("\n")
    inked = [i for i, row in enumerate(rows) if strip_dim(row).strip()]
    room, start, opening = HISTORY_ROWS, len(inked) - min(turn, len(inked)), ""
    if start + TURN_ROWS >= len(inked) - room:  # the turn's opening reaches the cut: no gap
        room = max(room, len(inked) - start)
    else:
        cut = rows[inked[start]:inked[start + TURN_ROWS - 1] + 1]
        opening = _balanced("\n".join(rows[:inked[start]]), "\n".join(cut)) + "\n"
    if len(inked) <= room:
        return text
    kept = "\n".join(rows[inked[-room]:])
    return opening + _reopened(kept + panel + side + mark + screen)


@kept
def _bottom_viewport(out: str, width: int) -> str:
    """Move the VISIBLE_SCREEN boundary down to VIEWPORT_ROWS inked rows above the last,
    counted in the physical rows a -J-joined line wrapped across at `width` cells."""
    head, mark, screen = out.rpartition(VISIBLE_SCREEN)
    if not mark:
        return out
    rows = screen.split("\n")  # rows[0] ends the boundary's own line
    if width > 0 and sum(-(-(len(r) if r.isascii() else len(r) * 2) // width)
                         for r in rows[2:]) < VIEWPORT_ROWS:
        return out
    last = max((i for i, row in enumerate(rows) if _ANSI.sub("", row).strip()), default=0)
    cut, height = last + 1, 0
    while cut > 1 and height < VIEWPORT_ROWS:
        cut -= 1
        height += -(-sum(map(_cell_width, _ANSI.sub("", rows[cut]).rstrip())) // width)
    if cut < 2:
        return out
    return "\n".join([head + "\n".join(rows[1:cut]), mark, *rows[cut:]])


def capture_pane(pane_id: str, lines: int = LIVE_ROWS, mark_dim: bool = False,
                 *, pane: Pane | None = None) -> str:
    """Current visible text of a pane, most recent `lines` rows. `-p` prints to
    stdout, `-J` joins wrapped lines so long lines aren't split mid-word, `-e` keeps
    escape sequences so OSC 8 hyperlinks can be materialized before the rest are
    stripped. `mark_dim` (LLM-bound captures) labels the history/viewport boundary and
    re-encodes faint/gray runs as ⟪dim⟫ markers before stripping colors; phone-facing
    snapshots skip it. The live view keeps colors instead: see capture_live. When
    `pane` is given and its `secret` cache is empty, a quiet-reader password-prompt
    check rides the same tmux command queue so stable reads whose batched result can
    be reused spawn no extra tmux subprocess (a fresh cursor-row check runs only when
    post-capture checks cannot already rule out a prompt — restored echo caches False
    immediately — and the batched row cannot be reused)."""
    args, finish = _capture_plan(pane_id, lines, mark_dim, pane)
    return finish(_run(args))


# tmux refuses a command line over 16 KB once packed ("command too long"), about 8 bytes an
# argument on top of its text: a batch stays under it.
COMMAND_BYTES = 14_000


def capture_panes(panes: Sequence[Pane | str], lines: int = LIVE_ROWS,
                  mark_dim: bool = False) -> dict[str, str]:
    """capture_pane for many panes (each with its password-prompt check, given a Pane), in
    as few tmux processes as fit the command-line limit (a fork per pane was most of a big
    fleet's tmux load). A pane that closed mid-batch stops that process's queue: the panes
    before it are answered, the rest are left out for the caller to read alone, as is
    every pane of a batch that fails otherwise."""
    batches: list[list[tuple[str, list[str], Callable[[str], str]]]] = [[]]
    size = 0
    for pane in panes:
        pane_id = pane.id if isinstance(pane, Pane) else pane
        args, finish = _capture_plan(pane_id, lines, mark_dim,
                                     pane if isinstance(pane, Pane) else None)
        cost = sum(len(a) + 9 for a in args) + 80  # and its separator
        if batches[-1] and size + cost > COMMAND_BYTES:
            batches.append([])
            size = 0
        batches[-1].append((pane_id, args, finish))
        size += cost

    def run(batch: list[tuple[str, list[str], Callable[[str], str]]]) -> dict[str, str]:
        sep = os.urandom(16).hex()
        try:
            out = _run([a for _, args, _ in batch
                        for a in (*args, ";", "display-message", "-p", sep, ";")][:-1])
        except subprocess.CalledProcessError as e:
            out = e.output or ""
        except (OSError, ValueError):  # undecodable text, say: each pane is read alone
            return {}
        done = {}
        for (pane_id, _, finish), part in zip(batch, out.split(sep + "\n")[:-1], strict=False):
            with suppress(ValueError, IndexError):  # a malformed answer: read alone
                done[pane_id] = finish(part)
        return done
    return {k: v for batch in batches if batch for k, v in run(batch).items()}


def _capture_plan(pane_id: str, lines: int, mark_dim: bool,
                  pane: Pane | None) -> tuple[list[str], Callable[[str], str]]:
    """capture_pane's tmux commands, and what turns their output into its text."""
    nonce = os.urandom(16).hex()  # tmux <3.5 vis-escapes C0 in display-message.
    args = (_marked_args(pane_id, lines, nonce) if mark_dim
            else ["capture-pane", "-p", "-J", "-e", "-t", pane_id, "-S", f"-{lines}"])
    prompt_nonce = ""
    before: tuple[bool, bool, int | None] | None = None
    check_secret = isinstance(pane, Pane) and pane.id == pane_id and "secret" not in pane.__dict__
    if check_secret:
        # Piggyback the cursor-row capture only when a cheap local foreground sample
        # (tcgetpgrp or Linux /proc) is available — never spawn `ps` for it.
        before = _tty_state(pane.tty, pane.pid)
        if before and before[0] and before[2] is not None:
            prompt_nonce = os.urandom(16).hex()
            args = [*args, ";", "display-message", "-p", prompt_nonce,
                    ";", *_prompt_capture_args(pane_id)]

    def finish(out: str) -> str:
        if check_secret:
            out = _note_secret(pane, out, prompt_nonce, before)
        if mark_dim:
            return _marked(out, nonce)
        return _ANSI.sub("", _materialize_links(out)).rstrip("\n")
    return args, finish


def _note_secret(pane: Pane, out: str, prompt_nonce: str, before) -> str:
    """Cache Pane.secret from a capture (and the cursor row it carried, if it did): the
    capture's own output back, without that row."""
    prompt_out: str | None = None
    if prompt_nonce:
        head, sep, tail_out = out.rpartition(f"{prompt_nonce}\n")
        if sep:
            out, prompt_out = head, tail_out
    after = _tty_state(pane.tty, pane.pid)
    if not after:
        pane.__dict__["secret"] = False
        pane.__dict__["secret_state"] = None
    elif not after[0]:
        pane.__dict__["secret"] = False
        pane.__dict__["secret_state"] = False
    elif prompt_out is not None and after == before:
        quiet = after[1] or after[2] != int(pane.pid)
        val = quiet and _prompt_line(prompt_out, pane.tty)
        pane.__dict__["secret"] = val
        pane.__dict__["secret_state"] = val
    return out


def _marked_args(pane_id: str, lines: int, nonce: str) -> list[str]:
    """capture_pane(mark_dim=True)'s tmux command list, for _marked to read."""
    capture = ["capture-pane", "-p", "-J", "-e", "-t", pane_id]
    # Split in tmux's physical row coordinates BEFORE -J joins wrapped rows.
    # One command queue captures both regions; no second-process resize race.
    # -E -1 with no history clamps to row zero, so that capture is dropped below.
    # (Not if-shell: its parsed command string leaks in tmux <3.8, like run-shell -C.)
    return ["display-message", "-p", "-t", pane_id, "#{history_size}",
            ";", *capture, "-S", f"-{lines}", "-E", "-1",
            ";", "display-message", "-p", nonce,
            ";", *capture, "-S", "0",
            ";", "display-message", "-p", "-t", pane_id,
            "#{e|-|:#{cursor_y},#{pane_height}} #{pane_width} #{alternate_on}"]


def _marked(out: str, nonce: str) -> str:
    """The text of _marked_args's output `out`, as capture_pane(mark_dim=True) returns it."""
    size, _, out = out.partition("\n")
    out = out if size != "0" else out[out.find(nonce):]
    out = out.replace(nonce, VISIBLE_SCREEN, 1)
    # The cursor on a blank row below all output ends the text in one empty row, so
    # the classifier can tell a prompt still awaiting input from one answered above.
    out, cursor = out.rstrip("\n").rsplit("\n", 1)  # its row minus the height, the width
    cursor, width, *alt = cursor.split()  # and whether the alternate screen is up
    # Both add or move rows above the viewport only: the cursor's offset still holds.
    out = split_side_panel(_bottom_viewport(out, int(width)), int(width))
    tail = "\n" * (not _ANSI.sub("", "".join(out.split("\n")[int(cursor):])).strip())
    out = _ANSI.sub("", _mark_placeholder(_mark_dim(_materialize_links(out))))
    # Squeezed last, past all row math, by the rule of keptRows (web/terminal.js).
    return (re.sub("\n\n\n+", "\n\n", out) if alt == ["1"] else out).rstrip("\n") + tail


_PANE_ID = re.compile(r"%[0-9]+")


# The oldest rows tmux keeps, up to 64 (all of a shorter history): their hash is part of the
# row numbering's identity (capture_rows), since trimming at the history limit replaces them.
# tmux keeps no trim count, so this is the best signal there is: it misses a trim only when
# the 64 rows a trim exposes repeat the 64 it dropped, row for row (the limit's tenth apart).
_OLDEST_FMT = "#{?#{e|<:#{history_size},64},-1,#{e|-|:63,#{history_size}}}"
_OLDEST_ARGS = ("-S", "-", "-E", _OLDEST_FMT)


def _check_pane_id(pane_id: str) -> None:
    if not _PANE_ID.fullmatch(pane_id):
        raise subprocess.CalledProcessError(1, ["capture-pane", "-t", pane_id])


def capture_rows(pane_id: str, start: str, end: str = "", then: Sequence[str] = (),
                 ) -> tuple[str, int, bool, str]:
    """Colored rows (raw SGR, OSC 8 links materialized) from tmux row `start` to `end`
    (0 is the screen's first row, negative is history; either may be a tmux format
    expression), with the pane's history size, whether the alternate screen is up, and
    `screen`: a key that changes whenever history rows are renumbered. That is a width
    change (reflow), a switch of screen, or trimming at the history limit, which drops the
    oldest rows (and can refill to the same size between two looks, so a size alone can't
    tell). `then` is more tmux command arguments, whose output follows the rows.

    The commands go to tmux as one `;`-separated command list, run in one queue, so no
    output can land between working out the range, capturing it and reading the size. That
    is what lets a client address history by absolute row (see capture_history). Anything
    but a pane id is refused (as a missing pane: the same 404 the callers already give).
    Not run-shell -C or if-shell: tmux < 3.8 leaks each command string they parse."""
    _check_pane_id(pane_id)
    meta_fmt = "#{history_size} #{pane_width} #{alternate_on}"
    nonce = os.urandom(16).hex()
    args: list[str] = [
        "display-message", "-p", "-t", pane_id, meta_fmt, ";",
        "capture-pane", "-p", "-J", "-t", pane_id, *_OLDEST_ARGS, ";",
        "display-message", "-p", nonce, ";",
        "capture-pane", "-p", "-J", "-e", "-t", pane_id, "-S", start,
        *(("-E", end) if end else ()),
    ]
    if then:
        args.extend((";", *then))
    out = _materialize_links(_run(args))
    meta, _, out = out.partition("\n")  # the size first: rows can't end it early
    oldest, _, text = out.partition(f"{nonce}\n")
    size, width, alt = map(int, meta.split())
    oldest = hashlib.md5(oldest.encode()).hexdigest()[:8]
    return text, size, bool(alt), f"{width}{'a' * alt}.{oldest}"


def capture_live(pane_id: str) -> tuple[str, int, str]:
    """The live view's frame (docs/design/live-view.md): the screen plus LIVE_ROWS of
    history, raw SGR for the client to colorize, trailing blank rows dropped. Also the
    absolute row its first line is (0 = the oldest history row kept), which is where the
    client pages back from, and `screen` (capture_rows), which changes whenever rows are
    renumbered, so the client knows to drop the rows it holds.

    On the alternate screen the history above belongs to whatever ran before the app, and
    scrolling up past the top reaches the app's own history instead (the wheel), so the
    frame then reports top 0: nothing earlier to load."""
    text, size, alt, screen = capture_rows(pane_id, f"-{LIVE_ROWS}")
    return text.rstrip("\n"), 0 if alt else max(0, size - LIVE_ROWS), screen


def frame_id(text: str, top: int, screen: str) -> str:
    """The live frame's identity: what the client holds, so it can tell a new frame.
    The geometry is in it because a reflow can renumber history rows while the joined text
    stays the same, and the client must hear of that to drop the rows it holds."""
    return hashlib.md5(f"{top} {screen}\n{text}".encode()).hexdigest()


def capture_history(pane_id: str, before: int, lines: int) -> tuple[str, int, bool, str]:
    """Rows [before - lines, before) by absolute row, the first one's index, whether the
    last row's line wraps on into row `before`, and the `screen` key they were numbered
    under (the client drops them if it isn't the one its rows were). Counting from the
    oldest row means new output, which only adds rows at the bottom, never moves a row a
    client already holds, so its cached chunks stay valid. Blank rows are content here
    (they sit between output), so nothing is stripped.

    -J joins wrapped rows only inside one capture, so a line tmux wrapped across `before`
    comes back in two pieces, the rest at the top of the next chunk or frame. The client
    rejoins them (a long URL must stay one link), and needs to know where: -J prints the
    two boundary rows as one line exactly when the first wraps into the second."""
    start = max(0, before - lines)
    row = "#{{e|-|:{},#{{history_size}}}}".format
    if start >= before:
        _check_pane_id(pane_id)
        return "", start, False, ""  # nothing above the oldest row: tmux isn't asked
    nonce = os.urandom(16).hex()
    then = ["display-message", "-p", nonce, ";",
            "capture-pane", "-p", "-J", "-t", pane_id,
            "-S", row(before - 1), "-E", row(before)]
    text, _, _, screen = capture_rows(pane_id, row(start), row(before - 1), then)
    text, _, edge = text.rpartition(f"{nonce}\n")
    return text.removesuffix("\n"), start, edge.count("\n") == 1, screen


# tmux's client<->server transport caps one message at 16KB (imsg MAX_IMSGSIZE), so a
# single send-keys with a big literal — a pasted meeting transcript — fails outright
# (user hit it: 30KB paste, CalledProcessError, 500 to the phone). Send literals in
# chunks comfortably under the cap; tmux delivers back-to-back send-keys in order, so
# the pane's app sees one continuous paste. The cap is in BYTES (framing included), so
# chunks are measured in UTF-8 bytes — 4000 characters of emoji is ~16KB — and a slice
# must never land inside a multi-byte code point.
_SEND_CHUNK_BYTES = 4000
# A composer's draft goes in as a PASTE instead (send_keys(paste=True)): loaded into a
# one-shot buffer over stdin, which has no such cap, and written with `paste-buffer -r -p`
# (-r keeps a LF a LF), which wraps it in bracketed-paste marks when the app asked for
# them. Typed, a draft left the app to guess where a paste ends, and Codex guesses by
# watching for the next key: each 1KB read of fast-arriving characters became a
# "[Pasted Content 1024 chars]" placeholder, and the tail stayed held in its paste-burst
# buffer until the next key arrived. That next key was our Return, which flushed the tail
# and was eaten as part of it, so a long reply (an auth code pasted from the phone) sat
# unsent and took two more Returns by hand. No settle helps: the burst does not end on a
# timer, only on the next key. With the marks, the paste ends where it says it ends and
# the Return after it is a keystroke.
#
# Keystrokes stay on `send-keys -l`: a typed key, a menu's shortcut digit or a Vim motion
# must arrive as a key, which a marked paste is not, and must reach tmux's own copy mode
# when it is up, which `paste-buffer` bypasses.
#
# Pause between the typed text and the Return that submits it.
#
# Agent TUIs take multi-line input, so they must decide whether a Return is "submit" or
# "newline in what I am typing". They decide it by TIMING: bytes arriving in a fast burst
# are a paste, and a Return inside a paste is a literal newline. Bracketed-paste marks
# (above) settle that for an app that asks for them; one that doesn't sees our text and
# our Return as one burst, and the Return becomes a newline — the message sits composed in
# the input box, unsent, and nothing reports an error because tmux delivered every byte.
#
# Observed from the phone, before the marks: tapping an answer to a codex approval prompt
# left the text in the input line with the composer reporting "Sent". The wait ends the
# burst, so the Return afterwards arrives as its own keystroke.
#
# Paid once per send, and only for literal text that asks for a Return — key-name sends
# (Escape, C-c, arrows) are single keystrokes with no paste to escape and skip it.
def _enter_settle_seconds() -> float:
    try:
        value = float(os.environ.get("TMUXRC_ENTER_SETTLE_S", "0.3"))
    except ValueError:
        logger.warning("Invalid TMUXRC_ENTER_SETTLE_S; using 0.3 seconds")
        return 0.3
    if not math.isfinite(value):
        logger.warning("Non-finite TMUXRC_ENTER_SETTLE_S; using 0.3 seconds")
        return 0.3
    if value < 0:
        logger.warning("Negative TMUXRC_ENTER_SETTLE_S; disabling the delay")
        return 0.0
    return value


_ENTER_SETTLE_S = _enter_settle_seconds()
# One logical send now spans several tmux commands (chunks, the settle, the Return), and
# concurrent callers (asyncio.to_thread in live.py, parallel HTTP handlers) must not
# interleave mid-paste.
#
# Weak values retire unused locks without replacing a lock held by a sender/waiter.
# Every caller keeps a strong reference for its entire `with` block.
_send_locks = weakref.WeakValueDictionary()
_send_registry_lock = threading.Lock()
_last_paste: dict[str, tuple[str, float]] = {}
_paste_lock = threading.Lock()
_LAST_PASTE_MAX = 256


def _pane_lock(pane_id: str):
    with _send_registry_lock:
        lock = _send_locks.get(pane_id)
        if lock is None:
            lock = threading.RLock()
            _send_locks[pane_id] = lock
        return lock


class PaneChangedError(RuntimeError):
    """Delivery stopped because the original pane can no longer be identified."""


class PasswordPromptError(PaneChangedError):
    """Text refused because the pane is at a password prompt: send_keys would put it in
    argv, and its callers in the audit trail. A password goes only through send_secret."""


AT_PASSWORD = "The pane is asking for a password: use the password field."
# Keys that may reach a password prompt by name: they abandon or submit it, and type
# nothing. Any other name could type (tmux sends an unknown name as its text).
PROMPT_KEYS = frozenset({"Enter", "Escape", "C-c", "C-d", "C-u"})


def at_password_prompt(pane_id: str, *, unknown: bool = True) -> bool:
    """Read fresh, for the send lock's holder (see Pane.secret). An unreadable tty reads
    as `unknown`, which each caller sets to fail closed: True for plain text, which
    might be a password, and False for a password, which needs the prompt confirmed."""
    try:
        tty, pid = _run(["display-message", "-p", "-t", pane_id, "#{pane_tty} #{pane_pid}"]).split()
        return _password_prompt(pane_id, tty, pid)
    except _UNREADABLE:
        return unknown


def check_pane(pane_id: str, expected: str | None) -> None:
    if expected is None or pane_pid(pane_id) != expected:
        raise PaneChangedError(
            "Pane changed or disappeared; delivery stopped. Check the terminal before retrying."
        )


@contextmanager
def send_transaction(pane_id: str):
    """Serialize a complete composer delivery; uploads finish BEFORE taking this lock."""
    with _pane_lock(pane_id):
        identity = pane_pid(pane_id)
        if identity is None:
            raise PaneChangedError("Pane disappeared before delivery.")
        yield identity


# One look at a pane asks after its processes from several places: its tree is walked for
# Claude, for Codex, for the account's environment, about four reads for every distinct
# one. Inside proc_pass() a process's command line, name, environment and children are read
# once; stat is always read afresh, since its foreground group is what tells an answered
# password prompt. A pass is one thread's: one pane's look, or one usage poll, so a process
# that exits during it is seen gone on the next look, as it is if it exits just after.
_pass = threading.local()  # .seen: this thread's pass, never inherited by a thread it starts
_STEADY = ("cmdline", "comm", "environ", "task/")


@contextmanager
def proc_pass():
    """Share proc_read's steady reads for the rest of this block, on this thread."""
    outer, _pass.seen = getattr(_pass, "seen", None), {}
    try:
        yield
    finally:
        _pass.seen = outer


def in_proc_pass(fn: Callable, *args):
    """fn(*args) in a pass of its own: a pool job's."""
    with proc_pass():
        return fn(*args)


def proc_read(pid: int | str, name: str) -> str:
    """/proc/<pid>/<name>, or "" if the process is gone, unreadable, or there's no /proc."""
    if (seen := getattr(_pass, "seen", None)) is not None and name.startswith(_STEADY):
        if (key := (str(pid), name)) not in seen:
            seen[key] = _proc_read(pid, name)
        return seen[key]
    return _proc_read(pid, name)


def _proc_read(pid: int | str, name: str) -> str:
    try:
        with open(f"/proc/{pid}/{name}", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def proc_stat(pid: int | str) -> list[str]:
    """/proc/<pid>/stat fields from the state on (field 3), so field N is [N - 3]: [2] the
    process group, [5] the terminal's foreground group, [19] the start time. Empty if the
    process is gone. Counted from the last ")": the command name may hold spaces."""
    return proc_read(pid, "stat").rpartition(")")[2].split()


def running_pane(running: dict, birth: str | None = None) -> str | None:
    """A running agent session's pane in THIS tmux server, or None. Its %N (agent-history's
    `running`) comes from whatever server the agent ran under, so it counts only if that
    pane's process here is an ancestor of the agent's pid. `birth`, that process as the
    watcher last saw it, saves asking tmux where it still holds."""
    pane, pid = running.get("tmux_pane"), running.get("pid")
    if not (pane and isinstance(pid, int)):
        return None
    above = {str(p) for p in ancestors(pid)}
    return pane if birth in above or pane_pid(pane) in above else None


def started_at(ticks: str) -> float:
    """The wall-clock time of a /proc start time (proc_stat's [19], ticks after boot)."""
    with open("/proc/stat") as f:
        btime = next(int(line.split()[1]) for line in f if line.startswith("btime "))
    return btime + int(ticks) / os.sysconf("SC_CLK_TCK")


INTERPRETERS = ("bun", "node")  # an agent installed through npm or bun runs as one
SHELLS = frozenset({"bash", "zsh", "fish", "sh"})


def is_interpreter(cmd: str) -> bool:
    """Whether `cmd` is a runtime (bun, node, python/python3/python3.x) that may host an agent."""
    return cmd in INTERPRETERS or cmd == "python" or cmd.startswith("python3")


def program(pid: int | str) -> str:
    """The program a process runs (_program), from /proc."""
    # an empty value counts
    return _program(proc_read(pid, "cmdline").removesuffix("\0").split("\0"))


def _program(argv: list[str]) -> str:
    """The program a command line runs: its argv[0], or the script or -m module an interpreter
    runs. bun/node: the word after it. Python: past its own switches, which may share a
    dash and take their value attached or as the next word (-umfreehand, -W ignore); inline
    -c code names no program, so the interpreter stands."""
    cmd = os.path.basename(argv[0])
    if cmd in INTERPRETERS:
        return os.path.basename(argv[1]) if len(argv) > 1 else cmd
    args = argv[1:] if is_interpreter(cmd) else []
    while args and args[0].startswith("-"):
        opt = args.pop(0)
        if opt in ("-", "--"):  # a script on stdin names none; after -- comes the script
            return os.path.basename((args if opt == "--" and args else argv)[0])
        if opt == "--check-hash-based-pycs":  # Python's one long switch with a value
            args = args[1:]
        flags = "" if opt.startswith("--") else opt[1:]
        cut = next((i for i, f in enumerate(flags) if f in "cmWX"), None)
        if cut is None:
            continue
        value = flags[cut + 1:] or (args.pop(0) if args else "")
        if flags[cut] in "cm":
            return value if flags[cut] == "m" and value else os.path.basename(argv[0])
    return os.path.basename((args or argv)[0])


def ancestors(pid: int):
    """pid, its parent, and so on up, read from /proc; stops at init or a gone process."""
    while pid > 1:
        yield pid
        try:
            pid = int(proc_stat(pid)[1])
        except (ValueError, IndexError):
            return


def processes(pid: int | str, limit: int = 64):
    """`pid` and its descendants, at most `limit` of them (bounds a pathological tree)."""
    todo = [str(pid)]
    for _ in range(limit):
        if not todo:
            return
        p = todo.pop()
        yield p
        todo += proc_read(p, f"task/{p}/children").split()


def pane_pid(pane_id: str) -> str | None:
    """The PID of the process in `pane_id`, or None if the pane is gone.

    One cheap display-message, used to tell a pane apart from a DIFFERENT pane that has
    since inherited its id — the same job Pane.pid does in the watcher, for the same
    reason stated there: tmux recycles "%N" when panes close, so the id alone is not a
    durable identity."""
    try:
        return _run(["display-message", "-p", "-t", pane_id, "#{pane_pid}"]).strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None  # no such pane (or tmux) any more


def cursor(pane_id: str) -> tuple[str, int, str, str] | None:
    """The pane's foreground command, its cursor's column, its row's text before it, and
    the screen's text from it on, led by the row above when the cursor's row continues it
    (a wrapped line); or None if the pane is gone. At a shell, the column and the text
    before it are the prompt (which one: a continuation's differs) plus what is typed
    before the cursor on its row, and the text after is what else is typed."""
    nonce = os.urandom(16).hex()
    try:
        head, _, rest = _run([
            "display-message", "-p", "-t", pane_id,
            "#{pane_current_command} #{cursor_x} #{e|+:#{cursor_y},#{history_size}}",
            ";", "capture-pane", "-p", "-J", "-t", pane_id,
            "-S", "#{e|-|:#{cursor_y},1}", "-E", "#{cursor_y}",
            ";", "display-message", "-p", nonce,
            ";", "capture-pane", "-p", "-t", pane_id, "-S", "#{cursor_y}"]).partition("\n")
        command, x, above = head.rsplit(None, 2)  # above: any row above the cursor's
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
    joined, _, rows = rest.partition(f"{nonce}\n")
    row = rows.partition("\n")[0]
    at = col = 0  # the column counts cells, a wide character two
    while at < len(row) and col < int(x):
        col, at = col + _cell_width(row[at]), at + 1
    wrapped = int(above) and joined.count("\n") < 2
    return command, int(x), row[:at], (joined if wrapped else "") + rows[at:]


def pane_dead(pane_id: str) -> bool:
    """Whether the pane's process has exited while tmux keeps the pane (remain-on-exit),
    which still reports the old pane_pid."""
    try:
        return _run(["display-message", "-p", "-t", pane_id, "#{pane_dead}"]).strip() == "1"
    except (OSError, subprocess.CalledProcessError):
        return False  # gone altogether: pane_pid says so


def before_send(pane_id: str, callback: Callable[[], None]) -> None:
    """Linearize a quick state change with every send targeting this pane."""
    with _pane_lock(pane_id):
        callback()


def _settle_before_return(pane_id: str) -> None:
    """Check the pasted-to pane's identity even if its paste has already settled."""
    with _paste_lock:
        paste = _last_paste.get(pane_id)
    if paste is None:
        return
    identity, at = paste
    check_pane(pane_id, identity)
    remaining = _ENTER_SETTLE_S - (time.monotonic() - at)
    if remaining > 0:
        time.sleep(remaining)
        check_pane(pane_id, identity)


def send_keys(
    pane_id: str, keys: str, enter: bool = True, literal: bool = True,
    *, expected_pid: str | None = None, guard: Callable[[], None] | None = None,
    paste: bool = False,
) -> None:
    """Send `keys` to a pane. When `literal` (default), text is sent with `-l` so it
    isn't interpreted as tmux key names — for typed answers, chunked under tmux's
    message-size cap (see _SEND_CHUNK_BYTES). `paste` sends it as one bracketed paste
    instead, for a composer's draft (see the notes there). When not literal, `keys` is
    a tmux key-name like "Escape", "Up", or "C-c", sent as that key. `enter` appends a
    Return (only meaningful for literal text).

    `pane_id` must already be a resolved pane id — see _send_locks. When supplied,
    `expected_pid` binds the complete send transaction to that pane incarnation.
    `guard`, when present, runs only after the per-pane send lock is held."""
    with _pane_lock(pane_id):
        if expected_pid is not None:
            check_pane(pane_id, expected_pid)
        if (keys if literal else keys not in PROMPT_KEYS) and at_password_prompt(pane_id):
            raise PasswordPromptError(AT_PASSWORD)
        if guard is not None:
            guard()  # last before delivery: its capture is as fresh as tmux allows
        if literal:
            identity = expected_pid if keys and expected_pid is not None else (
                pane_pid(pane_id) if keys else None
            )
            if keys and identity is None:
                raise PaneChangedError("Pane disappeared before delivery.")
            b, i = keys.encode(), 0
            # An empty literal is not a paste — it is how both composers ask for a bare
            # submit once their text has gone out in earlier requests. Sending it would be
            # a tmux call that types nothing, and STAMPING it would be worse: it would
            # restart the paste clock and make the Return below wait the whole window
            # again, discarding the elapsed-time measurement at the one call that exists
            # purely to be measured. Skipping both leaves the real last chunk's time in
            # place, which is what the Return should be judged against.
            while i < len(b):
                j = min(i + _SEND_CHUNK_BYTES, len(b))
                while j < len(b) and b[j] & 0xC0 == 0x80:  # back off a split code point
                    j -= 1
                if paste:  # in one piece: stdin has no size cap (see _paste)
                    _paste(pane_id, keys, lambda: check_pane(pane_id, identity), "-r", "-p")
                    j = len(b)
                else:
                    check_pane(pane_id, identity)
                    _run(["send-keys", "-t", pane_id, "-l", "--",
                          _literal(b[i:j].decode())])
                # Per chunk, not once at the end: if a later chunk raises, the bytes
                # already delivered are in the pane and a paste really did happen, so a
                # Return arriving after that failure still has a burst to clear. Stamping
                # only after the last chunk would leave the half-delivered draft looking
                # as though nothing had been typed. The final chunk still sets the time
                # the Return below is judged against.
                with _paste_lock:
                    _last_paste[pane_id] = (identity, now := time.monotonic())
                    if len(_last_paste) > _LAST_PASTE_MAX:
                        for dead in [k for k, (_, at) in _last_paste.items()
                                     if now - at > _ENTER_SETTLE_S]:
                            del _last_paste[dead]
                i = j
        else:
            # A Return asked for by NAME is a submit like any other, and the live tools
            # can produce exactly that: the model may return type_in_pane(press_enter=
            # false) and press_key("Enter") in ONE response, which we execute back to
            # back with no round trip between them. So it has to clear the paste window
            # too. Every other key name is a lone keystroke and waits for nothing.
            if keys == "Enter":
                _settle_before_return(pane_id)
            if expected_pid is not None:
                check_pane(pane_id, expected_pid)
            _run(["send-keys", "-t", pane_id, "--", keys])
        if enter and literal:
            # Let the paste burst end before the Return, or it is read as a newline
            # rather than a submit (see _ENTER_SETTLE_S). Inside the lock deliberately:
            # an interleaved send during the gap would put another caller's text in the
            # box we are about to submit.
            _settle_before_return(pane_id)
            if expected_pid is not None:
                check_pane(pane_id, expected_pid)
            _run(["send-keys", "-t", pane_id, "Enter"])


def send_prefix(
    pane_id: str, *, expected_pid: str | None = None, guard: Callable[[], None] | None = None,
) -> None:
    """Send the target pane's current tmux prefix (`send-prefix -t`), respecting per-session
    prefix overrides and never guessing a C-b fallback when options cannot be read."""
    with _pane_lock(pane_id):
        if expected_pid is not None:
            check_pane(pane_id, expected_pid)
        if at_password_prompt(pane_id):
            raise PasswordPromptError(AT_PASSWORD)
        if guard is not None:
            guard()
        if expected_pid is not None:
            check_pane(pane_id, expected_pid)
        _run(["send-prefix", "-t", pane_id])


def send_secret(pane: Pane, secret: str) -> None:
    """Answer `pane`'s password prompt with `secret` and submit it. The secret goes in
    on tmux's stdin (`load-buffer -`), never argv, where any local `ps` could read it,
    and its one-shot buffer is deleted as it is pasted. Refuses unless the pane is the
    same one and still at the prompt, checked under the send lock: a stale page must not
    type a password into whatever replaced the prompt."""
    def ready() -> None:
        # Checked after the load, right before the paste, identity last: the pane can be
        # replaced (and its id recycled) while load-buffer or the prompt check runs.
        if not at_password_prompt(pane.id, unknown=False):
            raise PaneChangedError(
                "The pane is no longer asking for a password; nothing was sent.")
        check_pane(pane.id, pane.pid)

    with _pane_lock(pane.id):
        # No -p: bracketed-paste marks (left on by an earlier TUI) would join the password.
        _paste(pane.id, secret, ready)
        _run(["send-keys", "-t", pane.id, "Enter"])


def _paste(pane_id: str, text: str, ready: Callable[[], None], *flags: str) -> None:
    """Paste `text` into the pane from a one-shot buffer: it travels on tmux's stdin
    (`load-buffer -`), never argv, so no size cap and no `ps` sees it, and `-d` deletes
    the buffer as it is pasted. `ready` runs between the load and the paste, the last
    moment to refuse."""
    name = f"tmuxrc-{secrets.token_hex(8)}"
    try:  # the load too: a timeout can leave a buffer tmux did accept
        _run(["load-buffer", "-b", name, "-"], stdin=text)
        ready()
        _run(["paste-buffer", *flags, "-d", "-b", name, "-t", pane_id])
    except BaseException:  # -d deletes it once pasted; a refusal must not leave it behind
        with suppress(OSError, subprocess.CalledProcessError):
            _run(["delete-buffer", "-b", name])
        raise


def click(pane_id: str, from_bottom: int, col: int, *,
          expected_pid: str, expected_text: str | None,
          expected_shown: str | None, expected_frame: str | None = None) -> bool:
    """Left-click the cell `from_bottom` lines above the last line of the live frame, at
    1-based `col`. Returns False (nothing sent) when the pane's app has not asked for
    mouse reports, SGR-encoded — a shell would echo the bytes as garbage — or the line has
    scrolled off the visible screen into history, where the app has no cell to hit.

    The client counts lines from the BOTTOM because that is the one edge its frame
    shares with the screen: the frame starts somewhere in history and loses trailing
    blank rows to the rstrip. Counting up from the visible screen's last line puts the
    row in screen coordinates without the live stream having to carry any geometry.
    Reject wrapped screens: the joined frame loses their physical row boundaries, so
    guessing could click another action.

    Freshness is the tapped row alone, its plain text as the live frame carries it, links
    as Markdown (`expected_text`), trailing spaces included: a working agent's spinner and
    timers repaint the screen several times a second, often on the row right above a
    control, so the frame a phone painted, or the text above the tap, has changed by the
    time the tap arrives. A line wrapped in from history reads longer on the phone than
    its screen row, so a tap on it is refused, as is a tap on history above a blank
    screen. The row as the phone shows it (`expected_shown`, links as their label) must
    also read as tmux shows it, or its
    columns are not tmux's: a Markdown link printed as text, say, shows shorter on the
    phone. A tab opened before this daemon names only its frame (`expected_frame`), which
    must then be unchanged, and the row free of links (a hyperlink, or Markdown it would
    show as one), since it cannot say how it showed them.

    tmux can't synthesize a mouse event (`send-keys -M` only replays the one that
    triggered a binding), so we write the report bytes the app would have received:
    `ESC[<0;col;rowM` press, `…m` release."""
    if from_bottom < 0 or col < 1:
        return False
    nonce = os.urandom(16).hex()
    screen = ("-t", pane_id, "-S", "-0")
    with _pane_lock(pane_id):
        old = capture_live(pane_id) if expected_text is None and expected_frame else None
        # One command list, so the spinner cannot repaint between the looks. A screen that
        # wraps has joined lines unlike its physical rows (-N -T keeps the same trailing
        # positions as -J without joining), so it is refused.
        out = _run(["display-message", "-p", "-t", pane_id,
                    "#{pane_width} #{mouse_sgr_flag} #{mouse_any_flag}",
                    ";", "capture-pane", "-p", "-e", "-J", *screen,
                    ";", "display-message", "-p", nonce,
                    ";", "capture-pane", "-p", "-e", "-N", "-T", *screen])
        meta, _, out = out.partition("\n")
        joined, _, physical = out.partition(f"{nonce}\n")
        width, *mouse = meta.split()
        physical = physical.rstrip("\n")
        rows = physical.split("\n")
        row = len(rows) - from_bottom
        if mouse != ["1", "1"] or col > int(width) or joined.rstrip("\n") != physical or row < 1:
            return False
        tapped = rows[row - 1]
        if old:  # its frame unchanged, this screen the end of it, and no link to shift columns
            visible = _materialize_links(physical)
            fresh = (frame_id(*old) == expected_frame and f"\n{old[0]}".endswith(f"\n{visible}")
                     and _materialize_links(tapped) == tapped and not _shown_as_link(tapped))
        else:
            fresh = (expected_text == _ANSI.sub("", _materialize_links(tapped))
                     and expected_shown == _ANSI.sub("", tapped))
        if not fresh:
            return False
        # tmux cannot atomically compare output and inject input.
        check_pane(pane_id, expected_pid)
        _report(pane_id, f"\x1b[<0;{col};{row}M\x1b[<0;{col};{row}m")
        return True


def _shown_as_link(row: str) -> bool:
    """Whether the phone would show a Markdown link in `row` as its label alone: "](" then
    an http(s) URL closed by ")" (web/terminal.js MD_TAIL; this may say yes more often)."""
    for tail in _ANSI.sub("", row).lower().split("](")[1:]:
        url = (tail.split() or [""])[0]
        if url.startswith(("http://", "https://")) and ")" in url:
            return True
    return False


def _report(pane_id: str, seq: str) -> None:
    """Write SGR mouse-report bytes as though the terminal had sent them (see click)."""
    _run(["send-keys", "-t", pane_id, "-H", *(f"{b:02x}" for b in seq.encode())])


def wheel(pane_id: str, lines: int, *, expected_pid: str) -> bool:
    """Send `lines` scroll-wheel notches (positive = up) to the pane's own app. Returns
    False (nothing sent) unless the app is on the alternate screen AND asked for mouse
    tracking in the SGR encoding, with tmux not in copy mode over it. Both mouse flags:
    1006 alone only picks the encoding, and without tracking on the bytes would arrive as
    typed keys.

    That is the one case where the history lives inside the app: a fullscreen agent
    (Claude Code with tui=fullscreen, OpenCode, Gemini's alternate buffer) keeps its
    transcript to itself, so tmux has no scrollback to show. An inline app (Codex, omp, a
    shell) writes its transcript into tmux's scrollback, which the live view already
    shows, and its keys are no substitute for a wheel: Up recalls a prompt, and Shift+Up
    raises Codex's reasoning effort. Aimed at the pane's centre — OpenCode ignores a wheel
    over its border column."""
    with _pane_lock(pane_id):
        width, height, *flags = _run([
            "display-message", "-p", "-t", pane_id,
            ("#{pane_width} #{pane_height} "
             "#{mouse_any_flag} #{mouse_sgr_flag} #{alternate_on} #{pane_in_mode}"),
        ]).split()
        if not lines or flags != ["1", "1", "1", "0"]:
            return False
        check_pane(pane_id, expected_pid)
        notch = f"\x1b[<{64 if lines > 0 else 65};{int(width) // 2 + 1};{int(height) // 2 + 1}M"
        _report(pane_id, notch * abs(lines))
        return True


_clip_procs: list[subprocess.Popen] = []  # live clipboard holders awaiting reaping
_clip_lock = threading.Lock()  # uploads run in worker threads; don't race the list


def session_locked() -> bool:
    """True when the desktop session is locked. Clipboard paste needs the pane's app
    to READ the clipboard, and GNOME's focus-security model blocks reads from
    unfocused clients while locked — so a locked session means the Ctrl-V will
    silently paste nothing, and the caller should deliver by typed path instead.
    Unknown/ambiguous states report unlocked (clipboard-first stays the default)."""
    try:
        out = _run_host(["loginctl", "--no-pager", "list-sessions", "--no-legend"])
        for line in out.splitlines():
            cols = line.split()
            # Only OUR graphical session: the GDM greeter is also wayland (uid gdm),
            # and inspecting it would misreport the lock state.
            if len(cols) < 2 or cols[1] != str(os.getuid()):
                continue
            props = _run_host(
                ["loginctl", "--no-pager", "show-session", cols[0],
                 "-p", "Type", "-p", "LockedHint"]
            )
            if "Type=wayland" in props or "Type=x11" in props:
                return "LockedHint=yes" in props
    except Exception:  # noqa: BLE001 - no loginctl / no seat: assume unlocked
        pass
    return False


def _run_host(cmd: list[str]) -> str:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=2, check=True
    ).stdout


def set_clipboard_image(png: bytes) -> list[str]:
    """Put PNG bytes on the system clipboard so the pane's app embeds them on Ctrl-V.
    ALWAYS image/png — paste handlers ask the clipboard for PNG, so an offer in the
    upload's own mime (a phone JPEG, say) reads as empty and the paste silently
    no-ops; that was the original phone-attach bug. Writes to both Wayland (wl-copy)
    and X11 (xclip) since which one the terminal reads depends on the session.
    Returns the tools that succeeded — empty means the caller must fall back."""
    ok: list[str] = []
    # Reap earlier clipboard holders that have since exited (replaced offers) —
    # without this each paste could strand a zombie in our process table.
    with _clip_lock:
        _clip_procs[:] = [p for p in _clip_procs if p.poll() is None]
    env_x = {**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")}
    for cmd in (["wl-copy", "-t", "image/png"],
                ["xclip", "-selection", "clipboard", "-t", "image/png"]):
        name = cmd[0]
        if shutil.which(name) is None:
            continue
        try:
            # These tools serve the clipboard selection: wl-copy stays in the
            # foreground for as long as it owns the offer; xclip forks and its parent
            # exits 0. Feed stdin, then wait BRIEFLY — an instant non-zero exit is the
            # "no display/session" failure mode, and counting it as success would
            # resurrect the silent no-op paste. Timeout = still serving = success.
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env_x if name == "xclip" else None,
            )
            proc.stdin.write(png)
            proc.stdin.close()
            try:
                if proc.wait(timeout=0.15) != 0:
                    continue
            except subprocess.TimeoutExpired:
                with _clip_lock:  # alive, owning the clipboard — reap next call
                    _clip_procs.append(proc)
            ok.append(name)
        except Exception:  # noqa: BLE001 - try the next tool
            continue
    return ok
