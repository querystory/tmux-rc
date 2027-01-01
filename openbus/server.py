"""FastAPI app: serves the PWA and the state/answer API.

Endpoints:
  GET  /api/state                 -> list of raw parser-JSON dicts (list-shaped for M2)
  GET  /api/panes/{id}/snapshots  -> recent snapshot ids + timestamps
  GET  /api/panes/{id}/snapshots/{snap} -> raw captured text of one snapshot
  POST /api/panes/{id}/send       -> inject keys / answer a prompt
  GET  /                          -> redirect to the PWA at /m/ (static)
"""

from __future__ import annotations

import asyncio
import copy
import ctypes
import gc
import hashlib
import io
import itertools
import json
import logging
import math
import mimetypes
import os
import posixpath
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from functools import partial
from gzip import compress
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Literal, NoReturn
from urllib.parse import parse_qs, quote, urlencode

# Load .env BEFORE importing the watcher/llm/telemetry chain — those read config from
# os.environ at import time (model, GOOGLE_CLOUD_PROJECT, OTEL endpoint). Without this, a
# launch that didn't inherit the env (e.g. a stray `make dev`) silently loses Vertex creds
# and every parse fails. Real environment vars still win over .env (override=False).
from dotenv import load_dotenv

from .config import FROM_CHECKOUT, WEB_DIR, dotenv_path, env_flag, json_list

# One spelling of the package dir and the dir above it, reused for .env / web/ / docs
# resolution below. In a source checkout the parent is the repo root; in an installed
# wheel it's site-packages. Which one we're in is decided by asset existence, not this
# path alone (see config.WEB_DIR).
_PKG_DIR = Path(__file__).resolve().parent  # .../openbus (checkout or site-packages)
_REPO_ROOT = _PKG_DIR.parent

# The checkout's .env, else ~/.config/tmux-rc's (config.dotenv_path). Real env vars
# still win (override=False).
load_dotenv(dotenv_path())
# Live Mode provider keys (OpenAI, Azure, AI Studio) live in ONE mode-600 file outside
# every checkout, so a worktree's .env or a commit can never carry them. Same
# override=False rule; silently a no-op when the file is absent.
load_dotenv(Path.home() / ".config" / "tmux-rc" / "openai.env")

# Networks with an advertised-but-dead IPv6 route (common behind home routers) hang any
# client that walks AAAA records serially — the Vertex Live websocket handshake times out
# before an A record is ever tried. Sorting IPv4 first is harmless where v6 works and
# unbreaks all daemon egress (Vertex, OTLP) where it doesn't. TMUXRC_PREFER_IPV4=0 opts
# out for the mirror-image network (working v6, broken v4).
if os.environ.get("TMUXRC_PREFER_IPV4", "1") != "0":
    _getaddrinfo = socket.getaddrinfo
    socket.getaddrinfo = lambda *a, **kw: sorted(
        _getaddrinfo(*a, **kw), key=lambda info: info[0] != socket.AF_INET
    )

from fastapi import Depends, FastAPI, HTTPException, Query, Request, UploadFile  # noqa: E402
from fastapi.encoders import jsonable_encoder  # noqa: E402
from fastapi.responses import (  # noqa: E402
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles  # noqa: E402
from PIL import Image  # noqa: E402
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError  # noqa: E402
from pydantic_core import to_json  # noqa: E402
from starlette.requests import ClientDisconnect  # noqa: E402

from . import (  # noqa: E402
    accounts,
    agent_history,
    agent_move,
    agents,
    antigravity,
    explain,
    export,
    expunge,
    fetch_image,
    fit,
    google_quota,
    handoff,
    help_session,
    history_graph,
    llm,
    llm_compatible,
    mentions,
    merge_nudge,
    plan_usage,
    pr_github,
    pull_requests,
    push,
    quick_read,
    report,
    restore,
    scratch,
    scratch_markdown,
    scratch_publish,
    scratch_sidecars,
    side_by_side,
    stale,
    stall,
    telemetry,
    teleport,
    tmux,
)
from .agents import AGENTS  # noqa: E402
from .browser_security import BrowserOriginMiddleware  # noqa: E402
from .classify import _host_tool, picker_digest, prompt_gone  # noqa: E402
from .history import History, default_path, duration, pane_key  # noqa: E402
from .host_security import TrustedHostMiddleware  # noqa: E402
from .llm import clear_trace, last_error, usage_totals  # noqa: E402
from .peers import Fleet, PeerProxy  # noqa: E402
from .plan_usage import ENV, PlanUsage, canonical  # noqa: E402
from .pr_lines import PrLines  # noqa: E402
from .push import ONE_KEY, PushManager, claim_question, contract, pane_input  # noqa: E402
from .scratch_watch import ScratchIndex  # noqa: E402
from .shared import Shared  # noqa: E402
from .spend import SOURCES, Spend, session_of  # noqa: E402
from .watcher import Watcher, _fingerprint  # noqa: E402
from .worktrees import Worktrees, holding  # noqa: E402

# One standard, human-readable log format for ALL loggers (uvicorn included — main()
# passes log_config=None so its loggers propagate here instead of using its own):
# timestamp, level, logger name. Previously nothing configured logging, so module
# loggers fell through to Python's bare lastResort handler — unprefixed lines, and
# anything below WARNING silently invisible (which pushed routine lines to WARNING just
# to be seen). Import-time, not main(): under --reload the worker process re-imports
# this module but never calls main(). basicConfig is a no-op if root is already set up.
#
# Under systemd, stderr goes to journald, which files every line at the unit's default
# priority (info) — so `journalctl -p warning` hid real WARNING/ERROR lines. Prefixing
# each line with its sd-daemon "<N>" syslog priority lets journald (SyslogLevelPrefix=yes,
# the default) file it correctly, with no systemd-python dependency. Every line of a
# multi-line record (tracebacks) is prefixed, or the traceback would sink back to info.
# Gated on JOURNAL_STREAM matching *our* stderr, not merely being set: it is inherited,
# e.g. by shells under a systemd-launched tmux, where `make dev` must stay unprefixed.
_SYSLOG_PRIORITY = {
    logging.DEBUG: 7, logging.INFO: 6, logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2,
}


class JournalFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        prefix = f"<{_SYSLOG_PRIORITY.get(record.levelno, 6)}>"
        return "\n".join(prefix + line for line in super().format(record).split("\n"))


def stderr_is_journal() -> bool:
    try:
        st = os.fstat(2)
    except OSError:
        return False
    return os.environ.get("JOURNAL_STREAM") == f"{st.st_dev}:{st.st_ino}"


_log_handler = logging.StreamHandler()
_log_handler.setFormatter(
    (JournalFormatter if stderr_is_journal() else logging.Formatter)(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S",
    ),
)
_log_level = os.environ.get("TMUXRC_LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=_log_level, handlers=[_log_handler])
# Chatty third-party libraries log a line per LLM call at INFO (httpx/httpx2: every Vertex
# POST; google_genai: an "AFC is enabled" banner). That's ~2 lines per parse of pure
# noise drowning our own signal — pin them to WARNING. EXCEPT under DEBUG: those same
# loggers are the ones you need when debugging the Vertex/HTTP path, so an explicit
# TMUXRC_LOG_LEVEL=DEBUG unmutes everything.
if _log_level != "DEBUG":
    for _noisy in ("httpx", "httpcore", "httpx2", "httpcore2", "google_genai"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# Uploaded files land here so the agent can read them by path. Kept out of the repo.
IMG_DIR = Path(tempfile.gettempdir()) / "tmux-rc-images"
# Generous for phone photos and documents; blocks memory-ballooning uploads.
UPLOAD_MAX_BYTES = 50 * 2**20
# A client-error report is a handful of short structural fields plus one capped message;
# anything larger is malformed/hostile, so reject before parsing (fields are re-capped in
# telemetry too — this bounds the READ so a huge body can't balloon memory).
CLIENT_ERROR_MAX_BYTES = 8 * 2**10
# After a menu answer or a cursor walk's key, how often and how long /send waits for the
# screen to redraw: a terminal redraws in milliseconds, a key that did nothing never
# redraws, so a second and a half bounds it.
PICKER_SETTLE_S, PICKER_SETTLE_POLLS = 0.05, 30
# Reports that also go to the journal, each kind at most this often so a reload loop can't flood
# it: a boot failure (web/m/index.html's watchdog) and a scroll stutter (web/m/jank.js). One line
# is enough to see what broke.
# Each with its label, level (a stutter is a timing sample, kept out of the warnings health
# checks read) and message cap.
JOURNAL_KINDS = {"boot": ("client boot failed", logging.WARNING, 500),
                 "jank": ("client scroll jank", logging.INFO, 2000)}
JOURNAL_INTERVAL_S = 10.0
_journal_after: dict[str, float] = {}
# The images the clipboard route embeds inline; any other upload is delivered by path.
_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


class SendBody(BaseModel):
    keys: str
    enter: bool = True
    literal: bool = True  # False ⇒ keys is a tmux key-name (Escape, Up, C-c)
    prefix: bool = False  # True ⇒ send the pane's current prefix via `tmux send-prefix`
    question: str | None = None  # a menu answer's question fingerprint (its `fp`)
    # A cursor walk's step: the picker digest of the frame it was computed from (classify's
    # `picker`) and the prompt that locates that picker. Sent only to that very screen.
    picker: str | None = None
    prompt: str = ""


class PushKeysBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    p256dh: str = Field(min_length=1, max_length=128)
    auth: str = Field(min_length=1, max_length=64)


class PushSubscriptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = Field(min_length=1, max_length=4096)
    keys: PushKeysBody
    expiration_time: float | None = Field(default=None, alias="expirationTime")


class PushEndpointBody(BaseModel):
    endpoint: str = Field(min_length=1, max_length=4096)


class PushAnswerBody(BaseModel):
    nonce: str = Field(min_length=16, max_length=200)
    option_index: int = Field(ge=0)


class RenameBody(BaseModel):
    # Trimmed first. None leaves that name alone; a pane name of "" gives the pane back its
    # app's title. A pane name is free text but one listing row (tmux._PANE_FMT joins fields
    # with tabs, list_panes splits rows with splitlines): no control characters or line
    # separators. A session name, which tmux parses in every target built from it, is an
    # allowlist instead of a list of what tmux reads specially (web/m/app.js SESSION_HINT).
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str | None = Field(default=None, max_length=200, pattern=r"^[^\p{Cc}\p{Zl}\p{Zp}]*$")
    session: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,63}$")
    birth: str = ""
    # The session the sheet showed, as it is (untrimmed): in a group, find_pane answers the
    # attached one, and " work " is another session than "work".
    was: Annotated[str, StringConstraints(strip_whitespace=False)] = ""


class SnoozeBody(BaseModel):
    until: float | None = None  # Unix epoch seconds, or None for "until new ask"
    birth: str = ""
    ask_id: str = ""  # digest of the question shown when the sheet opened


class ClickBody(BaseModel):
    text: str | None = None  # the tapped row (see tmux.click); None from an older app,
    shown: str | None = None  # that row as the phone shows it
    frame: str | None = None  # which names only the frame it painted
    from_bottom: int = Field(ge=0)  # lines above the live frame's last line (see tmux.click)
    col: int = Field(ge=1)  # 1-based


class WheelBody(BaseModel):
    lines: int = Field(ge=-30, le=30)  # wheel notches, positive = up (see tmux.wheel)


class PinBody(BaseModel):
    birth: str  # the pane incarnation the menu was drawn for
    unpin: float | None = None  # the pin to remove, by the card's `pinned`; none, pin it


class ExpungeBody(BaseModel):
    session_id: str  # the session the confirmation named; refused if the pane's has changed
    birth: str  # the pane incarnation the menu was drawn for (its `birth` in /api/state)


class StaleStopBody(BaseModel):
    # (pane id, birth, session id) each, as the list drew them: a pane that has changed since,
    # or whose session is no longer stale, is refused rather than stopped.
    panes: list[tuple[str, str, str]]


class StaleBody(BaseModel):
    session_id: str


class HandoffBody(BaseModel):  # bound to the pane incarnation, agent, session and account shown
    birth: str
    agent: Literal[handoff.TARGETS]  # the agent to carry it to
    dir: str = ""  # its profile's config dir, for one that has accounts
    agent_token: str
    session_id: str = ""  # none when the source is the pane's screen
    source_account: str = ""


class HandoffPreviewBody(HandoffBody):
    expected_evidence: Literal["transcript", "screen"]
    daemon_vendor: str = ""  # who the sheet said the daemon's model sends to; none to paste
    paste: bool = False  # the conversation itself, word for word, instead of a brief: no model


class HandoffLaunchBody(HandoffBody):
    brief: str = Field(max_length=20_000)


class MoveBody(ExpungeBody):  # bound to the pane incarnation and session, likewise
    dir: str  # the target profile's config dir
    replace: bool = False  # the account has an older copy of the session: copy over it
    resume_existing: bool = False  # ...or resume that copy as it is
    agent: Literal["claude", "codex"] | None = None  # the agent to carry it to; None: its own
    agent_token: str = ""  # the handoff sheet's agent process and account, when it sent them
    source_account: str = ""
    ask: str = Field("", max_length=agent_move.ASK_CHARS)  # the person's next step, after the note
    close: bool = False  # close the source window once the new agent has started


class NewWindowBody(BaseModel):
    session: str
    launcher: str  # label of a configured launcher — never a raw command
    account: str | None = None  # a listed profile's config dir (accounts.py); None = inherit
    # (pane id, birth): restart that quota-blocked pane on the launcher, not a new window
    replace: tuple[str, str] | None = None


class SideBySideEntry(BaseModel):
    launcher: str = Field(max_length=200)  # a configured label, as in NewWindowBody
    model: str | None = Field(None, max_length=200)  # one its listing holds; None = its default
    account: str | None = Field(None, max_length=4096)  # as in NewWindowBody


class SourceBody(BaseModel):
    cwd: str = Field(max_length=4096)
    run: str | None = Field(None, max_length=20)  # for its reviewer: from its record, not `cwd`


class ModelsBody(BaseModel):
    launcher: str = Field(max_length=200)
    cwd: str = Field("~", max_length=4096)
    run: str | None = Field(None, max_length=20)  # as in SourceBody
    account: str | None = Field(None, max_length=4096)  # as in NewWindowBody


class SideBySideBody(BaseModel):
    cwd: str = Field(max_length=4096)
    prompt: str = Field(min_length=1, max_length=1_000_000)  # create says by how much it is over
    entries: list[SideBySideEntry] = Field(min_length=2, max_length=side_by_side.MOST)
    seen: tuple[str, int] | None = None  # the commit and uncommitted count the sheet showed
    usual: dict[str, str] | None = None  # and the account of an entry that names none, as shown


class SideBySidePick(BaseModel):
    entry: int | None = Field(ge=side_by_side.NONE)  # None takes a pick back


class SideBySideEntryBody(BaseModel):
    entry: int = Field(ge=0)


class ReviewBody(SideBySideEntry):
    transcripts: bool = False
    usual: dict[str, str] | None = None  # as in SideBySideBody


class TeleportBody(BaseModel):
    cloud: str = Field(max_length=400)  # a claude.ai/code session's link, or its id
    session: str
    account: str | None = None  # as in NewWindowBody; None = the session's own


class RestoreBody(BaseModel):
    server: str  # the snapshot the card showed: a newer loss must not be restored by it
    panes: list[tuple[str, int]] = []  # (window id, pane index) of each chosen pane
    # (window id, pane index, account dir) of each chosen pane the card offered to resume
    # on another account than its own (restore._elsewhere): the account it was picked for.
    resume_from: list[tuple[str, int, str]] = []


class NewSessionBody(BaseModel):
    name: str  # checked in new_session, not here, so a refusal is audited
    cwd: str = "~"
    launcher: str | None = None  # a configured label as above; None = a plain shell
    account: str | None = None  # as in NewWindowBody


class AccountBody(BaseModel):
    provider: Literal["claude", "codex"]
    dir: str = Field(min_length=1, max_length=400)
    label: str = Field("", max_length=40)
    link: list[str] = []  # names from accounts.SHARED


class AccountEditBody(BaseModel):
    dir: str
    label: str | None = Field(None, max_length=40)  # None: unchanged
    forget: bool = False
    still: bool = False  # turn its agent's animations off


class AccountSessionBody(BaseModel):
    dir: str
    session: str
    provider: Literal["claude", "codex"] | None = None  # with dir "": clear its default


class SignInBody(AccountSessionBody):
    command: str | None = None  # the sign-in line as edited in the sheet; None: the default


class SignInWindowBody(BaseModel):
    pane_id: str
    pid: str


# Agent launchers offered by the dock's "+" menu. Configurable so a fleet can offer
# model/provider variants ("Claude (Fable)" → `claude --model fable`); the phone sends
# back only the LABEL and the daemon looks the command up here, so the HTTP surface
# can't be asked to run arbitrary strings. `icon` names one of the web app's built-in
# tool logos (an agent of agents.AGENTS, or shell) or any image URL it serves.
# TMUXRC_LAUNCHERS: inline JSON list, or a path to a JSON file containing one.
_DEFAULT_LAUNCHERS = [
    *({"label": a["label"], "command": a["commands"][0], "icon": name}
      for name, a in AGENTS.items()),
    {"label": "Shell", "command": "bash", "icon": "shell"},
]


def _unavailable(command: str, path: str | None = None) -> str | None:
    r"""Why nothing here can run `command`, or None if something can — or can't tell.

    `path` is the PATH the command would run on: tmux's, widened (tmux.server_path,
    session_path). It already holds the daemon's own folders but its virtualenv, so what
    only that holds is refused: its window would die at once. None is "tmux can't say".

    Only argv[0] is checked, and a command is a shell string, so leading `VAR=x`
    assignments are skipped the way sh would; `~` is expanded because the documented
    escape hatch (a home-relative path in TMUXRC_LAUNCHERS) is otherwise unresolvable
    here, though the message quotes the token as configured. Everything this can't
    confidently decide is left to the shell rather than guessed at — a false
    "unavailable" would block a working launcher, which is worse than the fuzzy failure
    this exists to explain. So it declines whenever the answer would be a guess:

    - the line isn't a plain argv — a quote, a pipeline, a substitution, a newline, a
      backslash, a bare assignment. `cd /tmp\nclaude` runs a working launcher, and
      answering about its first word would report the BUILTIN `cd` as missing;
    - an assignment to PATH, which changes the very search we would be doing;
    - an option after `exec`/`command`, which belongs to the builtin, not to us;
    - a RELATIVE path, which tmux resolves against the session's directory
      (`new_window -c #{session_path}`) and `shutil.which` would resolve against the
      daemon's own cwd — two different files, so the answer would be meaningless.

    Even so it is an approximation: the window's shell runs its rc files and can
    prepend more, so a name not found can still turn out to exist. That asymmetry
    is deliberate — it costs a window that opens and dies, which is the failure this
    endpoint explains, rather than a refusal to open one that would have worked.

    Returning the reason rather than the word keeps one wording for both callers: the
    phone says the same thing whether it asked before the tap or after it."""
    # Neither of these survives tokenizing: shlex eats a newline as whitespace, and with
    # posix=False it keeps a backslash as a literal character rather than as the escape it
    # is — so `FOO=bar\ baz claude` splits into three words and argv[0] comes out as
    # "baz", refusing a launcher that works. A newline separates commands and a backslash
    # escapes; both are shell syntax, so both end the judging before it starts.
    if re.search(r"[\x00-\x1f\\]", command):
        return None
    try:
        # posix=False KEEPS the quotes on a quoted word, so the "plain argv" gate below
        # can see them and decline. Stripping them first would hide the one case where
        # expanding `~` is wrong: sh does not expand it inside quotes, so `'~/bin/codex'`
        # is a literal path the shell will fail to find while expanduser reports success.
        words = shlex.split(command, posix=False)
    except ValueError:  # unbalanced quotes — the shell's problem to report, not ours
        return None
    # Strip the prefix words sh strips before it has a command to look up: assignments,
    # then a wrapper builtin — `exec claude` is a real launcher config (it replaces the
    # shell with the agent, so the pane dies with it instead of dropping to a prompt) and
    # `command` is its neighbour; both are BUILTINS, so resolving one as if it were the
    # command would report a working launcher as missing. In that order and no other:
    # assignments are a prefix to `exec` itself, and a word after it is already exec's
    # ARGUMENT, so `exec FOO=1 sh` really does make sh look for a file named "FOO=1" —
    # and this then says so, which is the honest answer rather than a lenient one.
    # (Other builtins as argv[0] don't describe a launcher, and the newline gate above
    # already covers the way one realistically appears: `cd /tmp` on its own line.)
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        if words.pop(0).startswith("PATH="):
            return None
    if words and words[0] in ("exec", "command"):
        words.pop(0)
        if words and words[0].startswith("-"):
            return None  # `exec -a name cmd`, `command -p cmd`: their options, not argv[0]
    # argv[0] must be a plain word — it is the thing being resolved, so anything that
    # isn't literally a name or a path (a quoted string, a substitution) is unanswerable.
    # The REST of the line only has to be free of shell syntax, which is a much weaker
    # requirement: an argument is not resolved, it merely has to not turn the line into
    # something other than a plain argv. Holding arguments to argv[0]'s spelling meant a
    # colon was enough to abandon the check — `codex --endpoint https://api.example.com`
    # got no preflight at all, which is precisely a config whose argv[0] lives off PATH.
    if not words or not re.fullmatch(r"[\w.@/=+~-]+", words[0]):
        return None
    if any(re.search(r"""[|&;<>()$`\\"'*?\[\]{}]""", w) for w in words[1:]):
        return None  # an operator or an expansion later on: a shell line, not a plain argv
    word = os.path.expanduser(words[0])
    if "/" in word and not os.path.isabs(word):
        return None
    if shutil.which(word, path=path):  # a word with a slash is checked as a file
        return None
    if os.path.isabs(word):
        # A path answers for itself; neither PATH was ever going to be consulted.
        return f"{words[0]} does not exist, or is not executable."
    if path is None:
        # tmux could not say what its PATH is (no server yet, a wedged one, an old
        # version). That is half an answer, and half an answer here is the daemon's PATH
        # alone — the very thing that was wrong before. Not knowing is not evidence.
        return None
    # Name WHICH PATH to widen: "put it on the PATH" alone would be read as the user's
    # current shell's. The absolute path is the advice that cannot be misapplied.
    return (f"{words[0]} is not on tmux's PATH (your login shell's, if tmux isn't running) or "
            "in a folder agents usually install to. An absolute path in TMUXRC_LAUNCHERS always "
            "works; otherwise link it into ~/.local/bin, or put it on the PATH of the shell you "
            "start tmux FROM.")


def _launcher(e: dict) -> dict:
    if not (e.get("label") and e.get("command")):
        raise ValueError("launcher needs label and command")
    icon = str(e.get("icon", ""))
    # Which agent's accounts it can launch on: explicit, else read from a built-in icon.
    provider = str(e.get("provider") or (icon if icon in accounts.PROVIDERS else ""))
    if provider and provider not in accounts.PROVIDERS:
        raise ValueError(f"launcher provider must be one of {', '.join(accounts.PROVIDERS)}")
    if provider == "antigravity" and not antigravity.pinnable(str(e["command"])):
        provider = ""  # its account is fixed: no picker, and any account asked for is refused
    out = {"label": str(e["label"]), "command": str(e["command"]), "icon": icon,
           "provider": provider}
    # Models to offer in a side-by-side run, in place of the ones the agent itself lists.
    # A bare string would iterate letter by letter into one-letter models: reject it.
    if e.get("models") and not isinstance(e["models"], list):
        raise ValueError("launcher models must be a list")
    return out | ({"models": [str(m) for m in e["models"]]} if e.get("models") else {})


def _launchers() -> list[dict]:
    # All-or-nothing, via the shared helper: one malformed entry falls the WHOLE list back
    # to the defaults rather than being skipped. That is a change from the hand-rolled
    # filter this replaced, and a deliberate one — a silently missing launcher is a menu
    # that looks correct and quietly is not, which nobody investigates, whereas a menu that
    # has visibly reverted sends you to the config and the log line waiting there. The Live
    # model table needs the same rule for a stronger reason (a mis-parsed entry must never
    # be offered at a made-up price), and one rule for both is one thing to know.
    # Every known agent the configured list leaves out follows it, as its default entry
    # (`auto`): one installed later gets its + with no config. /api/launchers hides the ones
    # that can't run.
    stock = [_launcher(e) | {"auto": True} for e in _DEFAULT_LAUNCHERS]
    mine = json_list("TMUXRC_LAUNCHERS", stock, _launcher)
    icons, labels = {m["icon"] for m in mine}, {m["label"] for m in mine}  # a label is a key
    return mine + [e for e in stock if e["icon"] in AGENTS.keys() - icons
                   and e["label"] not in labels]


class ClientErrorBody(BaseModel):
    """A browser-side failure report, or a scroll stutter's timing report (kind `jank`, no
    failure: web/m/jank.js), as /api/client-error and web/m/app.js reportError send them.
    All optional so a partial report still lands; fields are length-capped in the
    endpoint before they reach telemetry."""

    kind: str = "unknown"  # site: mic | ws | poll | onerror | unhandledrejection | boot | jank
    name: str | None = None  # error class (NotAllowedError, TypeError, …)
    endpoint: str | None = None  # URL/path it failed against
    session: str | None = None  # page-load id (joins to live/parse telemetry)
    message: str | None = None  # free-text — to OTel only under TMUXRC_QSDEBUG


def _ua_class(ua: str | None) -> str | None:
    """Coarse platform bucket for a client-error report — the ANSWER to "on what
    platforms does the mic fail" without storing the full (fingerprintable, free-text)
    User-Agent. Derived server-side from the request's own UA, never client-supplied."""
    if not ua:
        return None
    u = ua.lower()
    if "android" in u:
        return "android"
    if "iphone" in u or "ipad" in u or "ipod" in u:
        return "ios"
    if "macintosh" in u or "mac os" in u:
        return "mac"
    if "windows" in u:
        return "windows"
    if "linux" in u:
        return "linux"
    return "other"


def _audit(
    request: Request,
    action: str,
    pane_id: str,
    detail: str = "",
    keys: str | None = None,
    outcome: str = "ok",
) -> None:
    """One line per state-CHANGING request, with WHO — answers "what is making changes
    to my terminals?". See telemetry.actor for the trust model, telemetry.audit for the
    record."""
    telemetry.audit(action, pane_id, telemetry.actor(request, via=True), detail, keys, outcome)


def _preload_parser() -> None:
    """Import the parse client's library, for lifespan to freeze. A failure ends here, in the
    worker: the awaited future would hold its traceback through the freeze, so until restart."""
    with suppress(Exception):  # the first parse says so and falls back
        llm.genai_types()


def _cap_arenas() -> bool:
    """Two malloc arenas, always: a fixed setting of the daemon, not a knob. glibc gives
    threads their own arenas, up to 8 per core, and each keeps what its threads freed: with
    the daemon's dozens of worker threads its memory crept up for hours. On a 236-pane fleet
    over 15 minutes: 297 -> 308MB by default, 221 -> 226MB with two."""
    with suppress(AttributeError):  # not glibc (macOS, musl): nothing to cap
        return ctypes.CDLL(None).mallopt(-8, 2) == 1  # M_ARENA_MAX
    return False


async def _settle_heap(watcher) -> None:
    """Leave what the daemon keeps for good out of every later garbage collection: each full
    one stops every thread while it walks all it must. As soon as the panes are listed, not
    after the first tick, which can read them for minutes: this stops every thread too, and
    best while a page that just came back is still loading. Most of what stays is code."""
    version = watcher.state_version()  # read before booted(): no first inventory slips between
    while not watcher.booted():
        version = await watcher.wait_for_state_change(version, 30)
    gc.collect()
    gc.freeze()


@asynccontextmanager
async def lifespan(app: FastAPI):
    _cap_arenas()  # in the serving process (reload's is not main's), before its threads
    target = os.environ.get("TMUXRC_TARGET")
    use_llm = os.environ.get("TMUXRC_NO_LLM") != "1"
    try:
        app.state.history = History(default_path())
    except (OSError, sqlite3.Error, ValueError):
        logger.warning("Pane history unavailable; recording disabled", exc_info=True)
        app.state.history = None
    if use_llm and not llm_compatible.classifier_configured():
        await asyncio.to_thread(_preload_parser)
    # What is here before any work starts (code, mostly: with that library some 150,000
    # objects) stays for good, and every full collection, which stops every thread, walks
    # all that is not frozen: on a large fleet a 0.1-0.5s pause every few seconds.
    gc.collect()
    gc.freeze()
    # A server the daemon starts (after a reboot) has it from its first pane on.
    scratch_env = _scratch_env()
    tmux.SERVER_EXTRA = {k: v for k, v in (scratch_env or {}).items() if v}
    app.state.watcher = Watcher(target=target, use_llm=use_llm, history=app.state.history,
                                on_server=_advertise_scratch if scratch_env else None)
    names = side_by_side.kept_names(app.state.history)
    app.state.watcher.start()
    app.state.scratch_index = ScratchIndex(Path(_scratch_dir)) if _scratch_dir else None
    app.state.push = PushManager(app.state.watcher, scratch=_scratch_dir and Path(_scratch_dir),
                                 scratch_index=app.state.scratch_index,
                                 shoot=lambda item: _sidecars([item]),
                                 settled=lambda item: _republish(item),  # defined below
                                 recent=_recent_scratch)
    app.state.push.start()
    app.state.usage = PlanUsage(app.state.history, profiles=accounts.metered,
                                google=google_quota.GoogleQuota(hidden=accounts.hidden))
    app.state.watcher.quota_lifted = app.state.usage.lifted
    app.state.worktrees = Worktrees()
    app.state.pr_board = pull_requests.Board(
        accounts.store_path().with_name("pr-tracked.json"), _REPO_ROOT, pr_github.source())
    app.state.pr_lines = PrLines()
    app.state.fleet = Fleet.from_env()  # other machines' daemons, shown beside this one's panes
    tasks = [asyncio.create_task(app.state.usage.run(app.state.watcher)),
             asyncio.create_task(app.state.worktrees.run(app.state.watcher)),
             asyncio.create_task(side_by_side.run(app.state.watcher, names)),
             asyncio.create_task(_nudging())]
    if app.state.scratch_index:
        tasks.append(asyncio.create_task(app.state.scratch_index.run()))
    if _scratch_dir:
        tasks.append(asyncio.create_task(_keep_gallery()))
    if app.state.fleet:
        tasks.append(asyncio.create_task(app.state.fleet.run()))
    # Opt-in, and not in single-pane mode, which could not show the windows it opens.
    if (folder := os.environ.get("TMUXRC_MENTIONS_DIR")) and not target:
        store = accounts.store_path().with_name("mentions.json")
        tasks.append(asyncio.create_task(
            mentions.Mentions(folder, store, _launchers).run(app.state.watcher)))
    tasks += [asyncio.create_task(stall.watch()),
              asyncio.create_task(_settle_heap(app.state.watcher))]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        app.state.scratch_index = None
        app.state.pr_board.close()
        await app.state.push.stop()
        await app.state.watcher.stop()
        if app.state.fleet:
            await app.state.fleet.close()


# FastAPI's interactive docs load third-party JavaScript on the terminal-control
# origin. Opt in for development; the JSON schema remains available without scripts.
_api_docs = env_flag("TMUXRC_API_DOCS")
# Swagger UI moves off /docs to /apidocs so /docs belongs to the Hugo docs site.
# auto_configure off: FastAPI would otherwise attach its own OTLP exporters, from the
# OTEL_* env the session shares with Claude Code, and ship every request span, metric and
# log to that receiver. Our export is telemetry.py's scoped records, on its own provider.
app = FastAPI(
    title="tmux-rc",
    lifespan=lifespan,
    docs_url="/apidocs" if _api_docs else None,
    redoc_url="/apiredoc" if _api_docs else None,
    telemetry={"auto_configure": False},
)
# Here, not in lifespan: GET /api/prs shows its holds whether or not the daemon's loops run.
app.state.nudge = merge_nudge.Nudge(accounts.store_path().with_name("merge-nudge.json"),
                                    lambda m: app.state.push.sender.send(m),
                                    lambda: app.state.watcher.nudge())
# Terminal frames are ~13KB raw but ~4.6x compressible (mostly repeated text/escapes).
# The live stream sends one every screen change — gzip drops it to ~2.8KB, turning a
# busy pane's ~100KB/s into ~22KB/s. minimum_size skips tiny replies (no-change frames).
from starlette.middleware import gzip  # noqa: E402

# Innermost, so a request for another machine (peers.py) passes the hub's Host and Origin
# checks first, and its reply still gets the hub's compression and cache headers.
app.add_middleware(PeerProxy)
app.add_middleware(gzip.GZipMiddleware, minimum_size=512)
app.add_middleware(BrowserOriginMiddleware)
# Video and audio come compressed already, and gzip over a 206 garbles its Content-Range.
# The responder reads this tuple on every response, so extending it is the hook.
gzip.DEFAULT_EXCLUDED_CONTENT_TYPES += ("video/", "audio/", "application/gzip")

# Live Mode (voice): one WebSocket per session — see openbus/live.py and
# docs/design/live-mode.md.
from . import dive, gpt_live, live, live_providers  # noqa: E402
from .live import router as live_router  # noqa: E402

app.include_router(live_router)


@app.middleware("http")
async def no_cache(request, call_next):
    """Cache nothing but the assets' versioned copies. StaticFiles sends an ETag but no
    Cache-Control, so phones serve stale JS/HTML heuristically and edits never appear:
    force no-store on every response. The exception is /v/<today's version>/, where the
    URL names the assets' contents (mobile_ui; /api/version): a hit there can be kept for
    good, and a deploy is a fresh set of URLs, so a cold PWA start over LTE stops
    re-downloading app code and chart libraries that did not change. The mount answers
    any token with today's files, so a page from before a deploy fetching under its old
    token gets those bytes as before, uncached: an immutable URL never lies. So is a scratch
    thumbnail asked for by its version (scratch_markdown.Files), by the browser alone."""
    # Match paths as StaticFiles resolves them, so /docs//mocks/ can't dodge a policy.
    path = posixpath.normpath("/" + request.url.path.lstrip("/")) + "/"
    # A browser opening a page of a scratch folder in a tab of its own gets it in the app's
    # viewer, the app around it (its message bar, its notice when a page lands). Not the
    # viewer's own Open in browser (?bare), a Markdown page's source (?raw), a save
    # (?download, a file and no page), nor a frame.
    # Its address takes no #fragment, so the browser keeps the link's for the app to read.
    query = request.url.query
    if (_scratch_dir and request.method == "GET" and path.startswith("/scratch/")
            and request.url.path.count("/") > 2
            and request.headers.get("sec-fetch-dest") == "document"
            and not {"bare", "raw", "download"} & set(parse_qs(query, keep_blank_values=True))):
        page = quote(request.url.path.removeprefix("/scratch/")) + (f"?{query}" if query else "")
        resp = RedirectResponse("/m?" + urlencode({"scratch": page}), 303)
    else:
        resp = await call_next(request)
    # The version (a scan of web/) is computed only for a hit under /v/, never for the API.
    versioned = path.startswith("/v/") and resp.status_code < 400
    if versioned and path.startswith(f"/v/{_web_version()}/"):
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif not (path.startswith("/scratch/")
              and resp.headers.get("cache-control") == scratch_markdown.IMMUTABLE):
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        for h in ("etag", "last-modified"):
            if h in resp.headers:
                del resp.headers[h]
    # Live Mode's getUserMedia needs microphone permission granted to THIS origin. An
    # installed PWA / any embedding context can have the mic feature gated off by the
    # default Permissions-Policy even over HTTPS; explicitly allow it for self so the
    # browser prompts (and the PWA keeps the grant) instead of silently rejecting.
    resp.headers["Permissions-Policy"] = "microphone=(self)"
    # Scratch previews, notes (and the mocks promoted into the docs) are arbitrary HTML
    # on the daemon's own origin, where a script could call /api/* (type into terminals)
    # with the viewer's session. A CSP sandbox without
    # allow-same-origin gives them an opaque origin instead: they still run, but the
    # daemon's API is cross-origin to them, exactly as from any other site. That only stops
    # reading responses, so also refuse the blind writes (form posts, no-cors fetches) that
    # would still carry the front door's cookie. Resource loads stay open: a bundle needs
    # them, the API's GETs only read, and 'self' is unreliable in an opaque origin.
    # By the path as asked too: a mount answers that one, its 404.html for a .. it refused.
    if any(p.startswith(("/scratch/", "/docs/mocks/", "/notes/"))
           for p in (path, request.url.path)):
        resp.headers["Content-Security-Policy"] = scratch.SANDBOX
        # A browser opening a page from a folder of scratch, in a tab or the app's viewer (not
        # the gallery, a loose file, a thumbnail or an asset, nor an agent's curl checking its
        # page is served) is a visit, for the ☰ drawer's Recent.
        inner = path.startswith("/scratch/") and request.url.path.count("/") > 2
        folder = path.split("/")[2] if inner else ""
        if folder and request.headers.get("sec-fetch-dest") in ("document", "iframe") and (
                resp.status_code in (200, 202)):  # 202: its placeholder (scratch.placeholder)
            await asyncio.to_thread(_visited, "scratch", folder)
    else:  # nor may such a page frame the app or the API, whose answers it would then show
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    # StaticFiles redirects a directory without its slash to an absolute URL built from
    # the request's own scheme — http:// behind the TLS-terminating tunnel, which the
    # phone can't reach (#174). Make same-host redirects path-only.
    base = str(request.base_url)
    if resp.headers.get("location", "").startswith(base):
        # One slash: a path asked for as //host/... must not come back naming that host.
        resp.headers["location"] = "/" + resp.headers["location"][len(base):].lstrip("/")
    # Byte size for the live stream, so the payload cost is visible when debugging.
    # DEBUG, not INFO: a busy pane (or several viewers) emits back-to-back responses
    # and this would drown the normal INFO log. endswith, not substring, so it can't
    # accidentally match some future path containing "/live".
    cl = resp.headers.get("content-length")
    if cl and request.url.path.endswith("/live"):
        logger.debug("%s -> %s bytes", request.url.path, cl)
    return resp


# Later registrations run first: refuse malformed authorities before no_cache parses URLs.
app.add_middleware(TrustedHostMiddleware)


def _web_version() -> str:
    h = hashlib.md5()
    for folder, inner, names in os.walk(WEB_DIR):  # each asset asks: rglob took 6x as long
        inner.sort()
        for path in (os.path.join(folder, n) for n in sorted(names)):
            if os.path.isfile(path):
                h.update(f"{path}{os.stat(path).st_mtime_ns}".encode())
    return h.hexdigest()


@app.get("/api/version")
def get_version():
    """Hash of the web assets, so the client can reload itself when they change
    (see web/m/app.js). Cheap to recompute per call — the web dir is tiny. Also reports
    server feature flags the client gates UI on (live_enabled → shows the mic button;
    live_models → the labels the model picker offers, shown only when there are ≥2;
    docs → whether /docs is mounted, so the Docs link never points at a 404).
    live_enabled is false when the table is empty even with the flag on. An all-keyless
    table still shows the button: its picker is every row greyed with the key it needs,
    which is the one place the user can learn why nothing runs."""
    # The menu is live.offered() and nothing else — the same list the socket gates on, so
    # the picker can never show a row the socket would refuse. The label is the only thing
    # the browser ever sends back; hints are rendered by the entry (see LiveModel.hint).
    # Keyless table entries follow, greyed with the reason, as launchers do: the user
    # configured them, so the picker says why they can't run instead of hiding them.
    offered = [{"label": m.label, "hint": m.hint, "text": m.text}
               for m in live.offered()]
    keyless = [{"label": m.label, "hint": m.unavailable, "text": m.text, "unavailable": True}
               for m in live_providers.models() if not m.available()]
    return {"version": _web_version(), "live_enabled": live.enabled() and bool(offered or keyless),
            "live_models": offered + keyless, "docs": DOCS_MOUNTED,
            "dive": gpt_live.ENTRY in live.offered() and {"unavailable": dive.unavailable()},
            "scratch": bool(_scratch_dir), "notes": bool(_notes_dir)}


_export_sizes: dict = {"at": float("-inf")}


@app.get("/api/export/parts")
def export_parts(sizes: bool = True):
    """Export all's choices (export.PARTS) and, with sizes, each one's size on disk,
    uncompressed. The walk takes seconds over agents' dirs, so a minute's answer is reused."""
    if sizes and time.monotonic() - _export_sizes["at"] > 60:
        _export_sizes.update(at=time.monotonic(), bytes=export.sizes())
    return [{"part": p, "label": label, "note": note, "default": on,
             "bytes": _export_sizes["bytes"][p] if sizes else None}
            for p, (label, note, on) in export.PARTS.items()]


@app.get("/api/export")
def export_all(request: Request, part: Annotated[list[str] | None, Query()] = None):
    """Export all: the parts chosen, as the CLI's flags choose them (openbus/export.py),
    streamed as the .tgz is written."""
    parts = [p for p in part or [] if p in export.PARTS]
    _audit(request, "export", "-", f"parts={','.join(parts)}")
    read, write = os.pipe()

    failed = []

    def produce():
        with suppress(BrokenPipeError), open(write, "wb") as out:  # the download was dropped
            try:
                export.export(out, parts)
            except Exception as e:  # noqa: BLE001 - raised below, so the download fails
                failed.append(e)

    def chunks():
        with open(read, "rb") as f:
            while chunk := f.read(1 << 16):
                yield chunk
        if failed:  # never a short archive that looks whole
            raise failed[0]

    threading.Thread(target=produce, daemon=True).start()
    return StreamingResponse(chunks(), media_type="application/gzip", headers={
        "Content-Disposition": f'attachment; filename="{export.filename()}"'})


# How long a /api/state long-poll holds before returning unchanged (client re-holds).
# Well under any proxy/tunnel idle timeout, matching the live stream's hold budget.
STATE_HOLD_SECONDS = 25.0
# A client that sends back an answer's `since` gets only the panes that changed after it. Each
# pane's JSON as last seen, leaving out the timers every tick moves (the app counts idle time
# from state_since), and when it changed; `since` names this process, so a restart sends all.
BOOT = str(time.time_ns())
TIMERS = ("updated_at", "idle_seconds")
_seen: dict[str, tuple[str, int]] = {}


def _history() -> History:
    history = getattr(app.state, "history", None)
    if history is None:
        raise HTTPException(status_code=503, detail="Pane history is unavailable")
    return history


@app.get("/api/restore")
def get_restore():
    """The workspace of the newest tmux server that died, with each pane's default and
    what keeps a pane from coming back, or null (docs/design/reboot-restore.md)."""
    if os.environ.get("TMUXRC_TARGET"):  # single-pane mode couldn't show what comes back
        return {"candidate": None}
    return {"candidate": restore.offer(_history())}


_restoring: set[asyncio.Task] = set()  # held so a running restore isn't collected


def _session_names() -> set[str]:
    """The live tmux server's session names; none when no server runs."""
    if not tmux.server_running():
        return set()
    return {r[0] for r in tmux.rows("list-windows", "#{session_name}")}


@app.post("/api/restore")
async def post_restore(body: RestoreBody, request: Request):
    """Restore the chosen panes of the dead server's workspace: the layout at once, then
    each agent resumed, paced, in the background. The snapshot is marked restored before
    anything is built, so a second tap or device is told it's taken."""
    if os.environ.get("TMUXRC_TARGET"):
        raise HTTPException(409, "single-pane mode (TMUXRC_TARGET) cannot show a restore")
    history = _history()
    found = await asyncio.to_thread(restore.offer, history)
    if found is None or found["server"] != body.server:
        raise HTTPException(409, "that workspace is no longer on offer")
    # Only panes the offer holds and can bring back: a pick that names nothing else must
    # not spend the offer on an empty build.
    restorable = {(wid, p["index"]) for wid, w in found["windows"].items() for p in w["panes"]
                  if not p["blocked"]}
    chosen = set(body.panes) & restorable
    if not chosen:
        raise HTTPException(422, "nothing restorable was chosen")
    # A pane whose resume account changed since the card was drawn, either way, was picked
    # for another account than it would resume on: refused before the snapshot is spent.
    elsewhere = {(wid, p["index"], p["resume_from"]) for wid, w in found["windows"].items()
                 for p in w["panes"] if (wid, p["index"]) in chosen and p.get("resume_from")}
    if elsewhere != {r for r in body.resume_from if r[:2] in chosen}:
        raise HTTPException(409, "a pane's account changed since this was shown; reload it")
    before = await asyncio.to_thread(_session_names)  # what a failed build is told apart from
    if not await asyncio.to_thread(restore.consume, history, body.server, "restored"):
        raise HTTPException(409, "that workspace is already being restored")
    _audit(request, "restore", "-", f"panes={len(chosen)}")

    def audit(action, pane, sid, outcome):
        _audit(request, action, pane, f"session={sid}", outcome=outcome)

    try:
        built = await asyncio.to_thread(restore.build, found, chosen)
    except (OSError, subprocess.CalledProcessError) as e:
        logger.warning("restore failed while building the layout", exc_info=True)
        # Offered again, a retry would build it all a second time beside what this left.
        try:
            left = await asyncio.to_thread(_session_names) - before
        except (OSError, subprocess.CalledProcessError) as unknown:
            raise HTTPException(500, f"tmux refused the layout ({e}) and can't say what it "
                                "built; the offer stays spent") from unknown
        if left:
            raise HTTPException(500, f"tmux refused part of the layout ({e}); what it built "
                                f"stays, its agents not resumed: {', '.join(sorted(left))}") from e
        await asyncio.to_thread(restore.consume, history, body.server, None)  # offer it again
        raise HTTPException(500, f"tmux refused the layout: {e}") from e
    task = asyncio.create_task(restore.launch(built, app.state.watcher, audit))
    _restoring.add(task)
    task.add_done_callback(_restoring.discard)
    return {"ok": True, "panes": len(built)}


@app.post("/api/restore/dismiss")
def dismiss_restore(body: RestoreBody, request: Request):
    """Start fresh, or keep the workspace already running: the offer goes away."""
    if not restore.consume(_history(), body.server, "dismissed"):
        raise HTTPException(409, "that workspace was already restored or dismissed")
    _audit(request, "restore_dismiss", "-")
    return {"ok": True}


def _encoded(data) -> bytes:
    """Compact UTF-8 JSON via pydantic_core (Rust), skipping FastAPI's Python
    jsonable_encoder walk on large responses (/api/state, /api/digest, /api/history).
    Non-finite floats serialize as JSON null rather than invalid NaN/Infinity tokens."""
    return to_json(data, fallback=jsonable_encoder, inf_nan_mode="null")


@app.get("/api/history")
def get_history(window: str = "24h", lead: str | None = None, before: float | None = None):
    """`before` (epoch ms) ends the range there instead of now, so a client can page back."""
    history = _history()
    if before is not None and not 0 <= before < math.inf:  # NaN fails the comparison too
        raise HTTPException(400, "before is a finite, non-negative time in epoch milliseconds")
    now = None if before is None else min(before / 1000, time.time())  # a future cutoff is now
    try:
        return Response(history.chart(window, lead=lead, now=now), media_type="application/json")
    except ValueError:
        raise HTTPException(400, "window and lead are all, or a count of hours or days "
                                 "(24h, 7d) up to 90 days") from None


@app.get("/api/history/panes")
def get_pane_runs(since: float):
    """Each pane's states since `since` (epoch ms; the client's midnight): history.pane_runs."""
    try:
        return _history().pane_runs(since / 1000, server=tmux.server_uid())
    except ValueError:
        raise HTTPException(400, "since is epoch milliseconds within the last 26 hours") from None


@app.get("/api/history/asks")
def get_asks(window: str = "7d"):
    """Every Needs-you ask of the window: pane, session, PRs, when it came and ended, and
    whether it was answered from tmux-rc (docs/design/ask-log.md)."""
    try:
        span = duration(window)
    except ValueError:
        raise HTTPException(400, "window is a count of hours or days (24h, 7d) up to 90 days") \
            from None
    now = time.time()
    return {"asks": _history().asks(now - span, now)}


class GoalBody(BaseModel):
    goal: int | None = Field(..., ge=1, le=999)  # required; an explicit null clears it


@app.put("/api/history/goal")
def put_goal(body: GoalBody, request: Request):
    _history().set_goal(body.goal)
    _audit(request, "set_goal", "-", f"goal={body.goal}")
    return {"goal": body.goal}


@app.get("/api/usage")
def get_usage(past: float = 0):
    """Each Claude, Codex, Antigravity and Gemini CLI account's plan windows, trend and
    projection; with ?past=<days>, the windows that ended in those days too (the usage
    view's sawtooth)."""
    usage = getattr(app.state, "usage", None)
    # A spent agy login's way on: the launcher that signs agy in by gcloud ADC, if one is set up.
    first = {e["label"]: e for e in reversed(_launchers())}  # new_window's lookup: first wins
    adc = next((label for label, e in first.items() if _adc_launcher(e["command"])), None)
    return {"accounts": [{**a, "adc": adc} if adc and a["provider"] == "antigravity" else a
                         for a in (usage.report(past=past) if usage else [])]}


_spend = Spend()


@app.get("/api/usage/sessions")
def get_usage_sessions(provider: str, dir: str, since: int, until: int):  # noqa: A002 - the query's name
    """Which sessions the plan usage of the Claude or Codex account signed in at `dir` came
    from, between two epoch-ms times (openbus/spend.py)."""
    if provider not in SOURCES:
        raise HTTPException(400, "only Claude and Codex accounts have usage by session")
    if until <= since:
        raise HTTPException(400, "until must be after since")
    homes = next((homes for (tool, _), a in app.state.usage.accounts.items() if tool == provider
                  and canonical(dir) in (homes := [str(h) for h in a["homes"]])), None)
    if homes is None:
        raise HTTPException(400, f"not a configured {provider} account's dir")
    found = _spend.report(provider, homes, since, until)
    # The pane each is open in: the one whose card was last read from its transcript.
    panes = {session_of(name): s["pane_id"] for s in app.state.watcher.states
             if (name := (s.get("turn") or "").partition(":")[0]).endswith(".jsonl")}
    return {**found, "sessions": [{**s, "pane": panes.get(s["id"])} for s in found["sessions"]]}


@app.get("/api/history-graph")
def get_history_graph(response: Response, days: float = 7):
    """The Fleet graph's History mode: your agent sessions of the last `days`, read from the
    agent-history index and local git, with no network or model call (docs/design/fleet-graph.md).
    A session still open in a pane carries the cost its status line gives. One read while the
    index reconciles says so in a header, so the body of an unchanged range stays the same."""
    watcher = getattr(app.state, "watcher", None)
    found = history_graph.graph(min(max(days, 0.01), 3650),
                                history_graph.pane_costs(list(watcher.states) if watcher else []))
    if found.pop("refreshing", False):
        response.headers["X-Refreshing"] = "1"
    return found


def _adc_launcher(command: str) -> bool:
    """A launcher that runs agy signed in by gcloud ADC: AGY_ADC_AUTH=true among its leading
    assignments, then agy itself, so no other entry can stand in for it and kill the pane.
    One plain command only: on a line of its own the assignment would not reach agy, and a
    stray operator or expansion fails or changes the line after the pane is already killed."""
    if set(command) & set("\n$`\\"):
        return False
    lex, words, at = shlex.shlex(command, posix=True, punctuation_chars=True), [], 0
    lex.whitespace_split, lex.commenters = True, ""  # sh: agy#note is one word
    try:  # each word as sh reads it, beside its text as written
        for word in iter(lex.get_token, None):
            words.append((word, command[at:lex.instream.tell()].lstrip()))
            at = lex.instream.tell()
    except ValueError:  # malformed quoting: sh would refuse the line
        return False
    if any(set(w) <= set(lex.punctuation_chars) for w, _ in words):  # ; && > ( and the like
        return False
    # An assignment's name is written unquoted: sh runs a quoted one as the command.
    n = sum(1 for _ in itertools.takewhile(
        lambda w: "=" in w[1] and w[1].split("=", 1)[0].isidentifier(), words))
    env = dict(w.split("=", 1) for w, _ in words[:n])
    rest = [w for w, _ in words[n:]]
    return google_quota.adc("antigravity", env) and Path((rest or [""])[0]).name == "agy"


def _nudge() -> None:
    get_prs()  # maybe nobody looked since: this starts a look, and what it finds is weighed
    app.state.pr_board.settle()
    app.state.nudge.check(get_prs())


async def _nudging() -> None:
    """The merge nudge's look at the Ready list (merge_nudge.py): reading it keeps it fresh."""
    while True:
        await asyncio.sleep(app.state.pr_board.export.nudge)
        try:
            await asyncio.to_thread(_nudge)
        except Exception:
            logger.warning("merge nudge failed", exc_info=True)


@app.get("/api/prs")
def get_prs(of: Annotated[list[str] | None, Query(max_length=64)] = None):
    """The Pull requests page (pull_requests.py): the PRs that come from the panes. Answers at
    once with what was last read; asking is what keeps it fresh. `of`, links to a few of them,
    is for a pane that shows those: it has them looked up again far less often."""
    states, held = app.state.watcher.states, getattr(app.state, "worktrees", None)
    read = app.state.pr_board.read(states, held.rows if held and held.scanned else None, *(
        [pull_requests.INDEX] if of else []))
    return app.state.nudge.annotate(pull_requests.report(
        read, states, {key for link in of if (key := pull_requests.key_of(link))} if of else None))


class HoldBody(BaseModel):
    repo: str = Field(max_length=200)
    number: int
    head: str = Field(max_length=80)
    reason: str = Field("", max_length=2000)
    until: float | None = Field(None, allow_inf_nan=False, ge=0, le=4e9)  # a Later: when it ends


@app.post("/api/prs/hold")
def hold_pr(body: HoldBody):
    """The user's Not yet or Later on a Ready PR (merge_nudge.Nudge.hold)."""
    try:
        return app.state.nudge.hold(body.repo, body.number, body.head, body.reason, body.until)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@app.get("/api/prs/diff")
def get_pr_diff(repo: str, number: int, at: str, path: str):
    """The changed lines of one file of a PR the page has, out of local git."""
    diff = app.state.pr_board.diff(repo, number, at, path)
    if diff is None:
        raise HTTPException(404, "no such file in a pull request here")
    return diff


@app.post("/api/prs/explain")
def explain_pr(repo: str, number: int, at: str):
    """What a PR the page has does and how, in the model's words (explain.py), out of local git;
    kept until what it reads changes. `at` is the diff range the page shows."""
    f = app.state.pr_board.found(repo, number)
    if not (f and f.get("local")):
        raise HTTPException(404, "its changes aren't in a clone here")
    if f["at"] != at:
        raise HTTPException(409, "it has changed since this page loaded. Tap Explain again.")
    if os.environ.get("TMUXRC_NO_LLM") == "1":
        raise HTTPException(503, "no model is set up here (TMUXRC_NO_LLM)")
    try:
        out = explain.build(f)
    except ValueError as e:
        raise HTTPException(502, f"{e}. Tap Explain to try again.") from e
    if out is None:
        raise HTTPException(502, "its changes or the model's answer were incomplete. Tap Explain "
                                 "to try again.")
    return out


@app.get("/api/prs/shot")
def get_pr_shot(repo: str, number: int, side: str, name: str, wide: bool = False):
    """A screenshot CI took of a PR, out of local git: before (base), after (head) or diff."""
    shot = app.state.pr_board.clones.shot(repo.lower(), number, side, name, 900 if wide else 120)
    if shot is None:
        raise HTTPException(404, "no such screenshot here")
    return Response(shot, media_type="image/webp")


@app.post("/api/prs/resume")
async def resume_pr_session(body: StaleBody, request: Request):
    """Resume the closed session a PR came from, in a new window, as Chat does."""
    rec: dict = {}
    result = await live.resume(body.session_id, app.state.watcher, rec)
    detail = f"session={body.session_id[:64]}"
    if not result.get("pane_id"):
        _refuse(request, "pr_resume", detail, 409, result["reason"])
    _audit(request, "pr_resume", result["pane_id"], detail)
    return _opened(result["pane_id"])


@app.get("/api/state")
async def get_state(request: Request, v: int | None = None, bg: int | None = None,
                    since: str = ""):
    """Deck state for the phone. With `?v=<version>` this LONG-POLLS: it holds until the
    watcher's state_version passes `v` (a pane switch, add/remove, label/activity change,
    or new events on any pane) or ~25s elapses, then returns the fresh state plus the new
    `version`. The client immediately re-holds with that version, so a pane switch shows
    up within the fast-poll cadence instead of a fixed 2s interval. Omitting `v` returns
    immediately (unchanged legacy behavior). `bg=1` is a hidden tab's poll, kept up for its
    icon: nobody is looking, so it does not count as a viewer. With an answer's `since`,
    `panes` holds only what changed after that answer and `ids` every pane id in order."""
    w, asked = app.state.watcher, time.monotonic_ns()  # a since must be older than the ask
    if not bg and not dive.driving.get():
        w.note_deck_poll()
    # With other machines (peers.py) the version adds their changes to this watcher's, so
    # either one ends the hold. Both only grow, and so does the sum.
    fleet = getattr(app.state, "fleet", None)
    version = w.state_version()
    # Only long-poll once the watcher has produced an initial state (version > 0).
    # A client that sends ?v=0 before the deck has ever ticked (daemon startup, or the
    # legacy first-load behavior) must get the current state now, not hold for ~25s.
    if v is not None and v == version + (fleet.seq if fleet else 0) and version > 0:
        wait = w.wait_for_state_change(version, STATE_HOLD_SECONDS)
        await (fleet.hold(wait) if fleet else wait)
    # AFTER any wait. A change wakes every open tab at once; they share one answer.
    body, packed, state, stamps = await _state_answer()
    # A tab that sent back an answer's since gets its own answer: every id, the changed panes.
    boot, _, at = since.partition(":")  # another process's, garbled or not yet issued: all panes
    if boot == BOOT and at.isascii() and at.isdigit() and len(at) < 20 and int(at) < asked:
        body = _encoded({**state, "ids": list(stamps),
                         "panes": [s for s in state["panes"] if stamps[s["pane_id"]] > int(at)]})
        packed = compress(body, 5)
    zipped = "gzip" in request.headers.get("accept-encoding", "")
    return Response(packed if zipped else body, media_type="application/json", headers={
        "Vary": "Accept-Encoding", **({"Content-Encoding": "gzip"} if zipped else {})})


def _encoded_state() -> tuple[bytes, bytes, dict, dict]:
    """The /api/state answer, plain and gzipped, made on a worker thread: for a big fleet
    that takes long enough that on the event loop every other request waited behind it.
    Also the answer itself and when each pane last changed, for a tab's changes-only answer
    (runs take turns, so _seen is this run's)."""
    state = _state()
    body = _encoded(state)
    return body, compress(body, 5), state, {i: at for i, (_, at) in _seen.items()}


_state_answer = Shared(_encoded_state)


def _state() -> dict:
    w = app.state.watcher
    push, fleet = getattr(app.state, "push", None), getattr(app.state, "fleet", None)
    # Snapshot the versions BEFORE what they count, so a change landing in between is at
    # worst sent twice, and shallow-copy each pane dict so the worker thread's in-place
    # updates (the fast tmux_active flip) can't mutate objects mid-encode.
    version = w.state_version() + (fleet.seq if fleet else 0)
    if fleet:  # each peer as it stands now: one that came back between two looks, online but
        # with no panes, would read as all its panes closed
        fleet = copy.copy(fleet)
        fleet.peers = {name: replace(peer) for name, peer in fleet.peers.items()}
    # The input row's digest is the daemon's own (classify._row_key): the phone needs its count.
    panes = [dict(s) for s in w.states]
    for s in panes:
        s.pop("input_row", None)
    if held := getattr(app.state, "worktrees", None):  # the Fleet graph's Repo and Worktree lenses
        places = {t["path"]: t for t in held.rows}
        for s in panes:
            s["worktree"] = holding(places, s.get("cwd"))
    # Each question carries what a push nonce binds: its contract digest and the input
    # generation its parse captured, plus that parse's frame. A menu answer names all
    # three, and /send refuses it once the pane holds a different ask, has taken input
    # since (a double tap, a second client, a refetch before the reparse lands), or shows
    # a different screen (advanced from the keyboard, its parse not yet published).
    # One-key questions only: no other answer sends it, and a changed fp would re-enable an
    # answered text card's buttons (app.js pendingAnswers) before its reply has landed.
    for s in panes:
        if isinstance(s.get("question"), dict) and s["question"].get("answer_style") in ONE_KEY:
            fp = ":".join((contract(s, s.get("birth"))[0],
                           str(s.get("input_generation", 0)), s.get("frame", "")))
            s["question"] = {**s["question"], "fp": fp}
    # The machine's name for the app's tab titles (docs/design/tab-icons.md): zero setup.
    host = os.environ.get("TMUXRC_HOST_NAME") or socket.gethostname().split(".")[0]
    if fleet:  # every pane says whose it is; a peer's arrive prefixed, fp and all
        panes = [{**s, "machine": host} for s in panes] + fleet.panes()
    now, seen = time.monotonic_ns(), {}
    for s in panes:
        j = json.dumps({k: x for k, x in s.items() if k not in TIMERS}, default=str)
        last = _seen.get(s.get("pane_id"))
        seen[s.get("pane_id")] = last if last and last[0] == j else (j, now)
    _seen.clear()
    _seen.update(seen)
    return {
        "version": version,  # echo: the client re-holds on it
        "since": f"{BOOT}:{now}",
        # This machine first, then each peer and whether it answers; one machine: none.
        "machines": fleet.machines(host) if fleet else [],
        "stale": w.is_stale(),
        # False until the first tick finishes: an empty `panes` then means "still loading
        # the initial parses," not "no panes" — the UI shows a spinner vs. the empty message.
        "booted": w.booted(),
        "llm_error": last_error[
            "msg"
        ],  # transient; UI shows it subtly, not a big banner
        "usage": usage_totals(),  # running tokens/cost/calls/errors for the top-bar readout
        "prefix": tmux.prefix_key(),  # compatibility fallback for older clients/peers
        "tmux_running": w.tmux_running,  # False = no server at all (e.g. after a reboot)
        "host": host,
        "scratch": list(push.news) if push else [],  # the pages that landed last (push.py)
        "scratch_rev": push.recent_rev if push else "",  # Recent scratch's: changed, read it again
        "nudge": app.state.nudge.shown,  # the Ready PRs that have waited (merge_nudge.py)
        "memory": stale.memory(),  # the dashboard warns while it is tight
        "stopped": stale.stopped(),  # stale sessions stopped here, each with a Resume
        "side_by_side": side_by_side.stamp(),  # changes with the runs: read them again
        "panes": panes,
    }


@app.get("/api/push/config")
def push_config():
    """Return the stable VAPID public key needed by PushManager.subscribe()."""
    _, public = app.state.push.store.keys()
    return {"public_key": public}


@app.post("/api/push/subscribe")
def push_subscribe(body: PushSubscriptionBody, request: Request):
    try:
        app.state.push.subscribe(body.model_dump(), request.headers.get("origin"))
    except ValueError as exc:
        _audit(request, "push_subscribe", "push", outcome=f"rejected: {exc}")
        raise HTTPException(400, str(exc)) from exc
    _audit(request, "push_subscribe", "push")
    return {"ok": True}


@app.post("/api/push/sent")
def push_sent(body: PushEndpointBody):
    """The last pushes this device's relay took, and the server's ms clock now for the app to
    place them on its own. POST: an endpoint stays out of the access log."""
    push = getattr(app.state, "push", None)
    return {"now": int(time.time() * 1000),
            "sent": push.sender.delivered(body.endpoint) if push else []}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(body: PushEndpointBody, request: Request):
    removed = app.state.push.store.remove(body.endpoint)
    _audit(request, "push_unsubscribe", "push", detail=f"removed={removed}")
    return {"ok": True, "removed": removed}


@app.post("/api/push/revoke-all")
def push_revoke_all(request: Request):
    count = app.state.push.store.revoke_all()
    _audit(request, "push_revoke_all", "push", detail=f"removed={count}")
    return {"ok": True, "removed": count}


@app.post("/api/push/answer")
def push_answer(body: PushAnswerBody, request: Request):
    try:
        pane_id, keys = app.state.push.answer(body.nonce, body.option_index)
    except (ValueError, tmux.PaneChangedError) as exc:
        _audit(request, "push_answer", "push", detail="actor=push-action",
               outcome=f"rejected: {exc}")
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        _audit(request, "push_answer", "push", detail="actor=push-action",
               outcome=f"error: {exc}"[:80])
        raise
    _audit(request, "push_answer", pane_id, detail="actor=push-action", keys=keys)
    return {"ok": True}


@app.get("/api/digest")
def get_digest():
    """Per-pane state + recent history in one GET — the endpoint for agents/scripts.
    /api/state is shaped for the phone (only NEW events per parse; the phone refetches
    the server-side event log on demand); this returns the whole picture in one shot:
    headline, activity, idle time,
    pending question, the LLM idle-summary, and the recent timestamped event history."""
    return Response(_encoded({"panes": app.state.watcher.digest()}),
                    media_type="application/json")


@app.get("/api/panes/{pane_id}/events")
def list_events(pane_id: str):
    """The pane's activity-log cache (bootstrap-seeded history + live events). The
    phone fetches this instead of accumulating client-side, so a page reload doesn't
    start the feed from zero. In memory; its tail survives a restart only for an
    unchanged screen (docs/design/activity-clock-persistence.md).
    states[].events_seq (a monotonic append counter) signals when to refetch. See
    docs/design/activity-log.md."""
    # Snapshot copy: the watcher mutates this list from its worker thread (to_thread),
    # so serializing the live object could race a concurrent extend/trim.
    return list(app.state.watcher.events_log.get(pane_id, []))


def _card(pane_id: str) -> dict:
    return next((s for s in app.state.watcher.states if s.get("pane_id") == pane_id), {})


@app.get("/api/panes/{pane_id}/prs")
def pane_prs(pane_id: str):
    """The lines each of the pane's pull requests changes, by file (pr_lines.py). Answers at
    once with what is known."""
    return app.state.pr_lines.read(_card(pane_id).get("prs") or [], app.state.worktrees.rows)


@app.get("/api/panes/{pane_id}/prs/diff")
def pane_pr_diff(pane_id: str, repo: str, number: int, at: str, path: str):
    """The changed lines of a file of one of them."""
    diff = (repo, number) in (
        (pr["repo"], pr["number"]) for pr in _card(pane_id).get("prs") or []) \
        and app.state.pr_lines.diff(repo, number, at, path)
    if not diff:
        raise HTTPException(404, "no such file in a pull request of this pane")
    return diff


@app.get("/api/panes/{pane_id}/snapshots")
def list_snapshots(pane_id: str):
    hist = app.state.watcher.snapshots.get(pane_id, [])
    return [{"id": s["id"], "ts": s["ts"]} for s in hist]


@app.get("/api/panes/{pane_id}/snapshots/{snap_id}", response_class=PlainTextResponse)
def get_snapshot(pane_id: str, snap_id: str):
    text = app.state.watcher.snapshot_text(pane_id, snap_id)
    if text is None:
        raise HTTPException(404, "snapshot not found")
    return text


def _pane_err(e: subprocess.CalledProcessError) -> HTTPException:
    """capture failures, honestly: _run turns tmux timeouts into rc 124 — that's a
    wedged tmux, not a missing pane."""
    return HTTPException(
        *((504, "tmux timed out") if e.returncode == 124 else (404, "pane not found"))
    )


# Live view (docs/design/live-view.md): long-poll — hold until the screen differs
# from what the client displays, then send the WHOLE colored frame (v1 is full
# frames by design: resize/reflow/alt-screen all reduce to "new frame", no delta
# edge cases). `frame` is a content hash, ETag-style: it's how we know the client
# is current, and the no-change answer when the hold expires idle.
LIVE_HOLD_SECONDS = 25  # under the tunnel-client's 60s request bound
LIVE_CHECK_SECONDS = 0.25  # freshness floor — server constant, not a client knob


@app.get("/api/panes/{pane_id}/live")
async def live_frame(
    # request defaults to None only so unit tests can drive the handler directly; FastAPI
    # still injects the real Request. (A `Request | None` annotation breaks FastAPI — it
    # tries to treat it as a Pydantic field — so the bare-Request default is deliberate.)
    pane_id: str,
    request: Request = None,
    frame: str = "",
    session: str = "",
):
    """One long-poll round: the client sends the hash of the frame it's showing and
    we answer with a newer colored frame, or {frame: same} after ~25s of no change
    (the client immediately re-holds). Captures run in a worker thread on a 250ms
    cadence — decoupled from the watcher, never an LLM call. An idle watched pane
    costs one request per hold; a busy one streams responses back-to-back.

    The change hash is over the RAW colored frame — every visible change (including a
    spinner tick or ticking timer) is a new frame, because live mode means live. The
    client repaints only when the rendered HTML actually differs (no-op skip otherwise),
    so full fidelity here does not flicker.

    `session` is the client's per-page-load UUID: the summable spine for live-time /
    usage telemetry (see docs/design/live-telemetry.md). We stamp presence once per
    round after the first successful capture and emit ONE telemetry record per round."""
    started = time.monotonic()
    deadline = started + LIVE_HOLD_SECONDS
    stamped = False
    while True:
        try:
            text, top, screen = await asyncio.to_thread(tmux.capture_live, pane_id)
        except subprocess.CalledProcessError as e:
            raise _pane_err(e) from None
        # Presence ONCE per round, on the FIRST successful capture: a viewer of a live
        # pane counts (even mid-hold), but a 404/wedged pane never flips has_live_viewer
        # true (that would suppress parse-throttling for a phantom viewer). Stamping every
        # 250ms iteration is needless cross-thread dict churn — one stamp per ~25s round
        # keeps the 60s presence window fresh just as well.
        if not stamped:
            _note_live_poll(pane_id)
            stamped = True
        h = tmux.frame_id(text, top, screen)  # full digest: a truncated hash could collide
        # a changed frame onto the client's hash and stall the stream
        changed = h != frame
        if changed or time.monotonic() >= deadline:
            _emit_live_round(
                request,
                pane_id,
                session,
                time.monotonic() - started,
                changed,
                len(text.encode()) if changed else None,
            )
            # changed ⇒ send the new colored frame; else unchanged, client re-holds. Every
            # answer says whether the app is full screen, so the view's Auto fit follows one
            # coming and going (openbus/fit.py), even when that leaves the text unchanged.
            alt = "a" in screen.partition(".")[0]  # the capture says (tmux.capture_rows)
            new = {"text": text, "top": top, "screen": screen} if changed else {}
            return {"frame": h, "alt": alt, **new}
        await asyncio.sleep(LIVE_CHECK_SECONDS)


# Older history, on demand (docs/design/live-view.md "Loading earlier history"). A request
# is capped so a scroll to the top can't ask tmux for a 50,000-row capture in one go.
HISTORY_MAX_LINES = 1000


@app.get("/api/panes/{pane_id}/history")
async def pane_history(pane_id: str, before: Annotated[int, Query(ge=0, le=2**31)],
                       lines: Annotated[int, Query(ge=1, le=HISTORY_MAX_LINES)] = 500):
    """Colored rows [before - lines, before) by absolute row (0 = the oldest kept), for the
    live view to prepend above its frame: `before` is the frame's `top`, then each chunk's
    `start`. `wraps`: the last row's line continues in row `before`. `screen`: the numbering
    they come from, as the live frame reports it. Read-only: captures only, never copy mode."""
    try:
        text, start, wraps, screen = await asyncio.to_thread(
            tmux.capture_history, pane_id, before, lines)
    except subprocess.CalledProcessError as e:
        raise _pane_err(e) from None
    return {"text": text, "start": start, "wraps": wraps, "screen": screen}


def _note_live_poll(pane_id: str) -> None:
    """Stamp live-viewer presence on the watcher, best-effort — the watcher may not be
    wired (e.g. the handler driven directly in a unit test), and presence must never
    break the live stream. A Dive's browser is no one looking."""
    if dive.driving.get():
        return
    try:
        app.state.watcher.note_live_poll(pane_id)
    except Exception:  # presence must never break the stream
        logger.debug("live presence stamp failed", exc_info=True)


def _emit_live_round(
    request: Request | None,
    pane_id: str,
    session: str,
    hold_s: float,
    changed: bool,
    raw_bytes: int | None,
) -> None:
    """Best-effort telemetry for one completed live round. Off the request's critical
    path (the response is already decided) and fully swallowed, so it can never break
    or slow the live stream."""
    if dive.driving.get():
        return
    try:
        w = app.state.watcher
        telemetry.emit_live(
            # Pass through as-is: an absent session (empty string) is left
            # un-attributable by emit_live, NOT collapsed under a shared id that would
            # mis-sum unrelated viewers' watch-time.
            session=session or None,
            pane_uid=f"{tmux.server_uid()}:{pane_id}",
            pane_label=w.label_for(pane_id),
            tool=w.tool_for(pane_id),
            hold_s=hold_s,
            changed=changed,
            raw_bytes=raw_bytes,
            actor=telemetry.tunnel_user(request) if request else None,
        )
    except Exception:  # live telemetry must never break the stream
        logger.debug("live emit failed", exc_info=True)


def _pane_input(pane_id: str, *, invalidate: bool = True, watcher=None,
                reply: bool | str = False):
    """push.pane_input on the app's watcher unless one is given."""
    return pane_input(watcher or getattr(app.state, "watcher", None), pane_id,
                      invalidate=invalidate, reply=reply)


def _input_attempt(pane_id: str, deliver: Callable, *args, watcher=None, reply: bool = False,
                   typed: bool = False, stop: threading.Event | None = None):
    """deliver(*args) inside _pane_input, synchronously: run it in a worker thread whole.
    Cancelling an await does not stop the thread behind it, so a context held around
    `await asyncio.to_thread(...)` would reparse while the delivery is still typing.
    `typed`, a message and its Enter: push.Held, and nothing sent, if the pane shows choices
    (push.typed_held), checked under the send lock its keys then go in under, so no other
    sender of ours lands in between; ahead of pane_input, as a hold sends nothing. A set
    `stop` (_attempt) sends nothing either."""
    def stopped() -> None:  # its caller gave up while it waited
        if stop is not None and stop.is_set():
            raise asyncio.CancelledError

    watcher = watcher or getattr(app.state, "watcher", None)
    with tmux._pane_lock(pane_id):  # noqa: SLF001 - reentrant; the delivery retakes it
        stopped()
        if typed and (why := push.typed_held(watcher, pane_id)):
            raise push.Held(why)
        stopped()
        with _pane_input(pane_id, watcher=watcher, reply=reply):
            return deliver(*args)


async def _attempt(attempt: Callable, *args, **kwargs):
    """attempt(*args, **kwargs) (_input_attempt, _draft_attempt, live._snooze) in a worker
    thread, stopped if the await is cancelled (Live Chat ending) before it acts; once it has, it
    finishes. Shielded, so a worker still queued behind a busy executor runs anyway, sees `stop`
    and drops what it staged; its late outcome is consumed."""
    stop = threading.Event()
    work = asyncio.ensure_future(asyncio.to_thread(partial(attempt, *args, stop=stop, **kwargs)))
    work.add_done_callback(lambda t: t.cancelled() or t.exception())
    try:
        return await asyncio.shield(work)
    finally:
        stop.set()


@app.post("/api/panes/{pane_id}/send")
def send(pane_id: str, body: SendBody, request: Request):
    detail = f"enter={body.enter} literal={body.literal}"
    # Resolve to the pane's own id and send to THAT. "%3", "work:0.0" and a label can all
    # name one pane, and send_keys locks per pane id — two spellings would take two locks
    # and interleave into the same draft. The lookup is the validation we already do here,
    # so canonicalizing costs nothing; doing it inside send_keys would put a list-panes
    # subprocess on every keystroke. Audits keep the caller's spelling, which is what the
    # client actually asked for.
    pane = _find_pane(request, "send_keys", pane_id, detail, body.keys)
    # A menu digit (or a key-style key) means nothing on its own: the "1" that said Yes to
    # one ask says Yes to whatever replaced it. So a one-key answer names its question,
    # claimed under the send lock exactly as a push action is.
    w, fp = app.state.watcher, body.question
    birth = w.pane_birth(pane.id) if fp else None  # the incarnation the question names

    shown = []  # the screen a menu answer lands on, read under the send lock

    def claim() -> None:
        digest, generation, frame = fp.split(":")  # a malformed token: ValueError, 409
        claim_question(w, pane.id, digest, int(generation), frame)
        shown.append(_screen(pane.id))

    def same_picker() -> None:
        # The whole guard on a cursor walk, under the send lock: the picker, from its
        # screen (the command a generic "Proceed?" approves included), must hash exactly as
        # in the frame the step was computed from, so the step is right for that screen and
        # for no other: a replaced or redrawn picker, a moved highlight, another pane under
        # a recycled id all change it. A screen that hashes the same takes the key as the
        # walk meant it, which is why nothing about the key, row or pane is checked apart.
        # The check and the key are two tmux calls: a keystroke at the desk landing between
        # them is beyond any remote send's reach, and the walk rereads after every step.
        try:
            screen = tmux.capture_pane(pane.id, mark_dim=True)
        except subprocess.CalledProcessError as e:  # closed since find_pane: refuse, reread
            raise tmux.PaneChangedError(f"The pane closed; nothing was sent: {e}") from e
        if not body.picker or picker_digest(screen, body.prompt) != body.picker:
            msg = f"The picker {body.prompt!r} changed since it was read; nothing was sent."
            raise tmux.PaneChangedError(msg)

    is_prefix = body.prefix and not body.literal
    guard = claim if fp else None if body.picker is None else same_picker
    audit_key = "prefix" if is_prefix else body.keys
    try:
        with _pane_input(pane.id, invalidate=not fp,  # a menu answer's claim bumps it
                         reply=_is_reply(w, pane.id, body)):
            if is_prefix:
                tmux.send_prefix(pane.id, expected_pid=birth, guard=guard)
            else:
                tmux.send_keys(pane.id, body.keys, enter=body.enter, literal=body.literal,
                               expected_pid=birth, guard=guard)
    except Exception as e:
        # Keys refused at a password prompt are probably the password: never recorded.
        audit_keys = None if isinstance(e, tmux.PasswordPromptError) else audit_key
        _audit(request, "send_keys", pane_id, detail, audit_keys, outcome=f"error: {e}"[:80])
        if isinstance(e, (tmux.PaneChangedError, ValueError)):
            # The watcher reuses a card while its fingerprint holds, and that ignores
            # repaints (a timer, a cost) the picker digest counts: reread, so a refused
            # walk can go again on the next parse instead of staying refused.
            app.state.watcher.request_reparse(pane.id)
            raise HTTPException(409, str(e)) from e
        raise
    _audit(request, "send_keys", pane_id, detail, audit_key)
    # A walk's step forces a second reparse once /send has read the redraw back: the one
    # pane_input forced as the key was queued can read the answered dialog still up.
    after = {} if body.picker is None else _picker_after(pane.id, body)
    if after:
        w.request_reparse(pane.id)
    # A digit the widget ignores (Codex's trust dialog and "1") leaves the card saying so
    # instead of waiting on an agent that never heard it.
    if shown and shown[0] is not None and not _redrawn(pane.id, shown[0]):
        after = {"took": False}
    return {"ok": True, **after}


def _screen(pane_id: str, *, mark_dim: bool = False) -> str | None:
    try:
        return tmux.capture_pane(pane_id, mark_dim=mark_dim)
    except subprocess.CalledProcessError:  # closed: nothing to compare
        return None


def _redrawn(pane_id: str, before: str) -> bool:
    """Whether the screen moves off `before` within the settle window, past the timer
    and spinner churn that redraws it with no answer at all."""
    was = _fingerprint(before)
    for _ in range(PICKER_SETTLE_POLLS):
        time.sleep(PICKER_SETTLE_S)
        if (now := _screen(pane_id)) is None or _fingerprint(now) != was:
            return True
    return False


def _is_reply(w, pane_id: str, body: SendBody) -> bool | str:
    """Whether these keys reply to the pane, which wakes a snoozed one even if the agent
    ignores them: a menu answer (then its key, for the ask log), a submitted draft, an
    Enter, or a walk's select. Typing and a walk's other steps do not."""
    q = next((s.get("question") for s in getattr(w, "states", ())
              if s.get("pane_id") == pane_id), None)
    q = q if isinstance(q, dict) else {}
    if body.question:  # claimed against the screen, so the card is the one answered
        return push.chosen(q, body.keys) or True
    if body.literal:  # only typed text gets the Enter (tmux.send_keys)
        return body.enter
    if body.picker is None:
        return body.keys in ("Enter", "KPEnter", "C-m")
    keymap = q.get("keymap")
    return isinstance(keymap, dict) and body.keys == keymap.get("select")


def _picker_after(pane_id: str, body: SendBody) -> dict:
    """The digest of the screen a walk's key made, read off a capture as soon as it redraws
    (or a second on, for a key that moved nothing): the next step is held to it, and an
    unchanged one says the key moved nothing. Null where the picker can no longer be found."""
    digest = None
    for _ in range(PICKER_SETTLE_POLLS):
        time.sleep(PICKER_SETTLE_S)
        if (screen := _screen(pane_id, mark_dim=True)) is None:  # the pane closed
            return {"picker": None}
        digest = picker_digest(screen, body.prompt)
        if digest != body.picker:  # redrawn, or the picker is gone
            break
    # Answered and erased: the card leaves Needs you now, not a model parse later. Gone
    # from two frames apart, so a repaint caught blank in between does not count.
    if not digest and prompt_gone(screen, body.prompt):
        time.sleep(PICKER_SETTLE_S * 3)
        if (screen := _screen(pane_id, mark_dim=True)) is None:  # its card is going anyway
            return {"picker": None}
        digest = picker_digest(screen, body.prompt)  # repainted: the walk goes on from this
        if not digest and prompt_gone(screen, body.prompt):
            app.state.watcher.drop_question(pane_id, body.prompt)
    return {"picker": digest}


@app.post("/api/panes/{pane_id}/click")
def click(pane_id: str, body: ClickBody, request: Request):
    """A tap on the live terminal, forwarded as a mouse click when the pane's app takes
    them (tmux.click). `sent: false` is a normal answer — the tap landed on a shell, or
    on history — so the client just lets it be a tap."""
    def deliver(pane: tmux.Pane) -> bool:
        with _pane_input(pane.id):
            return tmux.click(pane.id, body.from_bottom, body.col, expected_pid=pane.pid,
                              expected_text=body.text, expected_shown=body.shown,
                              expected_frame=body.frame)
    return {"sent": _mouse("click", pane_id, f"from_bottom={body.from_bottom} col={body.col}",
                           request, deliver)}


class FitBody(BaseModel):
    cols: int = Field(ge=1)
    force: bool = False  # a choice made for this pane: fit even with a terminal attached
    mode: Literal["width", "tall", "auto", "off"] = "width"
    rows: int = Field(default=0, ge=0, le=2000)  # the tall height


@app.post("/api/panes/{pane_id}/fit")
def fit_width(pane_id: str, body: FitBody, request: Request):
    """Fit the pane's window width to the phone (openbus/fit.py), posted as the terminal
    opens, on zoom or resize, and on the toggle. A POST, never part of the live GET: it
    resizes a real terminal, and the preview sandbox relies on GETs changing nothing.
    `attached` says a terminal is attached, the one case the toggle matters."""
    detail = f"cols={body.cols} force={body.force} mode={body.mode} rows={body.rows}"
    try:
        attached = fit.view(pane_id, body.cols, body.force, body.mode, body.rows)
    except subprocess.CalledProcessError as e:
        _audit(request, "fit", pane_id, detail, outcome=f"error: tmux rc {e.returncode}")
        raise _pane_err(e) from None
    _audit(request, "fit", pane_id, detail)
    return {"attached": attached}


@app.post("/api/panes/{pane_id}/wheel")
def wheel(pane_id: str, body: WheelBody, request: Request):
    """Scroll-wheel notches for the pane's own app, from the live view's overscroll past
    its top (tmux.wheel). `sent: false` means the app keeps no history of its own — the
    view already shows everything tmux has — and the client stops asking. No reparse: a
    scroll changes what is on screen, not what the agent is doing."""
    return {"sent": _mouse("wheel", pane_id, f"lines={body.lines}", request,
                           lambda pane: tmux.wheel(pane.id, body.lines, expected_pid=pane.pid))}


def _mouse(action: str, pane_id: str, detail: str, request: Request,
           deliver: Callable[[tmux.Pane], bool]) -> bool:
    """Deliver a synthesized mouse report to the canonical pane (the per-pane lock is
    keyed on it, as in send()) and audit every outcome, refusals included."""
    try:
        sent = deliver(_find_pane(request, action, pane_id, detail))
    except subprocess.CalledProcessError as e:
        _audit(request, action, pane_id, detail, outcome=f"error: tmux rc {e.returncode}")
        raise _pane_err(e) from e
    except tmux.PaneChangedError as e:
        _refuse(request, action, detail, 409, str(e), pane=pane_id, audited="pane changed")
    _audit(request, action, pane_id, detail, outcome="ok" if sent else "not sent")
    return sent


@app.get("/api/launchers")
def launchers():
    """The dock '+' menu's entries — labels/icons only. Launcher commands never leave the
    daemon: the phone posts a label back and the lookup happens server-side (see new_window).
    `more` carries each missing agent's install command, for display only: its Install posts
    the agent's name back (install_agent)."""
    # `unavailable` (absent when the command resolves) lets the dialog say WHY a
    # configured launcher can't run instead of offering a button that opens a window
    # which dies in milliseconds. Never hide the entry: the user configured it, so the
    # reason has to be visible. The exception is a default entry nobody configured that
    # can't run: hidden beside a configured list, and in the stock one when the agent has an
    # installer, which Try another agent offers when the programs it needs are found.
    # Single-pane mode installs nothing.
    out = []
    server = tmux.server_path()  # once: the same answer for every entry
    path = _install_path(server)
    missing = [n for n, a in AGENTS.items()
               if agents.install(n) and _absent(a["commands"], path) == a["commands"]]
    more = [] if os.environ.get("TMUXRC_TARGET") else _more_agents(missing, path)
    for e in _launchers():
        # The PATH a window would run on; with no server, as new_session starts one (server_env).
        why = _unavailable(e["command"], path)
        if why and e.get("auto") and (os.environ.get("TMUXRC_LAUNCHERS") or e["icon"] in missing):
            continue
        item = {"label": e["label"], "icon": e["icon"], "provider": e.get("provider", "")}
        if why:
            item["unavailable"] = why
        if why := side_by_side.solo(e):
            item["solo"] = why  # why it cannot join a side-by-side run
        out.append(item)
    return {"launchers": out, "more": more}


def _absent(programs: list | tuple, path: str | None) -> list:
    """Those of `programs` not on `path`, the PATH a pane of ours would get; none when that
    can't be told."""
    return [p for p in programs if _unavailable(p, path)]


def _more_agents(names: list[str], path: str | None) -> list[dict]:
    """New session's Try another agent: each of the missing agents `names` that can be
    installed now (its installer's programs are found and no install of it still runs), with
    the command that installs it."""
    panes = _panes() if names else []
    return [{"name": name, "label": a["label"], "desc": a["desc"], "icon": a["icon"],
             "source": source, "command": line, "login": bool(a.get("login"))}
            for name in names
            for a, (source, tools, line) in [(AGENTS[name], agents.install(name))]
            if not (_busy(name, panes) or _absent(tools, path))]


def _panes() -> list:
    """Every pane, or none when there is no tmux server to ask."""
    try:
        return tmux.list_panes()
    except (subprocess.CalledProcessError, OSError):
        return []


def _busy(name: str, panes: list) -> str | None:
    """Why agent `name` can't be installed again yet: its installer still runs, as the pane's
    process is still the `sh -c` that runs the command rather than the shell it ends in."""
    line = agents.install(name)[2]
    session = next((p.session for p in panes if p.session.startswith(f"install-{name}")
                    and line in tmux.proc_read(p.pid, "cmdline")), None)
    return session and f"Still installing, in session {session}."


def _install_path(path: str | None) -> str | None:
    """The PATH an install pane gets: the tmux server's, or with no server running, the login
    shell's that new_session starts one with; None when tmux can't say either way."""
    try:
        return path if path is not None or tmux.server_running() else tmux.server_env().get("PATH")
    except (subprocess.CalledProcessError, OSError):  # a wedged server, no tmux: don't know
        return None


@app.post("/api/agents/{name}/install")
def install_agent(name: str, request: Request):
    """Install a known agent in a tmux session of its own, so the user watches it, sees any
    error and signs in there. The request names a registry key and nothing else: the command
    is the registry's (agents.install). Once it succeeds the agent starts there, so the user
    lands in it, and a shell stays open after either ends. A second try gets a session of
    its own, beside the first."""
    refuse = partial(_refuse, request, "install_agent", f"agent={name[:40]!r}")
    _single_pane(refuse, "an install")
    if not (how := agents.install(name)):
        refuse(404, "unknown agent")
    path, panes = _install_path(tmux.server_path()), _panes()
    if path is not None and _absent(AGENTS[name]["commands"], path) != AGENTS[name]["commands"]:
        refuse(409, f"{AGENTS[name]['label']} is already installed.")
    if why := _busy(name, panes):
        refuse(409, why)
    if lack := _absent(how[1], path):
        refuse(400, f"Needs {' and '.join(lack)}, which tmux can't find on its PATH.")
    taken = {p.session for p in panes}
    session = next(s for n in itertools.count(1)
                   if (s := f"install-{name}" + (f"-{n}" if n > 1 else "")) not in taken)
    # An npm install (--prefix ~/.local) puts the agent in ~/.local/bin, which a login
    # profile adds to PATH only where it existed at login.
    run = f'PATH="$HOME/.local/bin:$PATH" {AGENTS[name]["commands"][0]}'
    pane_id = tmux.new_session(session, str(Path.home()),
                               ["/bin/sh", "-c", f'{how[2]} && {run}; exec "${{SHELL:-sh}}"'],
                               AGENTS[name]["label"])
    _audit(request, "install_agent", pane_id, f"agent={name!r}")
    return _opened(pane_id)


@app.post("/api/windows")
def new_window(body: NewWindowBody, request: Request):
    """Open a new window in `session` running a CONFIGURED launcher. The label→command
    mapping lives in the daemon so this endpoint can't be handed arbitrary strings —
    anything not in the config is refused (and audited)."""
    # !r + a cap: both fields are client-supplied, and an audit line is one line. A
    # newline in `session` would otherwise forge a second record in the log.
    detail = f"session={body.session[:80]!r} launcher={body.launcher[:80]!r}" + (
        f" replace={body.replace[0][:20]!r}" if body.replace else "")
    refuse = partial(_refuse, request, "new_window", detail)
    entry = _configured(body.launcher, refuse)
    if not any(p.session == body.session for p in tmux.list_panes()):
        refuse(404, "session not found")
    # Check the command EXISTS before opening a window for it. Without this the window
    # is created, the shell exits instantly ("command not found"), the pane is gone
    # before the phone can select it, and the only thing the user sees is a bogus
    # "could not focus this pane" — a third-order symptom of a PATH problem.
    why = _unavailable(entry["command"], tmux.session_path(body.session))
    if why:
        refuse(400, why, audited="command not found")
    command = _on_account(entry, body.account)
    if command is None:
        refuse(404, "unknown account")
    if body.replace:
        pane = tmux.find_pane(body.replace[0])
        state = _card(pane.id) if pane else {}
        if not (pane and pane.pid == body.replace[1] == state.get("birth")
                and pane.session == body.session and state.get("activity") == "quota_blocked"
                and app.state.watcher.pane_parse_valid(pane.id)):  # not a card kept from before
            refuse(409, "that pane is no longer quota-blocked")
        if not _adc_launcher(entry["command"]):  # the config changed since the card was drawn
            refuse(409, "that launcher does not run agy on gcloud")
        if not plan_usage.personal_agy(pane.pid):
            refuse(409, "that pane no longer runs agy on its personal login")
    try:
        restarted = body.replace and tmux.respawn(pane.id, command, pane.cwd, pane.pid)
        pane_id = pane.id if body.replace else tmux.new_window(body.session, entry["label"],
                                                               command)
    except Exception as e:
        _audit(request, "new_window", "-", detail, outcome=f"error: {e}"[:80])
        raise
    if body.replace and not restarted:  # tmux found another process in it by then
        refuse(409, "that pane is no longer quota-blocked")
    _audit(request, "new_window", pane_id, detail)
    return _opened(pane_id)


def _configured(label: str, refuse) -> dict:
    """The configured launcher of that label, or `refuse`d."""
    return next((e for e in _launchers() if e["label"] == label), None) \
        or refuse(404, "unknown launcher")


def _on_account(entry: dict, account: str | None) -> str | list[str] | None:
    """The launcher's command, pinned to `account` (a listed profile's dir) if one is
    asked for; None when that is no account of the launcher's provider. agy, with no session
    default to fall back on, goes on its one signed-in account when it has one and that is
    not ~/.gemini."""
    provider = entry.get("provider")
    if account is None and provider == "antigravity":
        lone = [p for p in accounts.profiles() if p["provider"] == provider and p["signed_in"]]
        account = lone[0]["dir"] if len(lone) == 1 and not lone[0]["default"] else None
    if account is None:
        return entry["command"]
    profile = accounts.find(account, provider) if provider in accounts.PROVIDERS else None
    return profile and accounts.command(profile["provider"], profile["dir"], entry["command"])


@app.post("/api/help")
def help_start(request: Request):
    """Have an agent map what needs the user (help_session.py), in the background: its page
    lands as scratch news, and `ready` says a run already working has drawn it. The first
    launcher in the New session list that can be handed a prompt."""
    refuse = partial(_refuse, request, "help", "")
    _single_pane(refuse, "the Catch up session")
    if not _scratch_dir:
        refuse(409, "its page goes on Scratch, which is not set up here (TMUXRC_SCRATCH_DIR)")
    path = tmux.server_path()
    launcher = next((e for e in _launchers() if not (
        side_by_side.solo(e) or _unavailable(e["command"], path))), None)
    if launcher is None:
        refuse(409, "no agent in the New session list can be started with a request")
    try:
        got = help_session.tap(launcher, Path(_scratch_dir), list(app.state.watcher.states),
                               _local_url(), app.state.usage.report())
    except ValueError as e:
        refuse(409, str(e))
    except (OSError, subprocess.CalledProcessError, tmux.PaneChangedError) as e:
        refuse(502, f"its session did not start: {type(e).__name__}")
    _audit(request, "help", got["pane"], got["how"])
    _opened(got["pane"])
    return {"page": f"/scratch/{help_session.PAGE}/", **got}


@app.post("/api/launchers/models")
def launcher_models_route(body: ModelsBody):
    """A POST, as it starts the agent: a foreign page must not (BrowserOriginMiddleware)."""
    run = _side_by_side(None, side_by_side.get, body.run) if body.run else None
    return launcher_models(body.launcher, body.cwd, body.account, run)


def launcher_models(launcher: str, cwd: str = "~", account: str | None = None,
                    run: dict | None = None):
    """The models a side-by-side entry may name: the launcher's own, or what its agent lists."""
    entry = _configured(launcher, partial(_require, None))
    try:
        return {"models": side_by_side.models(entry, os.path.expanduser(cwd),
                                              side_by_side.account(
                                                  launcher, account, entry.get("provider", "")),
                                              run)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        raise HTTPException(502, f"{launcher} did not list its models") from e


@app.get("/api/side-by-side")
def side_by_side_runs():
    shoot = [_sidecars] if _scratch_dir else []  # as the gallery asks for what it lacks
    server = tmux.server_uid()  # an entry opened on another is on none of these panes
    return {"runs": side_by_side.listing(list(app.state.watcher.states), *shoot, now=server),
            "most": side_by_side.MOST, "longest": side_by_side.LONGEST, "server": server,
            "quick": {"unset": quick_read.unset(), "cents": quick_read.cents()}}


@app.post("/api/side-by-side/source")
def side_by_side_source(body: SourceBody):
    """The commit a run from `cwd` would start at, what is uncommitted there, and the account
    each agent would be on. A POST: git
    may run the folder's own helpers (fsmonitor), and a foreign page must not pick the folder."""
    if body.run:  # its commit is kept in the repository, also once the checkout is gone
        run = _side_by_side(None, side_by_side.get, body.run)
        return {k: run[k] for k in ("repo", "base", "from")} | {
            "accounts": side_by_side.starts_on(run["repo"])}
    try:
        found = side_by_side.source(os.path.expanduser(body.cwd))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return found | {"accounts": side_by_side.starts_on(found["repo"])}


@app.get("/api/side-by-side/repos")
def side_by_side_repos():
    """Repositories to offer: main checkouts past sessions ran in, then those panes sit in."""
    held = getattr(app.state, "worktrees", None)
    seen = [*agent_history.recent_dirs(), *(w["path"] for w in (held.rows if held else []))]
    return {"repos": side_by_side.repos(seen)}


def _side_by_side_pick(e: SideBySideEntry, cwd: str, path: str | None, refuse,
                       run: dict | None = None) -> tuple[dict, str | None, str | None]:
    """The launcher, model and account a tap asked for, each checked against what is offered."""
    entry = _configured(e.launcher, refuse)
    if why := side_by_side.solo(entry) or _unavailable(entry["command"], path):
        refuse(400, f"{e.launcher}: {why}")
    try:
        account = side_by_side.account(e.launcher, e.account, entry.get("provider", ""))
    except ValueError as gone:
        refuse(409, str(gone))
    if e.model is not None and e.model not in launcher_models(
            e.launcher, cwd, account, run)["models"]:
        refuse(422, f"{e.launcher} does not list that model")
    return entry, e.model, account


@app.post("/api/side-by-side")
def side_by_side_start(body: SideBySideBody, request: Request):
    """Send one prompt to several configured launchers, each in a worktree of its own."""
    detail = f"cwd={body.cwd[:120]!r} entries={[e.launcher[:40] for e in body.entries]!r}"
    refuse = partial(_refuse, request, "side_by_side", detail)
    _single_pane(refuse, "a side-by-side run")
    if not body.prompt.strip():
        refuse(422, "Write the prompt to send.")
    path = tmux.server_path()
    picks = [_side_by_side_pick(e, body.cwd, path, refuse) for e in body.entries]
    try:
        run = side_by_side.create(os.path.expanduser(body.cwd), body.prompt.strip(), picks,
                                  body.seen, body.usual)
    except (ValueError, OSError) as e:
        refuse(409, str(e))
    for e in run["entries"]:
        _audit(request, "side_by_side", e.get("pane", "-"), f"run={run['id']}",
               outcome=e.get("error", "ok"))
        if e.get("pane"):
            _opened(e["pane"])
    app.state.watcher.nudge()  # the runs are no pane's: the other clients read them now
    return side_by_side.shown(run["id"], list(app.state.watcher.states))


def _side_by_side(request: Request | None, act: Callable, *args):
    """One call on a run, its refusals as statuses, audited when it changes something."""
    try:
        return act(*args)
    except (LookupError, ValueError, subprocess.CalledProcessError) as e:
        status = 404 if isinstance(e, LookupError) else 409
        why = str(e) if not isinstance(e, subprocess.CalledProcessError) else "tmux refused"
        if request:
            _refuse(request, f"side_by_side_{act.__name__}", f"{args}"[:80], status, why)
        raise HTTPException(status, why) from e


@app.post("/api/side-by-side/{run_id}/{entry:int}")
def side_by_side_facts(run_id: str, entry: int):
    """A POST, as another site's page can't send one: git may run the user's own filters."""
    return _side_by_side(None, lambda: side_by_side.facts(side_by_side.get(run_id), entry))


@app.post("/api/side-by-side/{run_id}/pick")
def side_by_side_pick(run_id: str, body: SideBySidePick, request: Request):
    run = _side_by_side(request, side_by_side.pick, run_id, body.entry)
    _audit(request, "side_by_side_pick", "-", f"run={run['id']} entry={body.entry}")
    app.state.watcher.nudge()
    return side_by_side.shown(run["id"], list(app.state.watcher.states))


@app.post("/api/side-by-side/{run_id}/read")
def side_by_side_read(run_id: str, request: Request):
    """Ask a model where a run's results agree and differ, on the user's tap: one paid call."""
    _side_by_side(request, quick_read.read, run_id, list(app.state.watcher.states),
                  app.state.watcher.nudge)
    _audit(request, "side_by_side_read", "-", f"run={run_id[:20]}")
    return side_by_side.shown(run_id, list(app.state.watcher.states))


@app.post("/api/side-by-side/{run_id}/review")
def side_by_side_review(run_id: str, body: ReviewBody, request: Request):
    """Send one agent to review what a run's agents made, in a window of its own."""
    refuse = partial(_refuse, request, "side_by_side_review",
                     f"run={run_id[:20]} launcher={body.launcher[:40]!r}")
    _single_pane(refuse, "a new window")
    run = _side_by_side(request, side_by_side.get, run_id)
    picked = _side_by_side_pick(body, run["repo"], tmux.server_path(), refuse, run)
    try:
        made = side_by_side.review(run_id, *picked, transcripts=body.transcripts,
                                   usual=body.usual)["review"]
    except (ValueError, OSError) as e:
        refuse(409, str(e))
    _audit(request, "side_by_side_review", made.get("pane", "-"), f"run={run_id[:20]}",
           outcome=made.get("error", "ok"))
    if made.get("pane"):
        _opened(made["pane"])
    app.state.watcher.nudge()
    return side_by_side.shown(run_id, list(app.state.watcher.states))


@app.post("/api/side-by-side/{run_id}/continue")
async def side_by_side_continue(run_id: str, body: SideBySideEntryBody, request: Request):
    """Go on with the pick, on the user's tap: its pane, its session resumed in a new window,
    or a fresh agent in its folder."""
    detail = f"run={run_id[:20]} entry={body.entry}"
    refuse = partial(_refuse, request, "side_by_side_continue", detail)
    _single_pane(refuse, "a new window")
    try:
        pane, how = await side_by_side.carry_on(run_id, body.entry, _launchers(),
                                                app.state.watcher)
    except LookupError as e:
        refuse(404, str(e))
    except (ValueError, OSError) as e:
        refuse(409, str(e))
    _audit(request, "side_by_side_continue", pane, f"{detail} {how}")
    _opened(pane)
    return {"pane": pane, "how": how, "run": await asyncio.to_thread(
        side_by_side.shown, run_id, list(app.state.watcher.states))}


@app.post("/api/side-by-side/{run_id}/commit")
def side_by_side_commit(run_id: str, body: SideBySideEntryBody, request: Request):
    """Commit an entry's uncommitted work to its branch, as the user, on their tap."""
    run = _side_by_side(request, side_by_side.commit, run_id, body.entry)
    _audit(request, "side_by_side_commit", "-", f"run={run['id']} entry={body.entry}")
    app.state.watcher.nudge()
    return side_by_side.shown(run["id"], list(app.state.watcher.states))


@app.post("/api/teleport")
def teleport_session(body: TeleportBody, request: Request):
    """Continue a Claude Code cloud session in a new window of `session` (teleport.py).
    Like a launcher, the request never carries a command: it names a session id, and the
    argv is built here around the fixed `claude --teleport`."""
    sid = teleport.session_id(body.cloud)
    detail = f"session={body.session[:80]!r} cloud={sid or body.cloud[:80]!r}"
    refuse = partial(_refuse, request, "teleport", detail)
    _single_pane(refuse, "a teleported session")
    if not sid:
        refuse(422, "Paste a claude.ai/code session link or its id.")
    if not any(p.session == body.session for p in tmux.list_panes()):
        refuse(404, "session not found")
    if why := _unavailable("claude", tmux.session_path(body.session)):
        refuse(400, why)
    profile = accounts.find(body.account, "claude") if body.account else None
    if body.account and not profile:
        refuse(404, "unknown account")
    # One account for the lookup and the launch: what a window there inherits from tmux
    # (its HOME too, which may not be the daemon's), the chosen profile over it, pinned.
    env = {**tmux.show_env(fresh=True), **tmux.show_env(body.session, fresh=True)}
    if profile:
        env[accounts.ENV["claude"]] = "" if profile["default"] else profile["dir"]
    config = plan_usage.home("claude", env)
    try:
        info = teleport.describe(teleport.fetch(config, sid, time.time()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        status = getattr(e, "code", None)  # an HTTPError's; the rest never reached claude.ai
        if status == HTTPStatus.NOT_FOUND:
            refuse(404, "This account has no cloud session with that id.")
        if status not in (None, HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            refuse(502, f"claude.ai answered {status} for that session.")
        if status is None and isinstance(e, (urllib.error.URLError, TimeoutError)):
            refuse(502, "claude.ai could not be reached for that session.")
        # No credentials file, or a token that is expired or refused: Claude Code renews
        # it when it next runs on this account, and tmux-rc never writes that file.
        refuse(409, "This Claude account's sign-in could not be used. Open Claude on it "
                    "once, then try again.")
    cwd = None
    if info["repo"]:
        watcher = getattr(app.state, "watcher", None)
        open_in = [s.get("cwd") for s in (watcher.states if watcher else [])]
        cwd = teleport.checkout(
            info["repo"], [d for d in open_in + agent_history.recent_dirs() if d])
        if cwd is None:
            refuse(409, f"No checkout of {info['repo']} was found here. Clone it and open "
                        "a session in it, then try again.")
    argv = teleport.command(sid, info)
    command = accounts.pinned("claude", env.get(accounts.ENV["claude"]), argv)
    try:
        pane_id = tmux.new_window(body.session, info["title"][:40] or "teleport", command, cwd)
    except Exception as e:
        _audit(request, "teleport", "-", detail, outcome=f"error: {e}"[:80])
        raise
    _audit(request, "teleport", pane_id, detail)
    return {**_opened(pane_id), "repo": info["repo"], "also": info["also"]}


def _refuse(request: Request, action: str, detail: str, status: int, why: str, *,
            pane: str = "-", audited: str = "", **extra) -> NoReturn:
    """Audit a refusal, by its reason or a shorter `audited` one, and answer with it."""
    _audit(request, action, pane, detail, outcome=f"rejected: {audited or why}"[:80])
    raise HTTPException(status, {"message": why, **extra} if extra else why)


def _find_pane(request: Request, action: str, pane_id: str, detail: str = "",
               keys: str | None = None) -> tmux.Pane:
    """The pane, or a 404 that is audited too: probing for pane ids is exactly the traffic a
    forensic reader wants to see."""
    pane = tmux.find_pane(pane_id)
    if pane is None:
        _audit(request, action, pane_id, detail, keys, outcome="rejected: pane not found")
        raise HTTPException(404, "pane not found")
    return pane


def _single_pane(refuse, what: str):
    """Single-pane mode publishes only its target, so a new pane could never appear (the
    history tools are withheld for the same reason: agent_history.offered)."""
    if os.environ.get("TMUXRC_TARGET"):
        refuse(409, f"single-pane mode (TMUXRC_TARGET) cannot show {what}")


def _local_accounts() -> dict:
    watcher = app.state.watcher
    return accounts.report(list(watcher.states), watcher.pane_birth)


_accounts_answer = Shared(_local_accounts)  # every open tab asks as a pane opens or closes


@app.get("/api/accounts")
async def get_accounts():
    """The agent accounts (accounts.py), the panes on each, and sessions' defaults."""
    return await _accounts_answer()


@app.post("/api/accounts")
def add_account(body: AccountBody, request: Request):
    """Create or reuse a config dir and list it; the sign-in is the provider's own, in a
    window opened by /api/accounts/login."""
    detail = f"provider={body.provider} dir={body.dir[:120]!r} link={body.link!r}"[:240]
    try:
        added = accounts.add(body.provider, body.dir, body.label, body.link)
    except FileExistsError as e:
        _refuse(request, "add_account", detail, 409, str(e))
    except (ValueError, OSError) as e:
        _refuse(request, "add_account", detail, 422, str(e))
    _audit(request, "add_account", "-", detail)
    return added


@app.put("/api/accounts")
def edit_account(body: AccountEditBody, request: Request):
    """Rename an account (its label only), forget it (off the list; nothing deleted) or turn
    its agent's animations off."""
    detail = (f"dir={body.dir[:120]!r} label={body.label!r} forget={body.forget} "
              f"still={body.still}")[:240]
    try:
        accounts.edit(body.dir, body.label, forget=body.forget, still=body.still)
    except LookupError as e:
        _refuse(request, "edit_account", detail, 404, str(e))
    except (ValueError, OSError) as e:
        _refuse(request, "edit_account", detail, 422, str(e))
    _audit(request, "edit_account", "-", detail)
    return {"ok": True}


def _session_account(body: AccountSessionBody, request: Request, action: str) -> dict:
    detail = f"session={body.session[:80]!r} dir={body.dir[:120]!r}"
    profile = accounts.find(body.dir)
    if profile is None:
        _refuse(request, action, detail, 404, "unknown account")
    if not any(p.session == body.session for p in tmux.list_panes()):
        _refuse(request, action, detail, 404, "session not found")
    return profile


@app.post("/api/accounts/login")
def account_login(body: SignInBody, request: Request):
    """Open a window running the provider's own sign-in on this account's dir. The user
    signs in there; the daemon never sees a password or a token. The sheet's line is
    `VAR=<dir> <binary> [args]`, editable: its one assignment must be the provider's
    variable on this very dir, its program the provider's own binary, and it runs as argv
    with that variable set here, never through a shell."""
    profile = _session_account(body, request, "account_login")
    provider, default = profile["provider"], accounts.LOGIN[profile["provider"]]
    refuse = partial(_refuse, request, "account_login", body.dir[:120])
    if provider not in ENV:  # a flag (antigravity.py), not a variable
        refuse(422, "Sign in from a window: "
               + shlex.join(accounts.command(provider, profile["dir"], default)))
    var = ENV[provider]
    try:
        words = (shlex.split(body.command) if body.command is not None
                 else [f"{var}={profile['dir']}", *default])
    except ValueError as e:
        refuse(400, f"Cannot read that command: {e}")
    lead = list(itertools.takewhile(lambda w: re.match(r"[A-Za-z_]\w*=", w), words))
    argv = words[len(lead):]
    if [(k, canonical(v)) for k, v in (w.split("=", 1) for w in lead)] != [(var, profile["dir"])]:
        refuse(400, f"The command must keep {var}={profile['tilde']}")
    if argv[:len(default)] != default:  # `codex login …`; Claude's is just `claude`
        refuse(400, f"The sign-in command must run {' '.join(default)}")
    if why := _unavailable(argv[0], tmux.session_path(body.session)):
        refuse(400, why)
    device = "--device-auth" in argv
    with _SIGN_IN_LOCK:  # the check and the window it allows, as one step
        # A browser `codex login` listens on one fixed port: a second could not take callbacks.
        if provider == "codex" and not device and any(
                e["codex"] and not e["device"] for _, e in _live_sign_ins()):
            refuse(409, "A browser sign-in to Codex is already open. Finish or close it first, "
                        "or use a device code.")
        pane_id = tmux.new_window(body.session, f"sign in: {profile['name']}"[:40],
                                  accounts.command(provider, profile["dir"], argv))
        pid = tmux.pane_pid(pane_id) or ""
        _SIGN_IN.pop(pane_id, None)  # a recycled id goes last, as the newest window
        _SIGN_IN[pane_id] = {"pid": pid, "dir": profile["dir"], "device": device,
                             "codex": provider == "codex", "session": body.session}
    _audit(request, "account_login", pane_id, f"dir={body.dir[:120]!r}")
    return {**_opened(pane_id), "pid": pid}


# The sign-in windows this daemon opened, by pane id: its pid, the account's dir, and
# whether it runs Codex's device-code flow. The only panes its close and callback touch.
_SIGN_IN: dict[str, dict] = {}
# Opening, closing, pruning and replaying to sign-in windows, one at a time: the registry
# and the one callback port then never change under a request that relies on them.
_SIGN_IN_LOCK = threading.RLock()


def _live_sign_ins() -> list[tuple[str, dict]]:
    """The sign-in windows still running, oldest first. One whose pane is gone (signed in,
    or closed by hand) is dropped from the registry, unless a newer window took its pane id
    meanwhile; one exited but kept on screen (remain-on-exit) stays registered, so the
    sheet can still close it, but is not live."""
    live = []
    with _SIGN_IN_LOCK:
        for pane_id, entry in list(_SIGN_IN.items()):
            if not entry["pid"] or tmux.pane_pid(pane_id) != entry["pid"]:
                _SIGN_IN.pop(pane_id, None)
            elif not tmux.pane_dead(pane_id):
                live.append((pane_id, entry))
    return live


def _sign_in_screen(pane_id: str) -> str:
    """The sign-in window's screen; 404 if it closed just now (as one does, signed in)."""
    try:
        return tmux.capture_pane(pane_id)
    except subprocess.CalledProcessError:
        raise HTTPException(404, "the sign-in window has closed") from None


def _sign_in(pane_id: str) -> dict | None:
    """The sign-in window this daemon opened in that pane, while its own process still runs
    there (tmux recycles pane ids, and remain-on-exit keeps a finished one). Unlike
    _live_sign_ins it forgets nothing: one failed look must not end a sign-in."""
    entry = _SIGN_IN.get(pane_id)
    return entry if (entry and entry["pid"] and tmux.pane_pid(pane_id) == entry["pid"]
                     and not tmux.pane_dead(pane_id)) else None


@app.get("/api/accounts/login/window")
def account_login_window(pane_id: str = "", dir: str = ""):  # noqa: A002 - the API's name
    """The open sign-in window, by pane or by account dir, with the sign-in link (and a
    device code) as its screen shows them, so the sheet can offer them without the user
    leaving it. 404 when there is none."""
    want = canonical(dir) if dir else None
    windows = _live_sign_ins()  # a snapshot: other requests open and close them
    pane = next((p for p, e in reversed(windows) if p == pane_id or e["dir"] == want), None)
    if pane is None:
        raise HTTPException(404, "no sign-in window open")
    entry = dict(windows)[pane]
    # Older windows on the same account: their links are stale, and a paste from one fails.
    older = windows[:[p for p, _ in windows].index(pane)]  # oldest first: those before it
    others = [{"pane_id": p, "pid": e["pid"]} for p, e in older if e["dir"] == entry["dir"]]
    return {"pane_id": pane, **entry, **accounts.sign_in_link(_sign_in_screen(pane)),
            "others": others}


@app.post("/api/accounts/login/close")
def account_login_close(body: SignInWindowBody, request: Request):
    """Close a sign-in window that /api/accounts/login opened, by its exact pane and while
    that same process still owns it; any other pane is refused untouched."""
    with _SIGN_IN_LOCK:
        if not body.pid or (_SIGN_IN.get(body.pane_id) or {}).get("pid") != body.pid:
            _refuse(request, "account_login_close", body.pane_id, 404, "not a sign-in window")
        _kill_window(request, body.pane_id, "account_login_close", pid=body.pid)
        _SIGN_IN.pop(body.pane_id, None)
    _audit(request, "account_login_close", body.pane_id)
    return {"ok": True}


class SignInCallbackBody(BaseModel):
    pane_id: str
    url: str


@app.post("/api/accounts/login/callback")
def account_login_callback(body: SignInCallbackBody, request: Request):
    """Finish a browser `codex login` from afar: replay the localhost callback address the
    user's browser landed on to the login waiting on this machine, for a sign-in window
    this daemon opened and that still runs Codex. Only that callback is requested, and its
    code and state are never logged."""
    action = "account_login_callback"
    if not (path := accounts.codex_callback(body.url)):
        _refuse(request, action, body.pane_id, 400,
                f"Not the http://127.0.0.1:{accounts.CODEX_CALLBACK_PORT}/auth/callback?… address")
    with _SIGN_IN_LOCK:  # the checks only: a slow replay must not stall the other sign-ins
        entry = _sign_in(body.pane_id)
        if not entry or not entry["codex"] or entry["device"]:
            _refuse(request, action, body.pane_id, 404, "not a browser sign-in window")
        # The link this window printed carries its state; an address from another window's
        # link (an older sign-in) would only be refused by codex, so say which up front.
        shown = accounts.oauth_state(accounts.sign_in_link(_sign_in_screen(body.pane_id))["url"])
        if shown and shown != accounts.oauth_state(path):
            _refuse(request, action, body.pane_id, 409, _OLDER_LINK)
    reply = accounts.replay_codex_callback(path)  # the state checked above guards it
    status = reply[0] if reply else None
    _audit(request, action, body.pane_id, outcome=f"codex {status}")  # never the code or state
    if reply is None:
        raise HTTPException(502, "Nothing is waiting for it any more. Open a new sign-in window.")
    if status >= 400:  # codex says "State mismatch" for another link's address
        older = "state mismatch" in reply[1].lower()
        raise HTTPException(409 if older else 502, _OLDER_LINK if older else
                            "That code was already used or expired. Sign in again.")
    return {"ok": True}


_OLDER_LINK = ("This address came from an older sign-in link. Open the link in the current "
               "sign-in window (the button above) and try again.")


@app.post("/api/accounts/default")
def account_default(body: AccountSessionBody, request: Request):
    """Make an account the session's default (tmux set-environment), or with an empty dir
    clear the provider's (marked removed: nothing sets it, so the standard dir applies)."""
    if body.dir or not body.provider:
        profile = _session_account(body, request, "account_default")
        if profile["provider"] not in ENV:  # a flag (antigravity.py): no tmux variable sets it
            _refuse(request, "account_default", body.dir[:120], 422,
                    "Antigravity's account is picked for each window, not for a session")
    elif not any(p.session == body.session for p in tmux.list_panes()):
        _refuse(request, "account_default", body.session[:80], 404, "session not found")
    else:
        profile = {"provider": body.provider, "default": True}
    accounts.set_default(body.session, profile)
    _audit(request, "account_default", "-", f"session={body.session[:80]!r} dir={body.dir[:120]!r}")
    return {"ok": True}


def _opened(pane_id: str) -> dict:
    """The reply for a request that just created a pane. Wakes the watcher NOW instead of
    letting the new pane wait up to a poll interval to be discovered. The tick that runs
    publishes the pane's identity before it classifies it (see watcher._tick), so the card
    the phone just navigated to appears at once as a known-but-unclassified pane rather
    than as a missing pane id. Best-effort: the pane already exists, so a watcher that
    isn't up must not turn a success into a 500 — the next ordinary tick finds it anyway."""
    watcher = getattr(app.state, "watcher", None)
    if watcher is not None:
        watcher.request_reparse(pane_id)
    return {"ok": True, "pane_id": pane_id}


@app.get("/api/sessions/dirs")
def session_dirs():
    """Directory suggestions for the New session dialog: where panes are open now, then
    where past agent sessions ran (agent_history.recent_dirs). Suggestions only — the
    dialog takes any path and new_session validates it — so nothing here browses the
    filesystem. Home-relative paths come back as ~/…, which new_session expands."""
    home = os.path.expanduser("~")
    seen = [s.get("cwd") for s in app.state.watcher.states] + agent_history.recent_dirs()
    tilde = ("~" + d[len(home):] if d == home or d.startswith(home + "/") else d
             for d in seen if d)
    return {"dirs": list(dict.fromkeys(tilde))[:30]}


@app.post("/api/sessions")
def new_session(body: NewSessionBody, request: Request):
    """Create a tmux session in `cwd`, optionally running a configured launcher — and
    start the tmux server if none is running, which is the case this exists for: after a
    reboot nothing else on the phone can bring tmux back. Same label-only rule and
    preflight as new_window. `cwd` is not confined to $HOME: a client that can type into
    any shell here can already `cd` anywhere, so a fence would only cost real use."""
    detail = (f"session={body.name[:80]!r} cwd={body.cwd[:120]!r} "
              f"launcher={(body.launcher or '')[:80]!r}")

    refuse = partial(_refuse, request, "new_session", detail)
    _single_pane(refuse, "a new session")
    # tmux silently rewrites ':' and '.' in a session name (they are target syntax), so
    # the session would not be called what was asked for; refuse rather than surprise.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", body.name):
        refuse(422, "session names are 1-64 letters, digits, - and _")
    if body.name.startswith(tmux.INTERNAL_SESSION_PREFIX):
        refuse(422, f"{tmux.INTERNAL_SESSION_PREFIX}… names are tmux-ide's own, hidden here")
    entry = None if body.launcher is None else _configured(body.launcher, refuse)
    cwd = os.path.expanduser(body.cwd)
    if not (os.path.isabs(cwd) and os.path.isdir(cwd)):
        # 422, not 400: the phone reads a 400 as the launcher preflight's verdict and
        # greys that launcher out, which a mistyped directory must not do.
        refuse(422, f"{body.cwd} is not a directory")
    # With no server yet, the launcher will run under exactly the PATH new_session gives
    # the server it starts: the login shell's, then the install folders and the daemon's own
    # but its virtualenv (tmux.widened).
    # One login-shell probe per request, shared by the preflight and the server start.
    env, running = tmux.server_env(), tmux.server_running()
    path = tmux.server_path() if running else env.get("PATH", "")
    why = entry and _unavailable(entry["command"], path)
    if why:
        refuse(400, why)
    command = entry and _on_account(entry, body.account)
    if entry and command is None:
        refuse(404, "unknown account")
    try:
        pane_id = tmux.new_session(body.name, cwd, command,
                                   entry["label"] if entry else "", env=env)
    except subprocess.CalledProcessError as e:
        if "duplicate session" in (e.stderr or ""):
            refuse(409, f"a session named {body.name} already exists")
        _audit(request, "new_session", "-", detail, outcome=f"error: tmux rc {e.returncode}")
        raise
    _audit(request, "new_session", pane_id, detail)
    return _opened(pane_id)


@app.post("/api/panes/{pane_id}/select")
def select(pane_id: str, request: Request, follow: bool = True):
    """The app opened this pane; unless the phone's Desktop follows phone is off (follow=0),
    tmux focuses it too, so the host follows."""
    pane = _find_pane(request, "select_pane", pane_id)
    if follow:
        try:
            tmux.select_pane(pane_id)
        except Exception as e:
            _audit(request, "select_pane", pane_id, outcome=f"error: {e}"[:80])
            raise
        _audit(request, "select_pane", pane_id)
    # The app selects the pane it opens: a visit, keyed as History keys a pane, so a recycled
    # id (or one after a reboot) is some other pane; by its own pid, which the watcher may not
    # know yet (a pane just launched).
    _visited("pane", pane_key(tmux.server_uid(), pane.id, pane.pid))
    return {"ok": True}


def _kill_window(request: Request, pane_id: str, action: str, detail: str = "",
                 pid: str | None = None) -> list[tuple[str, str]]:
    """Kill the pane's window; with `pid`, only while that process still owns the pane
    (tmux.kill_window), refusing if it no longer does. Returns the panes killed, (id, pid),
    which also leave the published deck at once."""
    pane = _find_pane(request, action, pane_id, detail)
    try:
        killed = tmux.kill_window(pane.id, pid)
    except Exception as e:
        _audit(request, action, pane_id, detail, outcome=f"error: {type(e).__name__}")
        raise
    if not killed:
        _refuse(request, action, detail, 409, "the pane changed", pane=pane_id)
    app.state.watcher.drop_panes({pane_id for pane_id, _ in killed})
    return killed


@app.post("/api/panes/{pane_id}/close")
def close_window(pane_id: str, request: Request, birth: str | None = None):
    """Close the WINDOW that contains this pane — the phone's "I'm done with this" control.
    Destructive: any process in the window is killed. Its panes leave the published deck at
    once, so the client's next poll no longer has it; the watcher's next tick then evicts it
    (emitting pane_removed), the same path as a window closed on the host. `birth`, the
    incarnation the client's menu or sheet describes, refuses a newer pane under its %N."""
    killed = _kill_window(request, pane_id, "kill_window", pid=birth or None)
    _audit(request, "kill_window", pane_id)
    return {"ok": True, "killed": killed}


MAX_SNOOZE_SECONDS = 30 * 86400


# Why a snooze did not happen, by watcher status: the HTTP code the phone gets and the reason
# both it and Live Mode give.
SNOOZE_REFUSED = {
    "invalid_until": (400, "snooze deadline must be a finite time within 30 days"),
    "not_found": (404, "pane not found"),
    "birth_mismatch": (409, "the pane changed"),
    "ask_mismatch": (409, "the question changed"),
    "unsaved": (503, "tmux can't be identified right now; try again"),
    "not_needs_you": (409, "pane does not need you right now"),
}


def snooze(watcher, push, pane_id: str, until: float | None, birth: str = "",
           ask_id: str = "", stop: threading.Event | None = None) -> str:
    """Snooze a Needs-you pane until `until` (epoch seconds), or until its prompt changes or
    the user wakes it: "ok", "unreset" (snoozed, but its sent push could not be cleared, so
    it may not notify again when the snooze ends), or a SNOOZE_REFUSED status. The phone's
    sheet and Live share it,
    each passing the serving app's watcher and push manager: Live, imported from a daemon run
    as `python -m openbus.server`, would otherwise reach a second, empty copy of this app.
    A `stop` (_attempt) set while this waited for a lock snoozes nothing."""
    now = time.time()
    if until is not None and (not math.isfinite(until) or until <= now
                              or until > now + MAX_SNOOZE_SECONDS):
        return "invalid_until"
    with push.snooze_lock if push is not None else nullcontext():
        status, snoozed_birth = watcher.snooze_pane(pane_id, until, birth=birth, ask_id=ask_id,
                                                    stop=stop)
        if status == "ok" and push is not None:
            try:
                push.forget_turn(pane_id, snoozed_birth)
            except (OSError, ValueError, RecursionError):  # the push store; the snooze stands
                logger.warning("snooze %s: the sent push was not cleared", pane_id, exc_info=True)
                return "unreset"
    return status if status == "ok" or status in SNOOZE_REFUSED else "not_needs_you"


@app.post("/api/panes/{pane_id}/snooze")
def snooze_pane(pane_id: str, body: SnoozeBody, request: Request):
    """Snooze a Needs-you pane until `until` (or until its prompt changes / manual wake)."""
    status = snooze(app.state.watcher, getattr(app.state, "push", None), pane_id, body.until,
                    body.birth, body.ask_id)
    if status not in {"ok", "unreset"}:
        code, reason = SNOOZE_REFUSED[status]
        _audit(request, "snooze", pane_id, f"until={body.until}",
               outcome=f"{'error' if code == 503 else 'rejected'}: {reason}")
        raise HTTPException(code, reason)
    _audit(request, "snooze", pane_id, f"until={body.until}",
           **({"outcome": "ok: its sent push was not cleared"} if status == "unreset" else {}))
    return {"ok": True, "snooze": {"until": body.until},
            **({"warning": "Snoozed, but its sent notification could not be reset, so it may "
                           "not notify again when the snooze ends"} if status == "unreset" else {})}


@app.delete("/api/panes/{pane_id}/snooze")
def wake_pane(pane_id: str, request: Request, birth: str = ""):
    """Wake a snoozed pane immediately."""
    status = app.state.watcher.wake_pane(pane_id, birth=birth)
    if status == "birth_mismatch":
        _refuse(request, "wake", "", 409, "the pane changed", pane=pane_id)
    if status == "unsaved":
        _audit(request, "wake", pane_id, outcome="error: could not clear saved snooze")
        raise HTTPException(503, "the pane is awake, but its saved snooze isn't cleared yet; "
                                 "still trying")
    _audit(request, "wake", pane_id)
    return {"ok": True}


@app.post("/api/panes/{pane_id}/rename")
def rename(pane_id: str, body: RenameBody, request: Request):
    """Rename the pane, its tmux session, or both: names go stale as the work moves on. The
    pane's name is kept in tmux (tmux.rename), so it outlives a daemon restart. `birth`
    refuses a newer pane under the menu's %N, checked again just before renaming."""
    detail = f"name={body.name!r} session={body.session!r}"[:300]
    pane = tmux.find_pane(pane_id)
    if not pane or (body.birth and pane.pid != body.birth):
        _refuse(request, "rename", detail, 409 if pane else 404, "the pane changed", pane=pane_id)
    session = body.session if body.session != pane.session else None
    if session and body.was and body.was != pane.session:
        _refuse(request, "rename", detail, 409, "the pane changed")
    # Refused before either name changes, so a 409 saves nothing.
    if session and session in {p.session for p in tmux.list_panes()}:
        _refuse(request, "rename", detail, 409, f"there is already a session {session}")
    # A single-pane watch (only its pane is shown) by name or label (TMUXRC_TARGET=work:0)
    # would lose that pane to the rename; one by pane id would not.
    target = getattr(app.state.watcher, "target", None) or ""
    if session and target and not target.startswith("%"):
        _refuse(request, "rename", detail, 409, f"TMUXRC_TARGET={target} watches by name")
    try:
        renamed = tmux.rename(pane, session, body.name)
    except subprocess.CalledProcessError as e:
        _audit(request, "rename", pane_id, detail, outcome=f"error: tmux rc {e.returncode}")
        raise _pane_err(e) from None
    if not renamed:
        _refuse(request, "rename", detail, 409, "the pane changed")
    _audit(request, "rename", pane_id, detail)
    app.state.watcher.wake()  # names aren't on screen: a tick restamps them, no re-parse
    return {"ok": True}


@app.post("/api/panes/{pane_id}/pin")
def pin_session(pane_id: str, body: PinBody, request: Request) -> dict:
    """Pin the pane's session to the top of every device's list, or unpin it
    (openbus/session_pins.py). Scratch's pages have their own pins: /api/pins."""
    detail = f"unpin={body.unpin}"
    session = None
    if not body.unpin:
        try:  # the pane must be proven live; its conversation only where that can be told
            # Screen first: a pane replaced after it fails the birth check that follows.
            screen = tmux.capture_pane(pane_id)
            live = tmux.find_pane(pane_id)
        except (OSError, ValueError, subprocess.CalledProcessError):  # ValueError: a NUL in the id
            live = None
        if not (live and live.pid == body.birth):
            _refuse(request, "pin_session", detail, 409 if live else 404,
                    "this is a different window now" if live else "pane not found")
        with suppress(expunge.Refused, OSError):  # none: the pane is pinned
            s = expunge.identify(live.pid, screen, None, live.title)
            # Not one suspended behind the shell in front, which restore doesn't count either.
            if tmux.proc_stat(s.pid)[2:3] == tmux.proc_stat(live.pid)[5:6]:
                session = s.session_id
    try:
        found = app.state.watcher.pin(pane_id, body.birth, session, body.unpin)
    except OSError as e:
        _audit(request, "pin_session", pane_id, detail, outcome=f"error: {type(e).__name__}")
        raise HTTPException(500, "the pin could not be saved") from e
    if not found:
        _refuse(request, "pin_session", detail, 409, "the pane changed")
    _audit(request, "pin_session", pane_id, detail)
    return {"ok": True}


def _pane_session(pane_id: str, birth: str, expected: str | None = None):
    """The pane (resolved to its canonical %N), its one agent session and that session's
    targets (openbus/expunge.py), or the refusal. `birth` is the incarnation the client's
    menu describes: tmux reuses %N, so a stale menu must not reach a newer pane. A path
    that resolves outside its root refuses here, before anything is killed."""
    pane = tmux.find_pane(pane_id)
    try:  # read now, not from the watcher: a cached screen may predate a recycled pane id
        screen = tmux.capture_pane(pane.id) if pane and pane.pid else ""
    except (OSError, subprocess.CalledProcessError):
        pane = None
    if not (pane and pane.pid):
        raise HTTPException(404, "pane not found")
    if pane.pid != birth:
        raise HTTPException(409, "this is a different window now")
    try:  # a screen from a newer pane under this id fails the pid guard on the kill
        s = expunge.identify(pane.pid, screen, expected, pane.title)
        return pane, s, expunge.targets(s)
    except expunge.Refused as e:
        raise HTTPException(409, str(e)) from e


@app.get("/api/panes/{pane_id}/expunge")
def expunge_preview(pane_id: str, birth: str):
    """What Expunge would delete, for the confirmation to name (Move looks the session up
    here too), or {"nothing": true} when the pane has no saved conversation (a sign-in
    window), which the client offers to close."""
    try:
        _, s, (own, shared) = _pane_session(pane_id, birth)
    except HTTPException as e:
        if isinstance(e.__cause__, expunge.Empty):
            return {"nothing": True}
        raise
    return {"harness": s.harness, "session_id": s.session_id,
            "files": [p.name for p in own], "shared": [p.name for p in shared]}


@app.get("/api/panes/{pane_id}/report")
def session_report(pane_id: str, birth: str) -> dict:
    """The report on the pane's Claude, Codex or agy session (openbus/report.py), written when
    the phone opens it; 409 says why the pane's session can't be told."""
    front = (pane := tmux.find_pane(pane_id)) and _host_tool(pane)
    if front in AGENTS and front not in report.READS:  # nor a readable one it runs
        raise HTTPException(409, f"tmux-rc can't read {AGENTS[front]['label']} sessions yet")
    pane, s, (own, _) = _pane_session(pane_id, birth)
    if front in report.READS and front != s.harness:  # the walk stops at the first agent found
        raise HTTPException(409, f"{AGENTS[front]['label']} runs inside another agent here")
    log = accounts.LOGS.get(s.harness)  # agy's transcript is inside its conversation's folder
    files = sorted(p for p in own if p.suffix == ".jsonl") + [
        t for p in own if log and (t := p / log).is_file()
        and t.resolve().is_relative_to(p.resolve())]  # a link out could be another's
    if not files:  # only agent-history's entry outlived the transcript's retention
        raise HTTPException(409, "its transcript is gone")
    if s.harness == "claude":  # one file; a second is a copy in another project dir
        files = [max(files, key=lambda p: p.stat().st_mtime)]
    # Only PRs known to be this conversation's: an untagged one may be the pane's last one's.
    worked = [q for q in app.state.watcher.session_prs(pane.id, s.session_id) if q.get("session")]
    return report.build(s, files, worked)


@app.post("/api/panes/{pane_id}/expunge")
def expunge_session(pane_id: str, body: ExpungeBody, request: Request):
    """Kill the window, then delete its agent session's local files. The window goes first
    so the agent can't write them again, and files go only once it has exited. The audit
    line names the pane and session, never what was deleted."""
    detail = f"session={body.session_id[:64]}"
    try:
        pane, s, _ = _pane_session(pane_id, body.birth, body.session_id)
        uid = app.state.watcher.checkpoint_key(pane.id, pane.pid)
    except HTTPException as e:
        _refuse(request, "expunge", detail, e.status_code, e.detail, pane=pane_id)
    except (OSError, subprocess.CalledProcessError) as e:
        _audit(request, "expunge", pane_id, detail, outcome="rejected: no tmux server id")
        raise HTTPException(409, "tmux can't name its server, so tmux-rc's own card for the "
                                 "pane couldn't be found: nothing was killed") from e
    if s.harness == "antigravity":  # found for Move; its shared files aren't Expunge's yet
        _refuse(request, "expunge", detail, 409, "Expunge does not cover Antigravity yet")
    # The kill's guard is the pane's process, usually a shell; the agent it ran is checked
    # here too, so one that was replaced since the preview never takes its successor down.
    if not expunge.alive(s):
        _refuse(request, "expunge", detail, 409, "the agent exited before the window was killed: "
                "nothing was touched", pane=pane_id, audited="agent exited")
    if app.state.watcher.history is None:  # its own card for the pane could not be deleted
        _refuse(request, "expunge", detail, 409, "tmux-rc's history database is unavailable: "
                "nothing was touched", pane=pane_id, audited="no history database")
    killed = _kill_window(request, pane.id, "expunge", detail, pane.pid)
    if not expunge.wait_gone(s):  # the window is gone, so this is a failure, not a refusal
        _audit(request, "expunge", pane_id, detail, outcome="error: agent still running")
        raise HTTPException(500, "the window closed, but the agent is still running: "
                                 "nothing was deleted")
    trace_cleared = clear_trace()  # first, so a failure below can't leave its text behind
    try:
        try:
            result = expunge.expunge(s)
        finally:  # the window is closed, so a failed step gets no second try to reach this
            stale.expunged(s.session_id)
    except (OSError, expunge.Refused) as e:
        # Only the error's type: its message can carry a path (a project's name).
        _audit(request, "expunge", pane_id, detail, outcome=f"error: {type(e).__name__}")
        raise HTTPException(500, f"expunge failed partway: {e}") from e
    if not app.state.watcher.forget_checkpoint(uid):
        _audit(request, "expunge", pane_id, detail, outcome="error: checkpoint kept")
        raise HTTPException(500, "the session's files are deleted, but tmux-rc could not "
                                 "delete its own stored card for the pane yet")
    if not trace_cleared:
        _audit(request, "expunge", pane_id, detail, outcome="error: trace log kept")
        raise HTTPException(500, "the session's files are deleted, but the model trace log "
                                 "(TMUXRC_LLM_LOG) could not be cleared: delete it yourself")
    _audit(request, "expunge", pane_id, detail)
    return {"ok": True, **result, "killed": killed}


_MOVES = threading.Lock()
MOVE_START_S = 5.0  # how long a move holds _MOVES for its agent to show as running


def _started(s, target: Path, pane_id: str) -> bool:
    """Whether the moved agent shows as running on `target` within MOVE_START_S: in the
    window's own process alone, so a slow start never rescans every process on the box."""
    pids = [pid] if (pid := tmux.pane_pid(pane_id)) else []
    deadline = time.monotonic() + MOVE_START_S
    while not accounts.running(s, target, pids):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _shows(pane_id: str, session_id: str) -> bool:
    """Whether the window shows `session_id` as its agent's own, as Expunge identifies a pane
    but without its deletion checks: the proof a move's close needs, as a command line or an
    open file can come before a refused resume. Any failure (tmux, an odd config) only means
    not shown: the send already stands."""
    with suppress(Exception):
        pane = tmux.find_pane(pane_id)
        return bool(pane and pane.pid) and expunge.identify(
            pane.pid, tmux.capture_pane(pane.id), session_id, pane.title).session_id == session_id
    return False


def _resumed(pane_id: str, session_id: str) -> bool:
    """_shows within MOVE_START_S, a slow probe that answers late included."""
    deadline = time.monotonic() + MOVE_START_S
    while not (shown := _shows(pane_id, session_id)) and time.monotonic() < deadline:
        time.sleep(0.2)
    return shown and time.monotonic() <= deadline


@app.post("/api/panes/{pane_id}/move")
def move_session(pane_id: str, body: MoveBody, request: Request):
    """Copy the pane's agent session to another account, or carry it to the other agent
    (agent_move), and resume it there, in a new window of the same session and cwd. The
    source pane and its files are left as they are, unless `close` asks to close its window
    once the new agent has started (_close_source). See docs/design/agent-accounts.md.
    One at a time from the lookup through the launch: a move waiting on another (an import
    can take a while) sees the pane as it is then, and the first one's agent."""
    with _MOVES:
        return _move(pane_id, body, request)


def _move(pane_id: str, body: MoveBody, request: Request):
    detail = f"dir={body.dir[:120]!r} agent={body.agent}"
    try:
        if body.agent_token:  # from the handoff sheet: the session, agent and account it showed
            pane, _, s, _ = _handoff_source(pane_id, body.birth, body)
            _require(s and body.agent not in (None, s.harness), 409,
                     "the sheet carries a told conversation to the other agent only")
        else:
            pane, s, _ = _pane_session(pane_id, body.birth, body.session_id)
        cwd = os.readlink(f"/proc/{s.pid}/cwd")
    except HTTPException as e:
        _refuse(request, "move_session", detail, e.status_code, e.detail)
    except OSError:
        _refuse(request, "move_session", detail, 409, "the agent's working directory can't be read")
    to = body.agent or s.harness
    profile = accounts.find(body.dir, to)
    if not (profile and profile["signed_in"]):
        _refuse(request, "move_session", detail, 404, "not a signed-in account")
    detail = f"session={s.session_id} {detail}"
    target, agent = Path(profile["dir"]), accounts.RESUME[to][0]
    if to == s.harness and target.samefile(s.root):  # whatever the spelling, link or mount
        _refuse(request, "move_session", detail, 409, "the session is already on that account")
    if body.replace and body.resume_existing:
        _refuse(request, "move_session", detail, 400, "replace or resume, not both")
    if body.close and not body.agent_token:  # only a sheet's binding can tell its pane changed
        _refuse(request, "move_session", detail, 400, "closing needs the sheet's agent and account")
    if "\0" in body.ask or (body.ask.strip() and to == s.harness):  # it rides the note
        _refuse(request, "move_session", detail, 400,
                "a next step goes only to the other agent, as plain text")
    # Before copying anything, and on the PATH the window inherits: its session's own, if
    # it sets one, else the tmux server's.
    path = tmux.session_path(pane.session)
    if path is not None and not shutil.which(agent, path=path):
        _refuse(request, "move_session", detail, 400,
                f"{agent} is not on the tmux session's PATH, so no window could start it")
    if to == s.harness and accounts.running(s, target):  # its copy is left untouched
        _refuse(request, "move_session", detail, 409,
                "it is running on that account, or may be: go to that window")
    copied, moved = [], s
    try:
        if to != s.harness:  # a new session there, or Codex's earlier import of this one
            def busy(sid):
                return accounts.running(replace(s, harness=to, root=target, session_id=sid),
                                        target)
            logs = agent_move.transcripts(s)  # the ones the note names too
            sent = _sizes(logs)  # what the copy took: a later turn keeps the source open
            moved = replace(s, harness=to, root=target, session_id=agent_move.move(
                s, to, target, cwd, shutil.which(agent, path=path) or agent, path, busy, logs))
        elif not body.resume_existing:
            copied = accounts.copy_session(s, target, replace=body.replace)
        elif not accounts.resumable(accounts.confined(accounts.files(s, target), target)):
            _refuse(request, "move_session", detail, 409,
                    "that account has no transcript of it to resume")
    except FileExistsError as e:  # the sheet offers to replace or resume it
        _refuse(request, "move_session", detail, 409, str(e),
                copied=accounts.copied_at(s, target),
                resumable=accounts.resumable(accounts.files(s, target)))
    except (LookupError, ValueError, TimeoutError) as e:
        _refuse(request, "move_session", detail, 409, str(e))
    except (OSError, subprocess.SubprocessError) as e:  # only the type: it may hold a path
        _audit(request, "move_session", pane_id, detail, outcome=f"error: {type(e).__name__}")
        raise HTTPException(500, "the session could not be copied: nothing was kept") from e
    argv = [*accounts.RESUME[to], moved.session_id,  # then its first message
            *([agent_move.note(s, cwd, path, logs, body.ask)] if to != s.harness else [])]
    try:  # the copy stays: the session can still be resumed there by hand
        new = tmux.new_window(pane.session, f"{agent} on {profile['name']}"[:40],
                              accounts.command(to, profile["dir"], argv), cwd=cwd)
    except (subprocess.CalledProcessError, OSError) as e:
        _audit(request, "move_session", pane_id, detail, outcome="error: copied, no window")
        raise HTTPException(500, "the session was copied, but its window could not be "
                                 "opened") from e
    # A window is not yet an agent: hold the next move until this one shows as running.
    if not _started(moved, target, new):
        _audit(request, "move_session", new, f"from={pane.id} {detail}",
               outcome="error: copied, agent did not start")
        raise HTTPException(500, "the session was copied, but its agent did not start")
    _audit(request, "move_session", new, f"from={pane.id} {detail}")
    if watcher := getattr(app.state, "watcher", None):
        watcher.carry_prs(pane.id, s.session_id, new, moved.session_id)
    # Closed only once the new window shows the session, checked again before and after the
    # source is, and the source took no turn since it was sent, checked last of all. Not shown
    # (or gone by the last look): reported as not started, so the sheet asks to check first.
    opened = body.close and _resumed(new, moved.session_id) and _shows(new, moved.session_id)
    closed = opened and _close_source(request, pane.id, body, lambda: _shows(
        new, moved.session_id) and _all_sent(agent_move.transcripts(s), sent))
    started = closed or (opened and _shows(new, moved.session_id))
    return {**_opened(new), "copied": copied, "closed": closed,
            **({"started": started} if body.close else {})}


def _sizes(logs: list[Path]) -> list[tuple[Path, int]]:
    """Each transcript with its size: whether the conversation went on."""
    return [(p, p.stat().st_size) for p in logs]


def _all_sent(logs: list[Path], sent: list[tuple[Path, int]]) -> bool:
    """Whether the copy holds all of `logs`: none grew since `sent`, and each ends in a whole
    line, as a copy leaves out a record still being written."""
    def ended(p: Path) -> bool:
        with p.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read() == b"\n"
    return all(map(ended, logs)) and _sizes(logs) == sent  # the size last, nearest the close


def _close_source(request: Request, pane_id: str, body: MoveBody, ready) -> bool:
    """Close the window the work was sent from by exact id and birth (_kill_window's guard and
    audit), while it still holds the agent, conversation and account it was sent from and
    `ready()` holds, checked last before the kill. Whether it closed; anything changed leaves
    it open and the send standing."""
    with suppress(Exception):  # any doubt keeps it open: the send already stands
        _handoff_source(pane_id, body.birth, body)
        if ready():
            _kill_window(request, pane_id, "kill_window", "after a send", pid=body.birth)
            _audit(request, "kill_window", pane_id, "after a send")
            return True
    return False


def _handoff_started(pane_id: str, to: str) -> str:
    """Whether the launched agent "started" (one process stayed up for half a second),
    "exited", or is "pending": still booting in a live pane after MOVE_START_S."""
    seen, since = None, 0.0
    deadline = time.monotonic() + MOVE_START_S
    while time.monotonic() < deadline:
        pane = tmux.find_pane(pane_id)
        if pane is None or tmux.pane_dead(pane_id):
            return "exited"
        live, now = handoff.live_agent(pane), time.monotonic()
        token = live.token if live and live.tool == to else None
        if token != seen:
            seen, since = token, now
        elif token and now - since >= 0.5:
            return "started"
        time.sleep(0.05)
    return "pending"


def _handoff_source(pane_id: str, birth: str, expected: HandoffBody | None = None):
    """The pane (at its agent's own cwd), its live agent, the Claude or Codex session it is
    running (None: read the screen) and that session's account, resolved through any link;
    refused if they are not the ones `expected` names, or in single-pane mode."""
    _single_pane(partial(_require, None), "a handoff's new window")
    pane = tmux.find_pane(pane_id)
    if pane is None:
        raise HTTPException(404, "pane not found")
    live = handoff.live_agent(pane) if pane.pid == birth else None
    if live is None:
        raise HTTPException(409, "this pane changed, or no agent is in front in it")
    session = None
    if live.tool in ("claude", "codex"):
        # Refused: which conversation it is can't be told, so the screen is all that is known.
        with suppress(expunge.Refused, OSError, subprocess.CalledProcessError):
            found = expunge.identify(pane.pid, tmux.capture_pane(pane.id), None, pane.title)
            if (found.harness, found.pid, found.start) == (live.tool, live.pid, live.start):
                session = replace(found, root=found.root.resolve())
    account = str(session.root) if session else ""
    if expected and (live.token, session.session_id if session else "", account) != (
            expected.agent_token, expected.session_id, expected.source_account):
        raise HTTPException(409, "the agent, conversation or account in this pane changed "
                                 "since the menu opened: open Send to another agent again")
    with suppress(OSError):
        pane = replace(pane, cwd=os.readlink(f"/proc/{live.pid}/cwd"))
    return pane, live, session, account


def _pane_title(pane) -> str:
    """The pane's card title, from this incarnation's snapshot only: tmux reuses ids."""
    return next((s.get("title") for s in app.state.watcher.states
                 if (s.get("pane_id"), s.get("birth")) == (pane.id, pane.pid)), None) or pane.title


def _handoff_extract(pane, live, session) -> handoff.Source:
    watcher = app.state.watcher
    # Only PRs known to be this conversation's: an untagged one may be the pane's last one's.
    prs = [f"{p['repo']}#{p['number']}" for p in watcher.session_prs(pane.id, session.session_id)
           if p.get("session") and p.get("repo") and p.get("number")] if session else []
    return handoff.extract_source(pane, live.tool, _pane_title(pane), session, prs)


def _handoff_profile(body: HandoffBody) -> dict | None:
    """The signed-in account a target with accounts starts on; None for one without."""
    if body.agent not in accounts.PROVIDERS:
        return None
    profile = accounts.find(body.dir, body.agent)
    if not (profile and profile["signed_in"]):
        raise HTTPException(404, "not a signed-in account")
    return profile


def _require(ok: object, status: int, why: str) -> None:
    if not ok:
        raise HTTPException(status, why)


def _on_path(agent: str, path: str | None) -> bool:
    return path is None or shutil.which(AGENTS[agent]["commands"][0], path=path) is not None


@app.get("/api/panes/{pane_id}/handoff/options")
def handoff_options(pane_id: str, birth: str):
    """The agents this pane's work can move to, and what would be read from it."""
    pane, live, session, account = _handoff_source(pane_id, birth)
    try:  # its type only: it may hold a path
        paths = handoff.transcript_paths(session)
        size = sum(p.stat().st_size for p in paths)
        kind = handoff.evidence_kind(session, paths)
    except (OSError, ValueError) as e:
        raise HTTPException(409, f"the transcript can't be read ({type(e).__name__})") from e
    native = handoff.movable(live.tool, paths)  # however little of it a brief could read
    vendor, path = None, tmux.session_path(pane.session)
    with suppress(ValueError, RuntimeError):  # a misconfigured endpoint: Full transcript stays
        vendor = handoff.daemon_vendor()
    return {
        "source_label": handoff.label(live.tool),
        "agent_token": live.token,
        "session_id": session.session_id if session else "",
        "source_account": account,
        "evidence_kind": kind,
        "size": size,
        "native_targets": [{"claude": "codex", "codex": "claude"}[live.tool]] if native else [],
        "daemon_vendor": vendor,
        "targets": [{
            "key": key, "label": handoff.label(key), "vendor": handoff.vendor(key),
            "binary": AGENTS[key]["commands"][0], "available": _on_path(key, path),
            "profiled": key in accounts.PROVIDERS,
        } for key in handoff.TARGETS if key != live.tool],
    }


@app.post("/api/panes/{pane_id}/handoff/preview")
def handoff_preview(pane_id: str, body: HandoffPreviewBody, request: Request):
    """Write the brief, or paste the conversation, for the person to review; nothing is
    launched."""
    detail = f"agent={body.agent}{' paste' if body.paste else ''}"
    try:
        _handoff_profile(body)
        pane, live, session, _ = _handoff_source(pane_id, body.birth, body)
        source = _handoff_extract(pane, live, session)
        _handoff_source(pane_id, body.birth, body)  # still the one read, before it is sent
        _require(source.evidence_kind == body.expected_evidence, 409,
                 "what would be sent changed since it was shown: open Send to another agent again")
        _require(body.paste or body.daemon_vendor == handoff.daemon_vendor(), 409,
                 "who would read it changed since it was shown: open Send to another agent again")
        preview = handoff.build_preview(source, body.paste)
    except HTTPException as e:
        _refuse(request, "handoff_preview", detail, e.status_code, e.detail)
    except RuntimeError as e:  # the model's failure, which carries no transcript text
        _audit(request, "handoff_preview", pane_id, detail, outcome="error: model")
        raise HTTPException(502, f"the brief could not be written: {e}") from e
    except (OSError, ValueError, subprocess.SubprocessError) as e:  # its type: it may hold a path
        _audit(request, "handoff_preview", pane_id, detail, outcome=f"error: {type(e).__name__}")
        raise HTTPException(409, f"the source can't be read ({type(e).__name__})") from e
    _audit(request, "handoff_preview", pane.id, detail)
    return preview


@app.post("/api/panes/{pane_id}/handoff")
def handoff_launch(pane_id: str, body: HandoffLaunchBody, request: Request):
    """Start the target agent on the reviewed brief, in a new window of the same session and
    cwd. The source pane is left as it is."""
    detail, name = f"agent={body.agent}", handoff.label(body.agent)
    try:
        profile = _handoff_profile(body)
        argv = handoff.launch_argv(body.agent, body.brief, profile and profile["dir"])
        with _MOVES:
            pane, *_ = _handoff_source(pane_id, body.birth, body)
            _require(_on_path(body.agent, tmux.session_path(pane.session)), 400,
                     f"{AGENTS[body.agent]['commands'][0]} is not on the tmux session's PATH, "
                     "so no window could start it")
            _require(os.path.isdir(pane.cwd), 409, "the agent's working directory no longer exists")
            title = handoff.window_title(_pane_title(pane), body.agent)
            new = tmux.new_window(pane.session, title, argv, cwd=pane.cwd)
            status = _handoff_started(new, body.agent)
    except HTTPException as e:
        _refuse(request, "handoff", detail, e.status_code, e.detail)
    except ValueError as e:
        _refuse(request, "handoff", detail, 400, str(e))
    except (subprocess.CalledProcessError, OSError) as e:
        _audit(request, "handoff", pane_id, detail, outcome="error: no window")
        raise HTTPException(500, "the handoff window could not be opened") from e
    if status == "exited":
        _audit(request, "handoff", new, f"from={pane.id} {detail}", outcome="error: agent exited")
        raise HTTPException(500, f"{name} exited immediately and did not start")
    _audit(request, "handoff", new, f"from={pane.id} {detail} status={status}")
    return {**_opened(new), "started": status == "started"}


@app.post("/api/panes/{pane_id}/exit")
def exit_agent(pane_id: str, body: ExpungeBody, request: Request):
    """Type the agent's own /exit (Claude Code's and Codex's alike) into the pane a move
    left behind: only while it is the incarnation and runs the session the client names.
    Never a kill: the agent ends as if the user had typed it."""
    detail = f"session={body.session_id[:64]}"
    try:
        def same():  # again under the pane's send lock: the agent may have exited while it waited
            _pane_session(pane_id, body.birth, body.session_id)
        pane, _, _ = _pane_session(pane_id, body.birth, body.session_id)
        tmux.send_keys(pane.id, "/exit", expected_pid=pane.pid, guard=same)
    except HTTPException as e:
        _refuse(request, "exit_agent", detail, e.status_code, e.detail)
    except tmux.PaneChangedError as e:
        _refuse(request, "exit_agent", detail, 409, str(e))
    except (OSError, subprocess.CalledProcessError) as e:
        _audit(request, "exit_agent", pane_id, detail, outcome=f"error: {type(e).__name__}")
        raise HTTPException(500, "tmux could not type /exit into the pane") from e
    _audit(request, "exit_agent", pane.id, detail)
    return {"ok": True}


@app.post("/api/stale/stop")
def stop_stale(body: StaleStopBody, request: Request):
    """Stop the stale sessions the user ticked, keeping each resumable (stale.stop). Never
    called but by that tap: the daemon itself stops nothing."""
    states = {s.get("pane_id"): s for s in app.state.watcher.states}
    stopped, refused = [], []
    for pane_id, birth, sid in body.panes:
        detail = f"session={sid[:64]}"
        try:
            pane = tmux.find_pane(pane_id)  # a failed lookup refuses this one, not the batch
            if not pane or pane.pid != birth or pane_id not in states:
                raise ValueError("the pane changed")  # noqa: TRY301
            if not app.state.watcher.pane_parse_valid(pane_id):  # its card is an old one
                raise ValueError("its latest read failed")  # noqa: TRY301
            stale.stop(states[pane_id], pane, sid)
        except (ValueError, OSError, subprocess.CalledProcessError) as e:
            _audit(request, "stale_stop", pane_id, detail, outcome=f"rejected: {e}"[:80])
            # Why, for the phone to name: a tmux or signal failure may come after the signal.
            refused.append([pane_id, str(e) if isinstance(e, ValueError)
                            else "it failed partway; look at its pane"])
            continue
        _audit(request, "stale_stop", pane_id, detail)
        stopped.append(pane_id)
    app.state.watcher.wake()
    return {"ok": True, "stopped": stopped, "refused": refused}


@app.post("/api/stale/resume")
def resume_stale(body: StaleBody, request: Request):
    """`claude --resume` a session stopped from the Stale list (stale.resume)."""
    detail = f"session={body.session_id[:64]}"
    try:
        pane_id = stale.resume(body.session_id)
    except LookupError as e:
        _refuse(request, "stale_resume", detail, 404, str(e))
    except (ValueError, tmux.PaneChangedError, subprocess.CalledProcessError) as e:
        _refuse(request, "stale_resume", detail, 409, str(e) or type(e).__name__)
    _audit(request, "stale_resume", pane_id, detail)
    return _opened(pane_id)


@app.get("/api/stale/turns")
def stale_turns(session_id: str, n: Annotated[int, Query(ge=1, le=200)] = 6,
                transcript: str | None = None):
    """The Old sessions reader's last `n` turns of a session in that view: one stale here
    or stopped from it, never any other transcript. `transcript` names the row's own copy."""
    listed = [*stale.stopped(), *((s.get("stale") or {}) for s in app.state.watcher.states)]
    rows = [f for f in listed if f.get("session_id") == session_id
            and (not transcript or f.get("transcript") == transcript)]
    if not rows:
        raise HTTPException(404, "not an old session")
    try:  # the path the row holds, never the one asked with
        return stale.read(session_id, n, rows[0].get("transcript"))
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@app.post("/api/stale/forget")
def forget_stale(body: StaleBody, request: Request):
    """Drop a stopped session's Resume: its conversation stays on disk, as any other."""
    stale.forget(body.session_id)
    app.state.watcher.nudge()  # the stopped list is no pane's: answer the long-polls now
    _audit(request, "stale_forget", "-", f"session={body.session_id[:64]}")
    return {"ok": True}


async def _bounded_body(request: Request, cap: int, detail: str) -> bytearray:
    """The request body, refused the moment it passes `cap`: request.body() would buffer all
    of it first, and a client that sends no Content-Length could balloon memory that way."""
    raw = bytearray()
    try:
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > cap:
                raise HTTPException(413, detail)
    except ClientDisconnect:  # the user cancelled mid-upload: nobody is left to answer
        raise HTTPException(499, "client disconnected") from None
    return raw


@app.post("/api/client-error")
async def client_error(request: Request):
    """Sink for browser-side failures invisible on mobile (no devtools) — mic denial, ws
    onclose, poll-loop catch, uncaught exceptions — and for kind `jank`, a session list
    scroll stutter's timing report, which is no failure. Forwards to OTel next to parse/live
    telemetry so client reports are queryable by platform (issue #57).

    Caps the body so a huge report can't balloon daemon memory (fields are re-capped in
    telemetry). Best-effort: a malformed/oversized report is dropped with the right status,
    never raised past here — reporting an error must not itself become an error."""
    raw = await _bounded_body(request, CLIENT_ERROR_MAX_BYTES, "client-error report too large")
    try:
        body = ClientErrorBody.model_validate_json(raw)
    except Exception:  # noqa: BLE001 - a malformed report is a 400, not a 500
        raise HTTPException(400, "invalid client-error report") from None
    # A page stuck on "couldn't start", or a stutter, has nothing else to go on, and OTel is
    # optional, so log what happened and on what browser where `journalctl` finds it.
    journal = JOURNAL_KINDS.get(body.kind)
    if journal and time.monotonic() >= _journal_after.get(body.kind, 0.0):
        _journal_after[body.kind] = time.monotonic() + JOURNAL_INTERVAL_S
        label, level, cap = journal
        logger.log(level, "%s: %r [%r]", label, (body.message or "")[:cap],
                       (request.headers.get("user-agent") or "")[:300])
    try:
        telemetry.emit_client_error(
            kind=body.kind,
            name=body.name,
            endpoint=body.endpoint,
            # Coarse platform bucket from the request's own UA — never trust a
            # client-supplied class. Same loopback trust model as the audit actor.
            ua_class=_ua_class(request.headers.get("user-agent")),
            session=body.session,
            actor=telemetry.tunnel_user(request),
            message=body.message,
        )
    except Exception:  # the report telemetry must never break the request
        logger.debug("client-error emit failed", exc_info=True)
    return {"ok": True}


class FetchImageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=fetch_image.MAX_URL_LENGTH)


class ParsePasteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    html: str
    include_text_only: bool = False


async def _parse_paste_body(request: Request) -> ParsePasteBody:
    return await _bounded_model(request, ParsePasteBody, fetch_image.MAX_HTML_CHARS, "pasted HTML")


async def _fetch_image_body(request: Request) -> FetchImageBody:
    return await _bounded_model(request, FetchImageBody, fetch_image.MAX_URL_LENGTH, "image URL")


async def _bounded_model[M: BaseModel](
    request: Request, model: type[M], chars: int, what: str,
) -> M:
    # Four bytes a character: the longest in UTF-8, and room for JSON's escapes.
    raw = await _bounded_body(request, 4 * chars, f"{what} too large")
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        raise HTTPException(422, f"invalid {what}") from None


async def _wait_disconnect(request: Request) -> None:
    while (await request.receive()).get("type") != "http.disconnect":
        pass


async def _run_until_disconnect(request: Request, coro):
    """Run `coro`, canceling it immediately if the client disconnects. Returns (done, value)."""
    work = asyncio.create_task(coro)
    disc = asyncio.create_task(_wait_disconnect(request))
    try:
        done, _ = await asyncio.wait({work, disc}, return_when=asyncio.FIRST_COMPLETED)
        if disc in done and not work.done():
            work.cancel()
            with suppress(asyncio.CancelledError):
                await work
            return False, None
        return True, await work
    finally:
        for task in (work, disc):
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


@app.post("/api/parse-paste")
async def parse_paste(body: Annotated[ParsePasteBody, Depends(_parse_paste_body)],
                      request: Request, response: Response):
    """Extract ordered text and raster-image URLs from clipboard HTML via stdlib html.parser."""
    if len(body.html) > fetch_image.MAX_HTML_CHARS:
        raise HTTPException(413, "pasted HTML too large")
    origin = (request.headers.get("origin") or "").strip()
    try:
        ok, parts = await _run_until_disconnect(
            request,
            fetch_image.parse_paste_async(
                body.html, origin=origin, include_text_only=body.include_text_only,
            ),
        )
    except fetch_image.FetchImageError as error:
        raise HTTPException(error.status, error.detail) from None
    if not ok:
        return Response(status_code=499)
    response.headers["Cache-Control"] = "no-store"
    return {"parts": parts}


@app.post("/api/fetch-image")
async def fetch_remote_image(body: Annotated[FetchImageBody, Depends(_fetch_image_body)],
                             request: Request):
    """Fetch a public http(s) image pasted from clipboard HTML, with SSRF protection."""
    try:
        ok, result = await _run_until_disconnect(
            request, fetch_image.fetch(body.url, max_bytes=UPLOAD_MAX_BYTES),
        )
    except fetch_image.FetchImageError as error:
        _audit(request, "fetch_image", "-", outcome=f"rejected: {error.detail}"[:80])
        raise HTTPException(error.status, error.detail) from None
    if not ok:
        _audit(request, "fetch_image", "-", outcome="cancelled")
        return Response(status_code=499)
    data, mime, width, height = result
    _audit(request, "fetch_image", "-", detail=f"{mime} {len(data)}B")
    return Response(
        data,
        media_type=mime,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Image-Width": str(width),
            "X-Image-Height": str(height),
        },
    )


@app.post("/api/panes/{pane_id}/image")
async def send_image(pane_id: str, file: UploadFile, request: Request):
    """Attach an image to the pane: clipboard + Ctrl-V so the agent embeds it INLINE,
    falling back to typing the staged file's path when no clipboard tool works. A
    Freehand pane always gets the path, as a paste (see _deliver_image_locked).

    The clipboard offer is ALWAYS normalized to PNG — paste handlers ask the clipboard
    for image/png, so an offer in the upload's own mime (a phone JPEG) reads as empty
    and the paste silently no-ops. That mime mismatch was the original phone-attach
    bug; PNG-always fixes the happy path, and the typed-path fallback means a broken
    graphical session degrades to a working (if less pretty) paste, never a silent
    200. The upload is staged to disk in both modes."""
    # Canonical pane id for the same reason /send resolves one: _deliver_image types into
    # the pane, and send_keys locks per pane id.
    pane = _find_pane(request, "paste_image", pane_id)
    mime = file.content_type or "image/png"
    refuse = partial(_refuse, request, "paste_image", mime, pane=pane_id)
    if mime not in _EXT:
        refuse(415, f"unsupported image type: {mime}", audited="unsupported type")
    # Cap the read: an unbounded read() of a huge upload would balloon daemon memory.
    data = await file.read(UPLOAD_MAX_BYTES + 1)
    if len(data) > UPLOAD_MAX_BYTES:
        refuse(413, f"image too large (max {UPLOAD_MAX_BYTES // 2**20}MB)", audited="too large")
    if not data:
        refuse(400, "empty upload", audited="empty")
    detail = f"{mime} {len(data)}B"

    try:
        path, mode = await attach_image(pane.id, pane.pid, data, mime)
    except Exception as error:
        _audit(request, "paste_image", pane_id, outcome=f"error: {error}"[:80])
        if isinstance(error, tmux.PaneChangedError):
            raise HTTPException(409, str(error)) from error
        raise
    _audit(request, "paste_image", pane_id, detail=f"{detail} via {mode}")
    return {"ok": True, "mode": mode, "path": path, "bytes": len(data)}


async def attach_image(
    pane_id: str, expected_pid: str, data: bytes, mime: str, caption: str | None = None,
    watcher=None,
) -> tuple[str, str]:
    """Stage an already-validated image and deliver it to the pane, bound to the process
    the caller saw there (PaneChangedError if it changed). Returns (path, mode). The one
    delivery path for the pane composer's endpoint and Live Chat's send_image_to_pane.
    With a caption (even ""), the image, the caption and the submitting Enter go in as one
    composer draft under a single pane lock, so no other sender can land between them.
    Live Chat passes its `watcher`: under `python -m`, this module's app is not the one
    serving."""
    path = _stage_file(data, mime)
    # Delivery blocks (Pillow/subprocess waits), so run it outside the event loop.
    if caption is None:
        return path, await asyncio.to_thread(
            _input_attempt, pane_id, _deliver_image, pane_id, data, path, expected_pid)
    segments = [(data, path), *([caption] if caption else [])]
    return path, await _attempt(_draft_attempt, pane_id, expected_pid, segments, watcher=watcher)


def _stage_file(data: bytes, mime: str, filename: str | None = None) -> str:
    """Stage an upload to disk under a generated name (0600) and return its path, the
    form the agent in the pane opens it by. Only the extension comes from the client:
    a known image's from its mime, otherwise the final component of its filename, when
    that is a plain word (so `../../x.sh` stages as `file-….sh`), else its mime's."""
    suffix = Path(filename or "").suffix
    ext = _EXT.get(mime) or (
        suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix) else None
    ) or mimetypes.guess_extension(mime) or ""
    prefix = "img-" if mime in _EXT else "file-"
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=ext, dir=_stage_dir())
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)

    return path


def _stage_dir() -> Path:
    """The private directory uploads are staged in, pruned of stale ones."""
    # Prune stale stagings (the pane reads the file right after the paste; a day of
    # slack covers "answer later" without growing /tmp forever).
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    # /tmp is shared and sticky: someone could pre-create this path — as a symlink
    # (collecting our chmod + stagings at a target of their choosing) or as their own
    # plain directory (making our chmod EPERM). Stage only in a real dir we own; with
    # ownership verified, the chmod below cannot fail.
    if (
        IMG_DIR.is_symlink()
        or not IMG_DIR.is_dir()
        or IMG_DIR.stat().st_uid != os.getuid()
    ):
        raise HTTPException(
            500, f"{IMG_DIR} is not a directory we own; refusing to stage"
        )
    os.chmod(IMG_DIR, 0o700)  # don't let umask leave stagings listable
    cutoff = time.time() - 86400
    for old in IMG_DIR.iterdir():
        try:  # regular files only; tolerate races with concurrent prunes
            if old.is_file() and old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        except OSError:
            continue
    return IMG_DIR


def _part(upload_id: str) -> Path:
    if len(upload_id) != 32 or not set(upload_id) <= set("0123456789abcdef"):
        raise HTTPException(400, "an upload id is 32 hex digits")
    return _stage_dir() / f"part-{int(upload_id, 16):032x}"  # a number: no client text in the path


@app.post("/api/panes/{pane_id}/uploads/{upload_id}")
async def upload_slice(pane_id: str, upload_id: str, request: Request):  # noqa: ARG001 (a hub routes by it)
    """Append one slice of a large attachment. The tunnel in front of the daemon carries
    about 7 MB a request, so the composer sends each file ahead in slices and its draft
    carries only the file's name and type, after the `upload` id these were appended under.
    The path names the pane, so a hub forwards the slices to the machine its draft goes to."""
    path, data = _part(upload_id), bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > UPLOAD_MAX_BYTES:
            break  # over on its own: refused below with the rest of the upload
    # Received whole, then checked and appended with no await between: another request on
    # this id, or the compose that reads it, never sees half a slice or slips past the cap.
    # A refusal drops the whole upload, so no compose can take the part as a complete file.
    with path.open("ab") as fh:
        if fh.tell() + len(data) > UPLOAD_MAX_BYTES:
            path.unlink(missing_ok=True)
            raise HTTPException(413, "file too large")
        fh.write(data)
    return {"ok": True}


@app.post("/api/panes/{pane_id}/compose")
async def compose(pane_id: str, request: Request):
    """Audit every attempt, including upload validation and staging failures."""
    try:
        return await _compose(pane_id, request)
    except Exception as error:
        _audit(request, "compose", pane_id, outcome=f"error: {error}"[:80])
        # `typed`, not the error's type, says whether the pane holds part of the draft: any
        # refusal can come after its first segment (_deliver_composer).
        refused, typed = isinstance(error, tmux.PaneChangedError), hasattr(error, "typed")
        if refused or typed:
            raise HTTPException(409, {"message": str(error) if refused else "The terminal failed.",
                                      "typed": typed}) from error
        raise


async def _compose(pane_id: str, request: Request):
    """Receive the entire ordered draft before locking or typing into its pane."""
    pane = tmux.find_pane(pane_id)
    if pane is None:
        raise HTTPException(404, "pane not found")
    segments, secret, birth, page, shot, view, head = [], None, None, None, None, "", b""
    anyway = False
    # Multipart parsing finishes before delivery. Limits also bound the time a single
    # draft can occupy the pane lock; no client round trips happen inside that lock.
    async with request.form(max_files=16, max_fields=128, max_part_size=UPLOAD_MAX_BYTES) as form:
        text_bytes = 0
        for kind, value in form.multi_items():
            if kind == "text" and isinstance(value, str):
                text_bytes += len(value.encode())
                if text_bytes > 256 * 1024:
                    raise HTTPException(413, "composer text too large")
                segments.append(value)
            elif kind == "upload" and isinstance(value, str):  # the next file's bytes, sent ahead
                path = _part(value)
                try:
                    head = path.read_bytes()
                except FileNotFoundError:
                    raise HTTPException(400, "upload not found") from None
                path.unlink()
            elif kind == "file" and not isinstance(value, str):
                mime = value.content_type or "application/octet-stream"
                data, head = head + await value.read(UPLOAD_MAX_BYTES + 1 - len(head)), b""
                if len(data) > UPLOAD_MAX_BYTES:
                    raise HTTPException(413, "file too large")
                # Only an image's bytes stay in memory, for the clipboard; anything else
                # is delivered by its path, so the draft holds no copy of it.
                path = _stage_file(data, mime, value.filename)
                segments.append((data if mime in _EXT else b"", path))
            elif kind == "birth" and isinstance(value, str):  # the incarnation the user confirmed
                if not re.fullmatch(r"\d{1,10}", value):  # a pane's pid (tmux.py), nothing else
                    raise HTTPException(400, "birth is a pane's pid")
                birth = value
            elif kind == "scratch" and isinstance(value, str):  # sent from the scratch viewer
                page = value
            elif kind == "shot" and isinstance(value, str):  # the viewer's size and theme
                shot = re.fullmatch(r"(\d{2,4})x(\d{2,4})@([1-3])( dark)?", value)  # WxH@dpr
            elif kind == "view" and isinstance(value, str):  # its path and query in the folder
                view = value
            elif kind == "anyway" and value == "1":  # the user saw it held, and sends it
                anyway = True
            elif kind == "secret" and isinstance(value, str) and secret is None:
                if len(value.encode()) > 4095:  # the tty's line, less its newline
                    raise HTTPException(413, "password too long")
                secret = value
            else:
                raise HTTPException(400, "invalid composer segment")
    # A password answers a no-echo prompt alone, and never reaches an audit or log
    # line: the record says only that one was sent. See tmux.send_secret. The
    # converse, refusing plain text at that prompt, is send_keys' own guard.
    if bool(segments) == bool(secret):
        raise HTTPException(400, "send a draft or a secret")
    if not (secret or "").isprintable():  # a newline or ^D would end the read early,
        raise HTTPException(400, "a password is printable text")  # the rest run as input
    if birth and birth != pane.pid:  # a draft or a password, never into another incarnation
        raise tmux.PaneChangedError("The pane now runs something else.")
    if page is not None:  # which page it is about, from the folder, never from the client
        line = _scratch_dir and await asyncio.to_thread(scratch.about, Path(_scratch_dir), page)
        if secret or not line:
            raise HTTPException(400, "no such scratch page")
        # The whole page the user saw, attached as a pasted image is, and said so when cut
        # short; a failed render sends the words alone. It goes last, so the line and the
        # words are one paste: the line typed alone could be all that arrived.
        drawn = shot and await asyncio.to_thread(
            scratch_sidecars.capture, Path(_scratch_dir), WEB_DIR, page, view,
            (min(int(shot[1]), 2000), min(int(shot[2]), 2000)), int(shot[3]), dark=bool(shot[4]))
        png, height, full = drawn or (None, 0, 0)
        cut = [f" (screenshot cut at {height} of {full} px) "] if full > height else []
        words = segments.pop(0) if isinstance(segments[0], str) else ""
        segments[:0] = [line + words]
        segments += [(png, _stage_file(png, "image/png")), *cut] if png else []
    # A message and its Enter at a picker answer it (push.typed_held): held (a rendered
    # screenshot too: checked after it, as the screen may change meanwhile), and the phone
    # says why and offers to send it anyway, into the pane it checked. A password is the
    # answer its prompt asks for.
    run, *args = ((partial(_input_attempt, reply=True), tmux.send_secret, pane, secret) if secret
                  else (partial(_draft_attempt, typed=not anyway), birth or pane.pid, segments))
    try:
        await _attempt(run, pane.id, *args)
    except push.Held as held:
        raise HTTPException(409, {"message": str(held), "held": True, "birth": pane.pid}) from None
    if len(segments) == 1 and isinstance(segments[0], str) and hasattr(app.state, "pr_board"):
        app.state.pr_board.merging(segments[0])  # from any button or typed: shown as Merging
    _audit(request, "compose", pane_id,
           detail="secret" if secret else f"{len(segments)} segments")
    return {"ok": True}


def _draft_attempt(pane_id: str, expected_pid: str, segments: list, *, typed: bool = True,
                   **kwargs):
    """A composer draft and its Enter as one `typed` _input_attempt (its `watcher`, `stop`).
    Its staged files are dropped if it ends before its keys start: held, stopped, or its
    check failed."""
    started = []
    def deliver() -> str | None:
        started.append(True)
        return _deliver_composer(pane_id, expected_pid, segments)
    try:
        return _input_attempt(pane_id, deliver, reply=True, typed=typed, **kwargs)
    except BaseException:
        for staged in () if started else segments:
            if isinstance(staged, tuple):
                Path(staged[1]).unlink(missing_ok=True)
        raise


def _deliver_composer(pane_id: str, expected_pid: str, segments: list) -> str | None:
    """Type a whole draft under one lock; returns the last file's delivery mode, if any.
    An error once a segment is in the pane carries `typed`."""
    mode, typed = None, False
    with tmux.send_transaction(pane_id) as identity:
        # Include time spent uploading and waiting for the lock in the identity guard.
        if identity != expected_pid:
            raise tmux.PaneChangedError("The pane changed during the upload.")
        try:
            for segment in segments:
                tmux.check_pane(pane_id, identity)
                if isinstance(segment, str):
                    tmux.send_keys(pane_id, segment, enter=False, expected_pid=identity, paste=True)
                else:
                    mode = _deliver_image(pane_id, *segment, identity)
                typed = typed or segment != ""
            tmux.check_pane(pane_id, identity)
            tmux.send_keys(pane_id, "", enter=True, expected_pid=identity)
        except Exception as error:
            if typed:
                error.typed = True
            raise
    return mode


# Clipboard ownership is global even when two drafts target different panes.
_image_delivery_lock = threading.Lock()


def _deliver_image(pane_id: str, data: bytes, path: str, expected_pid: str) -> str:
    with tmux.send_transaction(pane_id) as identity, _image_delivery_lock:
        if identity != expected_pid:
            raise tmux.PaneChangedError("Pane changed while uploading; image was not sent.")
        tmux.check_pane(pane_id, expected_pid)
        return _deliver_image_locked(pane_id, data, path, identity)


def _deliver_image_locked(pane_id: str, data: bytes, path: str, identity: str) -> str:
    """Get the staged image into the pane; returns the mode for audit/response.
    Clipboard-first: normalize to PNG and Ctrl-V for the inline embed. But a LOCKED
    session means the pane's app cannot read the clipboard (GNOME blocks unfocused
    reads) and the Ctrl-V would silently paste nothing — exactly the remote/phone
    case — so deliver by typed path instead; inline embeds are a desk luxury.

    Freehand reads the clipboard only through the display its own environment names
    (wl-paste when WAYLAND_DISPLAY is set, else xclip on DISPLAY), and an agent started
    in a tmux server launched outside the desktop has neither, so its Ctrl-V finds no
    image. It attaches an image file pasted as its path, so it gets the path, pasted."""
    tools: list[str] = []
    pane = tmux.find_pane(pane_id)
    by_path = pane is not None and _host_tool(pane) == "freehand"
    # Only a known image's bytes arrive here (compose keeps no others): anything else is
    # the agent's to open by path, and never goes through Pillow.
    if data and not by_path and not tmux.session_locked():
        try:
            png = data if data[:8] == b"\x89PNG\r\n\x1a\n" else _to_png(data)
            tools = tmux.set_clipboard_image(png)
        except Exception:  # noqa: BLE001 - undecodable: the path route still works
            pass
    tmux.check_pane(pane_id, identity)
    if tools:
        tmux.send_keys(pane_id, "C-v", enter=False, literal=False)
        # Claude Code reads + transcodes the pasted image ASYNCHRONOUSLY after C-v,
        # showing its [Image #N] placeholder only once done. Whatever we send next
        # (the following text segment, or submitComposer's final Enter) must not race
        # that ingest, or it lands ahead of the image / submits a half-built line.
        # Runs in a worker thread (to_thread), so this blocks nobody on the loop.
        time.sleep(0.4)
    else:
        # Spaces both sides: the client may have just typed draft text into the
        # pane, and the path must not concatenate onto it (agents trim the space).
        tmux.send_keys(pane_id, f" {path} ", enter=False, literal=True, paste=by_path)
    return f"clipboard:{'+'.join(tools)}" if tools else "path"


def _to_png(data: bytes) -> bytes:
    """Transcode image bytes to PNG (Pillow — already a dependency of the LLM stack)."""
    buf = io.BytesIO()
    with Image.open(io.BytesIO(data)) as im:
        # Dimension guard BEFORE any pixel decode (open only parses the header):
        # a tiny compressed bomb can inflate to gigapixels and pin the daemon.
        # ~40MP comfortably covers any phone photo. Raising routes the caller to
        # the path fallback — the daemon never decodes the bomb.
        if im.width * im.height > 40_000_000:
            raise ValueError(f"suspicious dimensions {im.width}x{im.height}")
        im.save(buf, "PNG")
    return buf.getvalue()


def _add_slash(prefix: str) -> Callable:
    """A handler redirecting to prefix/, keeping the query."""
    def slash(request: Request) -> RedirectResponse:
        query = request.url.query
        return RedirectResponse(prefix + "/" + (f"?{query}" if query else ""))
    return slash


def _mount_static(prefix: str, directory: str, files=StaticFiles) -> None:
    """Serve a directory read-only at prefix/, before the "/" mount so it wins. StaticFiles
    confines lookups to the directory (no ../ or symlink escape) and lists nothing.
    Bare prefix (no trailing slash) 404s under the real ASGI server — the mount only
    answers prefix/… and the later "/" catch-all doesn't serve it either. (Note:
    Starlette's TestClient *does* auto-redirect it, so this route looks removable in a
    unit test but is load-bearing in production — don't delete it.)"""
    app.add_api_route(prefix, _add_slash(prefix), include_in_schema=False)
    app.mount(prefix, files(directory=directory, html=True), name=prefix.strip("/"))


# Docs site (Hugo build) at /docs. The site is built with --baseURL /docs/ (see
# Makefile), so its assets already reference /docs/... — mounting the tree here serves
# them verbatim; StaticFiles strips the /docs prefix on lookup. Off by default (no dir =
# no mount), so dev — which runs Hugo's own hot-reload server — isn't shadowed by stale
# built files. TMUXRC_DOCS_DIR overrides the location.
# /api/version reports DOCS_MOUNTED so the client hides its Docs link instead of linking
# to a 404 when the site was never built. index.html, not just the dir: an empty or
# half-written build dir would mount yet still 404 at /docs/.
_docs_dir = os.environ.get("TMUXRC_DOCS_DIR") or str(
    _REPO_ROOT / "docs-site" / "serve"
)
DOCS_MOUNTED = (Path(_docs_dir) / "index.html").is_file()
if DOCS_MOUNTED:
    _mount_static("/docs", _docs_dir)

# Throwaway previews (mocks, a built site under review) at /scratch/, so showing one on
# the phone needs no second tunnel: it rides the same authenticated front door as /docs.
# Only an explicitly configured dir is served — there is no default — because whatever
# lands in it is published to everyone the tunnel admits. Mocks worth keeping belong in
# docs-site/static/mocks/ instead, which ships with the docs at /docs/mocks/.
_scratch_dir = scratch.configured()
if _scratch_dir:
    def _who() -> tuple:
        """What scratch needs to say who made a folder: the panes, their accounts, the app's
        stylesheet and the pane a running agent session is in."""
        watcher = app.state.watcher
        states, homes = list(watcher.states), {}  # Codex homes by pid, read once per look
        return (states, accounts.report(states, watcher.pane_birth)["profiles"],
                WEB_DIR / "m" / "style.css",
                lambda entry: live.running_pane(entry, watcher, homes=homes))

    def _republish(item: dict) -> None:
        scratch_publish.ready(Path(_scratch_dir), item["name"], WEB_DIR, app.state.push.sender.send)

    def _sidecars(listed: list[dict], *, describe: bool = True) -> None:
        """Queue the listed folders' missing thumbnails and descriptions; a published one is
        copied again once they are made, so its copy has the new thumbnail."""
        scratch_sidecars.queue(Path(_scratch_dir), WEB_DIR, listed,
                               describe and getattr(app.state.watcher, "use_llm", False),
                               then=_republish)

    @app.get("/api/panes/{pane_id}/scratch")
    def pane_scratch(pane_id: str) -> list[dict]:
        """The scratch pages this pane's session made, for its overview's Links."""
        if not app.state.watcher.booted():  # no panes yet to match pages to: not "none made"
            raise HTTPException(503, "the daemon is starting; try again")
        states, profiles, _style, pane_of = _who()
        return scratch.made_by(Path(_scratch_dir), pane_id, states, profiles, pane_of,
                               side_by_side.owners(states, pane_id))

    def _scratch_listing(*, archived: bool = False) -> list[dict]:
        if idx := _scratch_index():
            return idx.listing(archived=archived)
        return scratch.listing(Path(_scratch_dir), archived=archived)

    def _shelf() -> list[dict]:
        with suppress(PermissionError):  # `.archive` is no folder of ours: nothing is archived
            return _scratch_listing(archived=True)
        return []

    @app.get("/api/scratch")
    def scratch_pages() -> list[dict]:
        """Every page, the archived ones last, for the app's search. Who made each,
        and whether it stopped, is as the gallery was last drawn: finding that takes seconds,
        which no search waits for."""
        makers = _gallery.get("makers", ({}, {}))
        return [p for listed, made, under in zip(
                    (_scratch_listing(), _shelf()), makers, ("", f"{scratch_markdown.ARCHIVE}/"),
                    strict=True)
                for p in scratch.searched([i | made.get(i["name"], {}) for i in listed], under)]

    # The gallery as last drawn, kept so a visit never waits seconds for who made each page,
    # and saved, so the first visit after a restart doesn't wait for the first draw either.
    _saved = accounts.store_path().with_name("scratch-gallery.json")
    _gallery: dict = scratch.load(_saved, {}).get(_scratch_dir) or {}
    _drawing = threading.Lock()

    def _redraw() -> None:
        """Draw the gallery again if what it shows changed (scratch.drawn_from). An open
        gallery reloads once the page does: its tag is the page's hash."""
        try:
            with _drawing:
                booted = app.state.watcher.booted()  # asked first: drawn before, drawn again
                listed = _scratch_listing()
                key = (scratch.drawn_from(listed, list(app.state.watcher.states),
                                          _gallery.get("panes", ())), booted)
                if _gallery.get("key") == key:
                    return
                states, profiles, style, pane_of = _who()
                scratch.resolve(shelf := _shelf(), states, profiles, pane_of)
                page = scratch.page(Path(_scratch_dir), states, profiles, style, pane_of,
                                    partial(_sidecars, describe=False), _docs(),
                                    publishing=scratch_publish.configured(), listed=listed,
                                    seen="LISTING_TAG")
                seen = str(hash(page))
                drawn = (f"seen={seen}".join(page.rsplit("seen=LISTING_TAG", 1)), seen)
                _gallery.update(key=key, panes={i["pane"] for i in listed}, drawn=drawn,
                                makers=[{i["name"]: {k: i[k] for k in ("who", "where", "state")}
                                         for i in of} for of in (listed, shelf)])
                scratch.save(_saved, {_scratch_dir: {"drawn": drawn, "uid": tmux.server_uid()}})
        except Exception:  # served all the same: the next check draws it
            logger.warning("drawing the scratch gallery failed", exc_info=True)

    def _watched() -> bool:
        return (idx := _scratch_index()) is not None and idx.active

    def _drawn() -> tuple[str, str]:
        """The gallery and its tag: as kept while scratch is watched, else the copy saved
        before a restart while tmux is the same server (its pane ids the same panes), else
        drawn now."""
        if not (_watched() if "key" in _gallery else _gallery.get("uid") == tmux.server_uid()):
            _redraw()
            if "key" not in _gallery:
                raise HTTPException(503, "the gallery is being drawn; try again")
        return _gallery["drawn"]

    async def _keep_gallery() -> None:
        """Keep the gallery drawn from boot on: ten times a second until the panes are read,
        every two seconds after while scratch is watched (else each visit draws)."""
        if idx := _scratch_index():
            await idx.wait_ready()
        while True:
            if (booted := app.state.watcher.booted()) and (_watched() or "key" not in _gallery):
                await asyncio.to_thread(_redraw)
            await asyncio.sleep(2 if booted else 0.1)

    def _docs() -> str:
        return "/docs/scratch/" if DOCS_MOUNTED else scratch.DOCS

    def _visit() -> str:
        page = _drawn()[0]
        _sidecars([i for i in _scratch_listing() if not i["pending"]])  # as a visit always has
        return page

    @app.get("/scratch/", include_in_schema=False)
    async def scratch_listing(archived: str | None = None, seen: str | None = None,
                              pane: str | None = None) -> Response:
        """The gallery of scratch's folders (openbus/scratch.py), ahead of the mount;
        `?archived`, the archive's; `?pane`, opened from that pane's Links. `?seen=<its tag>`
        is the open gallery asking whether to reload, as an image that loads only on a
        change. Not a fetch: the gallery keeps the sandbox of every /scratch/ page (no same
        origin, connect-src 'none'). Opening it to fetches would need CORS for the opaque
        origin "null", which every agent page shares, or the app's own origin, for a page
        that renders agent-written text."""
        is_archived = archived is not None
        if seen is not None:
            now = await asyncio.to_thread(lambda: scratch.tag(
                _scratch_listing(archived=True), list(app.state.watcher.states))
                if is_archived else _drawn()[1])
            return Response(None, 204) if seen == now else Response(
                _PIXEL, media_type="image/gif")
        def gallery() -> str:
            if not (is_archived or pane):
                return _visit()
            # A pane's is drawn now, for what its runs made, under the kept one's tag, read
            # first: a change while it is drawn reloads it.
            kept, who = None if is_archived else _drawn()[1], _who()
            return scratch.page(
                Path(_scratch_dir), *who, _sidecars, _docs(), archived=is_archived,
                publishing=scratch_publish.configured(),
                listed=_scratch_listing(archived=is_archived), seen=kept,
                **({"owner": side_by_side.owners(who[0], pane)} if pane else {}))
        return HTMLResponse(await asyncio.to_thread(gallery))

    _PIXEL = bytes.fromhex("47494638396101000100000000002c00000000010001000002024401003b")

    class ScratchBody(BaseModel):
        action: Literal["archive", "unarchive", "delete", "publish", "unpublish"]
        names: list[str]

    @app.post("/api/scratch")
    def scratch_act(body: ScratchBody, request: Request) -> dict:
        """Archive, unarchive, delete (from the archive), publish or unpublish the gallery's
        selected folders."""
        publishing = body.action.endswith("publish")
        if publishing and not scratch_publish.configured():
            raise HTTPException(400, "publishing is not set up: TMUXRC_SCRATCH_PUBLISH")
        try:
            root = Path(_scratch_dir)
            if publishing:
                done = scratch_publish.act(root, body.action, body.names, WEB_DIR,
                                           app.state.push.sender.send)
            else:  # deleted, a published folder's copy goes too, unless a live one has its name
                gone = {n for n in body.names if body.action == "delete"
                        and scratch_publish.hosted(n)
                        and not (scratch.named(root, n, fresh=True) or {}).get("publish")}
                done = scratch.act(root, body.action, body.names)
                scratch_sidecars.forget(done)
                for name in gone.intersection(done):
                    scratch_publish.later(lambda n=name: scratch_publish.unpublish(root, n),
                                          name, app.state.push.sender.send)
        except (ValueError, PermissionError) as e:
            raise HTTPException(400, str(e)) from e
        if done:  # drawn again before the answer, on which the gallery reloads
            _redraw()
        _audit(request, f"scratch_{body.action}", "-", ",".join(done))
        return {"done": done}

    @app.get("/api/scratch/{name}/pane")
    async def scratch_pane(name: str, archived: bool = False, wait: bool = True) -> dict:
        """scratch_maker, but a page whose conversation was just reopened, here or by Live
        Mode, is answered once its agent is at its prompt (live.starting), so no device sends
        to an agent still starting. Held no longer than a tunnelled request may be (not at
        all without `wait`: a viewer opening shows the page meanwhile), then `waking`, with
        the page's fields but no pane: ask again. A lookup during which the page's writer
        changed or a launch of it began is made again: the panes it read may predate that one;
        and one launched before it is held by its mark from then, though it settled meanwhile.
        A page the user moved (PUT) never waits, once the pane found is the one they picked."""
        loop = asyncio.get_running_loop()
        until = loop.time() + (LIVE_HOLD_SECONDS if wait else 0)
        writer = partial(scratch.writer, Path(_scratch_dir), name)

        def look() -> tuple[dict, asyncio.Event | None, tuple | None, bool]:
            sid = None if archived else writer()
            before, launched = live.starting.get(sid), live.launches[sid]
            to = scratch_maker(name, archived)
            again = (None if archived else writer()) != sid or live.launches[sid] != launched
            states = list(app.state.watcher.states)
            pick = scratch.bound(states).get(name)
            return to, live.starting.get(sid) or before, pick and next(
                (pick, s.get("birth")) for s in states if s.get("pane_id") == pick), again
        to = None
        try:
            while True:
                async with asyncio.timeout_at(None if to is None else until):  # again: time left
                    to, up, picked, again = await asyncio.to_thread(look)
                if not again and (up is None or picked == (to.get("pane"), to.get("birth"))):
                    return to
                if again or picked:  # a launch, a revision or a move during the lookup: again
                    if loop.time() >= until:
                        break
                    continue
                async with asyncio.timeout_at(until):
                    await up.wait()
        except TimeoutError:
            pass
        # the page's own fields once the request may last no longer, so its viewer shows them
        return {**to, "pane": None, "birth": None, "session": None, "waking": True}

    def scratch_maker(name: str, archived: bool = False) -> dict:
        """The open pane a scratch folder's messages go to (scratch.maker): the viewer's
        composer. And its title and icon, for the viewer's bar and the tab; an archived
        folder's are all it has."""
        root = Path(_scratch_dir)
        if archived:  # a live folder may have its name since
            page = scratch.named(scratch.archive(root), name) or {}
            return {"title": page.get("title"), "icon": page.get("icon")}
        watcher = app.state.watcher
        states = list(watcher.states)
        pane = scratch.maker(root, name, states, lambda entry: live.running_pane(entry, watcher),
                             side_by_side.owners(states)) or {}
        live_page = scratch.named(root, name)
        page = live_page or scratch.named(scratch.archive(root), name) or {}
        sid = (live_page or {}).get("session_id")
        resumed = None if pane or not sid else live.resumed_at(sid)
        elsewhere = False
        if resumed and (seen := next((s for s in states if (
                s.get("pane_id"), s.get("birth")) == resumed), None)):
            # Resume's own pane (not an earlier occupant of its id), where agent-history's scan
            # can't see it running: the page's only while it still shows this conversation
            elsewhere = live.showing(sid, watcher) != resumed[0]
            pane = {} if elsewhere else seen
        offer = None  # with no pane, the conversation Resume would reopen: a live page's, where
        # a window can open (not while Resume's pane, showing another, would be all it found)
        if not pane and sid and not elsewhere and not os.environ.get("TMUXRC_TARGET"):
            entry = agent_history.get(sid) or {"running_unknown": True}
            at = resumed[0] if resumed else (
                entry.get("running") and live.running_pane(entry, watcher))
            offer = None if live.refusal(entry, at) else sid  # only what resume would open or find
        return {"pane": pane.get("pane_id"), "birth": pane.get("birth"), "session": offer,
                "about": scratch.about(root, name), "title": page.get("title"),
                "icon": page.get("icon")}

    def _makers() -> tuple:
        """What scratch.update finds a page's agent by."""
        watcher = app.state.watcher
        return list(watcher.states), lambda entry: live.running_pane(entry, watcher)

    @app.get("/api/scratch/{name}/version")
    def scratch_version(name: str, archived: bool = False) -> dict:
        """The folder's version (scratch.version) and the `update` under way to its page
        (scratch.update), for the scratch viewer, and when its files last changed, for its
        "Updated". Where the host publishes, a live folder's published copy and why its last
        copy failed too, for the viewer's Publish (never an archived one's, as the gallery's)."""
        root = Path(_scratch_dir)
        if (i := scratch.viewed(root, f"{scratch_markdown.ARCHIVE}/{name}" if archived
                                else name)) is None:
            raise HTTPException(404)  # mid-rewrite, gone or in progress: no answer, not a change
        answer = {"version": scratch.version(i), "update": scratch.update(i, *_makers()),
                  "updated": i["updated"]}
        # none for an archived page, at its old link too
        if i["folder"].parent != root or not scratch_publish.configured():
            return answer
        return {**answer, "publishing": True, "publish": i["publish"],
                "publish_failed": i["publish_failed"]}

    class ScratchPane(BaseModel):
        pane: str
        birth: str

    @app.put("/api/scratch/{name}/pane")
    def scratch_move(name: str, body: ScratchPane, request: Request) -> dict:
        """Send a scratch folder's messages to this open pane from now on (scratch.bind)."""
        try:
            scratch.bind(Path(_scratch_dir), name, body.pane, body.birth,
                         list(app.state.watcher.states))
        except ValueError as e:
            _refuse(request, "scratch_move", name[:120], 422, str(e))
        _audit(request, "scratch_move", body.pane, name[:120])
        return scratch_maker(name)

    @app.post("/api/scratch/{name}/resume")
    async def scratch_resume(name: str, request: Request, session: str = "") -> dict:
        """Reopen `session`, the conversation that made a scratch folder whose pane has closed
        (only while the folder still names it), as Live Mode resumes one (live.resume, which
        never starts it twice). Answered as soon as its window is open: GET .../pane then
        says where it is, once its agent is at its prompt. The gallery follows a session to
        its new pane (scratch.resolve), so nothing is bound."""
        refuse = partial(_refuse, request, "scratch_resume", name[:120])
        _single_pane(refuse, "a resumed conversation")
        if (await asyncio.to_thread(scratch_maker, name))["pane"]:
            return {"waking": True}  # resumed or moved meanwhile
        def changed() -> str | None:  # asked again under resume's lock: it may have queued
            # from disk: the index may not have seen a rewrite yet
            page = scratch.named(Path(_scratch_dir), name, fresh=True) or {}
            if not page.get("session_id"):
                return "no conversation was recorded for this page"
            return None if page["session_id"] == session else (
                "this page has changed since it was opened: open it again")
        if why := await asyncio.to_thread(changed):
            refuse(409, why)
        found = await live.resume(session, app.state.watcher, {}, still=changed)
        if not (pane := found.get("pane_id")):
            refuse(409, found["reason"])
        if found.get("status") == "opened":  # a window, not yet its prompt; not one found
            _audit(request, "scratch_resume_launch", pane, name[:120])
        return {"waking": True}

    def _pins() -> Path:
        return accounts.store_path().with_name("pins.json")  # the state dir: every device's

    scratch.BINDINGS = _pins().with_name("bindings.json")

    @app.get("/api/pins")
    def get_pins() -> list[dict]:
        """The scratch pages pinned to the app's menu (scratch.pinned)."""
        return scratch.pinned(Path(_scratch_dir), _pins())

    @app.put("/api/pins")
    def put_pins(names: list[str], request: Request) -> list[dict]:
        """Pin exactly these folders, in order (scratch.pin)."""
        detail = repr(names)[:240]
        try:
            pins = scratch.pin(Path(_scratch_dir), _pins(), names)
        except ValueError as e:
            _refuse(request, "pin", detail, 422, str(e))
        _audit(request, "pin", "-", detail)
        return pins

    _mount_static("/scratch", _scratch_dir, partial(
        scratch_markdown.Files, web=WEB_DIR,
        pending=lambda name: scratch.placeholder(Path(_scratch_dir), name, _who),
        updating=lambda name: scratch.bar(Path(_scratch_dir), name, *_makers())))

# The notes folder mentions.py watches, read on the phone at /notes/ with scratch's Markdown
# pages (sandboxed as theirs are), and written only by a line added to its inbox file
# (TMUXRC_NOTES_INBOX, under the folder). Unset, or in single-pane mode (where no mention
# starts), there is no Notes. A folder not there yet is served once it is.
_notes_dir = not os.environ.get("TMUXRC_TARGET") and os.environ.get("TMUXRC_MENTIONS_DIR")
if _notes_dir:
    _mount_static("/notes", _notes_dir, partial(scratch_markdown.Files, web=WEB_DIR,
                                                archive=False, check_dir=False))

    class InboxLine(BaseModel):
        text: str

    @app.post("/api/notes/inbox")
    def notes_inbox(body: InboxLine, request: Request) -> dict:
        inbox = os.environ.get("TMUXRC_NOTES_INBOX") or "inbox.md"
        try:
            mentions.add_to_inbox(_notes_dir, body.text, inbox)
        except (ValueError, OSError) as e:
            _refuse(request, "notes_inbox", inbox, 400, str(e))
        _audit(request, "notes_inbox", "-", inbox)
        return {"file": inbox}


def _visited(kind: str, key: str) -> None:
    """Note what the user opened, for the ☰ drawer's Recent (History.visit).
    Not what a Dive did."""
    if (history := getattr(app.state, "history", None)) and not dive.driving.get():
        history.visit(kind, key)


RECENT = 5  # rows in the ☰ drawer's Recent, and its scratch


def _scratch_index() -> ScratchIndex | None:
    """The live ScratchIndex for `_scratch_dir` while the daemon's watcher is mounted."""
    idx = getattr(app.state, "scratch_index", None)
    return idx if idx is not None and _scratch_dir and idx.root == Path(_scratch_dir) else None


def _recent_scratch(n: int = RECENT) -> list[dict]:
    """The scratch pages last opened or changed, newest first (scratch.opened)."""
    if not _scratch_dir:
        return []
    history = getattr(app.state, "history", None)
    seen = history.visits("scratch") if history else []
    if idx := _scratch_index():
        return idx.opened(seen, n, app.state.watcher.states)
    return scratch.opened(Path(_scratch_dir), seen, n, app.state.watcher.states)


@app.get("/api/recent")
def recent(n: Annotated[int, Query(ge=1, le=50)] = RECENT) -> dict:
    """The ☰ drawer's Recent: the panes last opened and the scratch pages last opened or
    changed, newest first, those still there. Read again as /api/state's scratch_rev moves."""
    history = getattr(app.state, "history", None)
    seen = history.visits if history else lambda _kind: []
    watcher, server = app.state.watcher, tmux.server_uid()
    alive = {pane_key(server, s["pane_id"], watcher.pane_birth(s["pane_id"])): s["pane_id"]
             for s in watcher.states}
    # A visit a Mac saved before its boot id could be read names this server as
    # 'nobootid:<pid>' if it has run since (tmux.same_server); each pane shows once, newest.
    old = f"nobootid:{server.rpartition(':')[2]}:"
    panes, shown = [], set()
    for key, at in seen("pane"):
        new = key.startswith(old) and f"{server}:{key[len(old):]}"
        if new in alive and not tmux.same_server(old[:-1], at, server):  # asked for live panes only
            continue
        if (pane := alive.get(new or key)) and pane not in shown:
            shown.add(pane)
            panes.append({"pane_id": pane, "at": at})
    return {"panes": panes[:n], "scratch": _recent_scratch(n)}


def _bind() -> tuple[str, int]:
    return os.environ.get("TMUXRC_HOST", "127.0.0.1"), int(os.environ.get("TMUXRC_PORT", "18030"))


def _local_url() -> str:
    """The app's address from this machine, where no login stands in front of it."""
    host, port = _bind()
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)  # a wildcard: loopback
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def _scratch_env() -> dict[str, str | None] | None:
    """Opt-in (TMUXRC_SCRATCH_ADVERTISE=1), else None: the served scratch dir, its public
    URL when TMUXRC_SCRATCH_URL is set, and a local URL (the public one sits behind the
    user's login, so an agent checks its page here), for tmux's global environment, which
    new panes and their agents inherit. Off by default: it writes to the user's own tmux
    server. tmux outlives the daemon, so whatever is no longer configured is None: removed,
    not kept."""
    if os.environ.get("TMUXRC_SCRATCH_ADVERTISE") != "1":
        return None
    env = {"TMUXRC_SCRATCH_DIR": _scratch_dir,
           "TMUXRC_SCRATCH_URL": os.environ.get("TMUXRC_SCRATCH_URL") or None,  # "" = unset
           "TMUXRC_SCRATCH_LOCAL_URL": f"{_local_url()}/scratch"}
    return {name: value if _scratch_dir else None for name, value in env.items()}


def _advertise_scratch() -> bool:
    """Export _scratch_env to the running tmux server; the watcher calls it for each server
    it sees. Whether tmux has it now: a failed write is tried again on the next tick."""
    try:
        for name, value in (_scratch_env() or {}).items():
            tmux.set_env(name, value)
    except (subprocess.CalledProcessError, OSError):  # gone mid-tick, or no tmux binary
        logger.warning("Could not advertise the scratch dir to tmux", exc_info=True)
        return False
    return True

# The app's page, at every address it answers: /m/ and /m/index.html, and bare /m, which the
# "/" mount below would answer with a 307 built from the request's own scheme/host — behind
# the TLS-terminating phone tunnel that is http://…/m/, an origin the phone can't reach
# (#174). GET and HEAD both, since phones/PWAs probe with HEAD. The 404 is inline HTML
# rather than HTTPException(404): the JSON {"detail":"Not Found"} body made the phone
# browser download an "m.json" file (#174), whereas text/html is rendered. The check is
# per-request, so a daemon started before the assets were deployed recovers without a
# restart. (Starlette's TestClient follows that 307 by default; test_mobile_entrypoint sets
# follow_redirects=False on purpose to pin the bare /m route.)
#
# Its module URLs carry the assets' version (/v/0/ in the file, /v/<version>/ as served, any
# version serving today's web/), and its import map sends every import there too. no-store
# is not enough: WebKit keeps a module in its in-memory module map across reloads by URL, so
# a deploy that changed app.js and sidebar.js booted the new app.js against the old sidebar.
# New files are new URLs, and a reload (the boot screen's included) fetches them all.
def mobile_ui() -> HTMLResponse:
    entrypoint = WEB_DIR / "m" / "index.html"
    if not entrypoint.is_file():
        return HTMLResponse(
            "<!doctype html><title>Not found</title>"
            "<h1>Mobile UI assets are not installed</h1>",
            status_code=404,
        )
    return HTMLResponse(entrypoint.read_text().replace("/v/0/", f"/v/{_web_version()}/"))


for _path in ("/m", "/m/", "/m/index.html"):
    app.add_api_route(_path, mobile_ui, methods=["GET", "HEAD"], include_in_schema=False)


# "/" was the retired desktop UI's address, so bookmarks and Home Screen apps installed from
# it still land here. Redirect rather than move the app: /m/ keeps its manifest, scope and
# service-worker registration, so a phone app installed from /m is untouched. The Location is
# relative for the same TLS-terminating-tunnel reason as /m above, and the browser carries
# the fragment across the redirect itself; m/app.js rewrites the old desktop hash routes.
app.add_api_route("/", _add_slash("/m"), methods=["GET", "HEAD"], include_in_schema=False)


# Static files last so /api/* and /docs win. html=True serves index.html at /m/.
if WEB_DIR.is_dir():
    app.mount("/v/{version}", StaticFiles(directory=str(WEB_DIR)), name="versioned")
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")


def main() -> None:
    if sys.argv[1:2] in (["export"], ["import"]):
        export.cli(sys.argv[1:])
        return
    if sys.argv[1:2] == ["scratch"]:
        scratch_publish.cli(sys.argv[2:], WEB_DIR)
        return
    if sys.argv[1:2] == ["history-graph"]:
        history_graph.cli(sys.argv[2:])
        return
    import uvicorn  # noqa: PLC0415 - entrypoint-only; keeps `import openbus.server` cheap

    # Reload watches the package source and restarts the process on edits (resetting
    # the watcher's in-memory cache — safe, tmux is the source of truth and state
    # rebuilds within a couple ticks). Defaults ON from a source checkout, OFF when
    # installed as a wheel (no editable source to watch — and a relative reload dir there
    # made uvicorn fall back to watching all of $HOME). TMUXRC_RELOAD forces it either way.
    # Parse it as a real boolean — a bare `!= "0"` would read TMUXRC_RELOAD=false (or an
    # empty value from a `.env` line) as truthy and force a reloader onto immutable
    # site-packages on a wheel install.
    reload = env_flag("TMUXRC_RELOAD", "1" if FROM_CHECKOUT else "0")
    # proxy_headers=False: uvicorn's default rewrites request.client from
    # X-Forwarded-For on loopback connections — and the tunnel relay forwards Cloud
    # Run's XFF, so legit tunnel requests LOOKED like they came from the relay's IP and
    # the audit trust gate (loopback-only) refused their identity. The direct TCP peer
    # is what the trust model needs.
    # log_config=None: don't install uvicorn's own handlers/formatters — its loggers
    # (uvicorn.access etc.) then propagate to root and share the timestamped format above.
    # timeout_graceful_shutdown: by default a restart waits for every connection to close,
    # and a phone's live stream or long poll never does, so the daemon sat ~50s with its
    # listener closed and pages loading mid-restart lost their scripts. Clients reconnect
    # anyway; the lifespan teardown still runs in full after the cut.
    host, port = _bind()
    # A thread back from any system call waits this long for the GIL while another computes,
    # so at Python's 5ms a page that reads thousands of small files took a minute whenever
    # two threads were busy, and every request waited its turn at each read.
    sys.setswitchinterval(0.0005)
    uvicorn.run(
        "openbus.server:app" if reload else app,
        proxy_headers=False,
        log_config=None,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=[str(_PKG_DIR)] if reload else None,
        timeout_graceful_shutdown=3,
    )


if __name__ == "__main__":
    main()
