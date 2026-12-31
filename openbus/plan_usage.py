"""Claude and Codex plan limits: how much of each account's 5h and 7d windows is used.

One meter per login: a pane's agent reads CLAUDE_CONFIG_DIR or CODEX_HOME (else HOME) from
its environment, so two panes may draw on two plans, and dirs on one login share a meter.
Codex writes its limits into its own session logs, so reading them needs no token. Claude
publishes them only through an undocumented OAuth endpoint, polled at most every CLAUDE_TTL
per account.
An omp pane counts toward the Claude accounts its omp profile is signed in to, as omp's own
usage report names them. Antigravity CLI and Gemini CLI logins come from google_quota.
See docs/design/plan-usage.md.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import heapq
import json
import logging
import os
import re
import stat
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from contextlib import suppress
from functools import partial
from pathlib import Path

from . import antigravity, expunge, google_quota, tmux
from .google_quota import OPENER, _epoch, window_name

logger = logging.getLogger(__name__)
POLL = 60  # Codex logs are local and cheap; the Claude endpoint is still CLAUDE_TTL
CLAUDE_TTL = 300
# How old a reading may be and still stand in for a failed read: three Claude polls, so one
# or two transient failures in a row keep the meter up (a 5h window moves a few points in
# that time), while an outage, or an expired token nobody refreshes, still reads unavailable.
STALE_OK = 3 * CLAUDE_TTL
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_WINDOWS = {"five_hour": ("5h", 5 * 3600), "seven_day": ("7d", 7 * 86400)}
ENV = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
# Names that sign each agent in elsewhere than its config dir's login (a token, an API key,
# another endpoint, a cloud backend, Claude's apiKeyHelper or Codex's model_provider
# setting): that login's meter says nothing of the limit such a pane hits. Set to a
# false-like value (OFF), a name is off.
ELSEWHERE = {"claude": {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK",
                        "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "apiKeyHelper"},
             "codex": {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "model_provider",
                       "base_url"}}  # any *_base_url setting: openai_, chatgpt_
OFF = {"", "0", "false", "no", "off"}
SETTINGS_MAX = 1 << 20  # a settings file is a few KB; a bigger one is not one
MANAGED = Path("/etc/claude-code")  # Claude's system-wide policy and its drop-ins
# The Google CLIs' processes, and the variables that pick their login (google_quota).
GOOGLE_ENV = {"antigravity": ("agy", ("HOME", "AGY_ADC_AUTH")),
              "gemini": ("gemini", ("HOME", "GEMINI_CLI_HOME", "GOOGLE_CLOUD_PROJECT",
                                    "GOOGLE_CLOUD_PROJECT_ID"))}
OMP = ["usage", "--json", "--provider", "anthropic"]  # ~1s; every provider takes ~15s
TAIL = 1 << 20  # Codex session logs reach hundreds of MB; the newest limits sit at the end
CODEX_FILES = 20  # bounds the scan when recent logs hold no limits event at all
AUTH_MAX = 1 << 16  # a Codex auth.json is a few KB
SPARK_POINTS = 120  # samples sent per window: a sidebar sparkline's width, not a week of polls
USED_DAYS = 30  # how far back a Google model family's use keeps it shown: the usage view's range
PACE_BASIS = 0.2  # of a window: early on, a pace is the use so far over at least this long


def canonical(config: str) -> str:
    """One spelling per dir: ~ expanded and "..", "." and doubled slashes folded, so an
    alias can't list one login twice, or miss its profile (accounts.py). normpath keeps a
    leading "//" (POSIX leaves its meaning to the system); on Linux it is just "/"."""
    path = os.path.normpath(os.path.expanduser(config))
    return "/" + path.lstrip("/") if path.startswith("//") else path


def home(provider: str, env: dict) -> Path:
    """The config dir an agent with this environment reads: its override, else ~/.claude
    or ~/.codex under its HOME."""
    default = Path(env.get("HOME") or Path.home()) / f".{provider}"
    return Path(canonical(env.get(ENV[provider]) or str(default)))


def _iter_agents(pid: str, tool: str):
    for p in tmux.processes(pid):
        if tmux.proc_read(p, "comm").strip() == tool or tmux.program(p) == tool:
            yield p


def _agent(pid: str, tool: str) -> str:
    """The tool's own process under the pane, by name or the script bun/node runs, else the
    pane's (an inline `VAR=… tool` sets VAR only in the tool's process)."""
    return next(_iter_agents(pid, tool), pid)


def personal_agy(pid: str) -> bool:
    """Whether agy runs under this pane now on its personal login, not gcloud ADC: what a
    restart on the ADC launcher would replace (server.new_window)."""
    agy = _held(pid, "agy")
    return bool(agy) and not google_quota.adc("antigravity", _environ(agy, ("AGY_ADC_AUTH",)))


def _foreground(pid: str) -> bool:
    """Whether the process's group holds its terminal: not a job suspended behind another."""
    stat = tmux.proc_stat(pid)  # state ppid pgrp ... tpgid
    return len(stat) > 5 and stat[2] == stat[5]


def _held(pid: str, tool: str) -> str | None:
    """The tool's own process under the pane that holds its terminal: a client suspended
    behind another shows no notice, and a shell the agent exited to has no account."""
    tty = tmux.proc_stat(pid)[4:5]  # its controlling terminal: the pane's, not another
    return next((p for p in _iter_agents(pid, tool)
                 if _foreground(p) and tmux.proc_stat(p)[4:5] == tty), None)


def _read(path: Path, parse) -> dict | None:
    """The settings file parsed, {} if missing, or None if it cannot be known: unreadable,
    malformed, over SETTINGS_MAX, or not a plain file. Opened without blocking, and checked
    once open: reading a FIFO would stall every account's poll."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = os.read(fd, SETTINGS_MAX + 1)
        data = parse(raw.decode()) if len(raw) <= SETTINGS_MAX else None
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) or data is None else {}


def _elsewhere(tool: str, agent: str, environ: str, config: Path) -> bool:
    """Whether the agent signs in by a name in ELSEWHERE: set in its environment or its
    settings. Claude's: managed, the user's (in its config dir) and the project's (under
    its cwd), their env block and apiKeyHelper. Codex's: a model_provider other than
    openai, or any *_base_url, in its config.toml or a project's (in its cwd or above),
    any profile's included. A value is only compared with OFF, never kept. Settings that
    cannot be known (passed at launch, a Codex profile, folder, remote server or cloud
    task, unreadable), and an unknown cwd, are not known clear."""
    pairs = [v.partition("=")[::2] for v in environ.split("\0") if v]
    argv = tmux.proc_read(agent, "cmdline").split("\0")
    try:
        cwd = Path(os.readlink(f"/proc/{agent}/cwd"))
    except OSError:
        return True
    if tool == "codex":
        if any(a.partition("=")[0] in ("--oss", "--profile", "--config", "--remote", "--cloud",
                                       "cloud", "--cd")
               or a.startswith(("-c", "-p", "-C")) for a in argv):  # a profile: its own file
            return True
        # Its home's config, and a project's in the cwd or any folder above it.
        for conf in map(partial(_read, parse=tomllib.loads), (
                config / "config.toml", *(d / ".codex/config.toml" for d in (cwd, *cwd.parents)))):
            profiles = conf and conf.get("profiles", {})
            if not isinstance(profiles, dict):
                return True
            for t in (t for t in (conf, *profiles.values()) if isinstance(t, dict)):
                other = t.get("model_provider", "openai") != "openai"
                pairs += [("model_provider", "on" if other else ""),
                          *(("base_url", v) for k, v in t.items() if k.endswith("_base_url"))]
    else:
        paths = [MANAGED / "managed-settings.json",
                 *sorted((MANAGED / "managed-settings.d").glob("*.json")),
                 config / "settings.json", cwd / ".claude/settings.json",
                 cwd / ".claude/settings.local.json"]
        if any(a.partition("=")[0] == "--settings" for a in argv):
            return True
        for s in map(partial(_read, parse=json.loads), paths):
            if s is None:
                return True
            env = s.get("env") if isinstance(s.get("env"), dict) else {}
            pairs += [*env.items(), ("apiKeyHelper", s.get("apiKeyHelper") or "")]
    return any(k in ELSEWHERE[tool] and str(v).strip().lower() not in OFF for k, v in pairs)


def _environ(pid: str, keys: tuple[str, ...]) -> dict:
    """Just these variables of the process; every other one is dropped unread."""
    pairs = (v.partition("=") for v in tmux.proc_read(pid, "environ").split("\0"))
    return {k: v for k, _, v in pairs if k in keys}


def pane_env(pid: str, tool: str) -> dict:
    """HOME and the tool's config override, from the agent process under the pane."""
    return _environ(_agent(pid, tool), ("HOME", ENV[tool]))


def google_envs(panes: list[dict], birth) -> list[tuple[str, dict, str]]:
    """(tool, the variables picking its login, pane id) for each live agy or Gemini CLI pane.
    An agy pane's account is its dir (antigravity.py), under the flag's name."""
    out = []
    for p in panes:
        if (tool := p.get("tool")) in GOOGLE_ENV and (pid := birth(p["pane_id"])):
            agent = _agent(pid, GOOGLE_ENV[tool][0])
            env = _environ(agent, GOOGLE_ENV[tool][1])
            if tool == "antigravity":
                with suppress(expunge.Refused):  # a relative dir, and its cwd gone
                    env[antigravity.FLAG] = canonical(str(expunge.config_dir(int(agent), tool)))
            out.append((tool, env, p["pane_id"]))
    return out


def omp_launch(pid: str) -> tuple[list[str], tuple]:
    """How the pane's omp runs, to run it the same way: its executable, then up to the omp
    script a wrapper or bun runs, from the pane's cwd ([] if none is found); and whose
    logins it holds, as (variable, value) pairs: its HOME, and its profile (--profile,
    else OMP_PROFILE, else omp's default). The daemon's PATH need not hold omp (bun
    installs it in ~/.bun/bin), and omp keeps each profile's logins in its own store
    under HOME, not in a Claude dir."""
    agent = _agent(pid, "omp")
    argv = tmux.proc_read(agent, "cmdline").split("\0")
    at = next((i for i, a in enumerate(argv) if os.path.basename(a) == "omp"), None)
    try:  # at 0 omp is the executable itself; else the script, which may be relative
        exe = os.readlink(f"/proc/{agent}/exe")  # replaced since it started: the link runs it
        exe = exe if os.path.exists(exe) else f"/proc/{agent}/exe"
        launch = [exe, *argv[1:at], os.path.join(
            os.readlink(f"/proc/{agent}/cwd"), argv[at])][:at + 1] if at is not None else []
    except OSError:  # gone, or not ours
        launch = []
    env = _environ(agent, ("HOME", "OMP_PROFILE"))
    if flag := re.search(r"\0--profile[=\0]([^\0]*)", "\0" + "\0".join(argv)):
        env["OMP_PROFILE"] = flag[1]
    return launch, tuple(sorted(env.items()))


def read_omp(launch: list[str], who: tuple) -> set[str] | None:
    """The Anthropic account ids these logins hold, from omp's own usage report (omp reads
    its credentials; tmux-rc never does). None when the read fails."""
    env = {k: v for k, v in os.environ.items() if k != "OMP_PROFILE"}
    try:
        out = subprocess.run([*launch, *OMP], capture_output=True, text=True, timeout=20,
                             env={**env, **dict(who)}, check=True).stdout
        return {r["metadata"]["accountId"] for r in json.loads(out)["reports"]
                if r.get("provider") == "anthropic" and (r.get("metadata") or {}).get("accountId")}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        logger.info("omp usage unreadable: %s", type(e).__name__)
        return None


_omp: dict[tuple, tuple[float, set[str]]] = {}  # omp_launch's who -> (read at, account ids)


def omp_accounts(launch: list[str], who: tuple, fresh: bool = False) -> set[str]:
    """These logins' Anthropic accounts as last read; `fresh` rereads them once a POLL is
    past (PlanUsage's thread only: a request must not wait on omp). A failed read keeps
    the last answer."""
    read_at, ids = _omp.get(who, (0.0, set()))
    if fresh and launch and time.time() - read_at >= POLL:
        _omp[who] = (time.time(), ids)  # a slow or failing omp is asked once a POLL
        if (got := read_omp(launch, who)) is not None:
            _omp[who] = (time.time(), ids := got)
    return ids


def pane_envs(panes: list[dict], birth, claude_dirs=(), fresh=False) -> list[tuple[str, dict, str]]:
    """(tool, pane_env, pane id) for each live Claude or Codex pane. An omp pane counts as
    a Claude pane on each of `claude_dirs` signed in to an account its profile holds: omp
    may rotate between them, and which one a pane is on now is not exposed."""
    out = []
    for p in panes:
        tool, pane_id = p.get("tool"), p["pane_id"]
        if tool in ENV and (pid := birth(pane_id)):
            out.append((tool, pane_env(pid, tool), pane_id))
        elif tool == "omp" and claude_dirs and (pid := birth(pane_id)):
            ids = omp_accounts(*omp_launch(pid), fresh)
            out += [("claude", env_for("claude", d), pane_id) for d in claude_dirs
                    if oauth_account(d, env_for("claude", d)).get("accountUuid") in ids]
    return out


def codex_samples(event: dict) -> list[dict]:
    """The windows in one Codex token_count event. Which slot holds which window varies
    by plan (a weekly-only plan reports it as primary), so window_minutes names it."""
    limits = (event.get("payload") or {}).get("rate_limits")
    if not isinstance(limits, dict) or limits.get("limit_id", "codex") != "codex":
        return []
    t = _epoch(event["timestamp"])
    out = []
    for slot in ("primary", "secondary"):
        w = limits.get(slot)
        if not w or not w.get("window_minutes"):
            continue
        resets = w.get("resets_at") or (t + w["resets_in_seconds"] if "resets_in_seconds" in w
                                        else None)
        seconds = w["window_minutes"] * 60
        out.append({"window": window_name(seconds), "seconds": seconds, "t": t,
                    "pct": float(w["used_percent"]), "resets_at": resets})
    return out


def _last_limits(path: Path) -> list[dict]:
    """The last token_count event in this log's tail that carries limits."""
    with path.open("rb") as f:
        f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL))
        lines = f.read().splitlines()
    for line in reversed(lines):
        if b'"rate_limits"' in line:
            try:
                if samples := codex_samples(json.loads(line)):
                    return samples
            except (ValueError, KeyError, TypeError):
                continue
    return []


def _session_login(path: Path) -> str | None:
    """The login a Codex session ran on, named in its first line (session_meta) the way
    codex_login names a dir's; None in logs of a Codex too old to write it."""
    with suppress(OSError, ValueError, AttributeError, RecursionError), path.open("rb") as f:
        meta = json.loads(f.readline(TAIL)).get("payload") or {}
        return _login_key(meta.get("creator_user_id"), meta.get("creator_account_id"))
    return None


def others_since(codex_home: Path, login: str, since: float) -> bool:
    """Whether a session of another login logged under this home since then."""
    return any(_session_login(f) not in (None, login)
               for f in (codex_home / "sessions").glob("*/*/*/*.jsonl")
               if f.stat().st_mtime >= since)


def read_codex(codex_home: Path, login: str | None = None, since: float = 0) -> list[dict]:
    """The latest limits Codex logged under this home for this login. A session names the
    login it ran on, so one still running on the home's previous login after a sign-in is
    not counted; one too old to name it counts if logged since `since` (when the home's
    login was written). Concurrent sessions each write their own log, so the newest event
    wins, not the newest-touched file; a log last written before that event cannot hold a
    newer one, which ends the scan."""
    # Every log is stat'ed (a long session keeps writing a file in an old date dir), but
    # only the newest are kept: ~1ms for a few hundred logs. Another login's logs cost a
    # first line each, not a tail, so up to 3 * CODEX_FILES of them crowd none of this
    # login's out (past that, its saved reading shows).
    files = heapq.nlargest(4 * CODEX_FILES, (codex_home / "sessions").glob("*/*/*/*.jsonl"),
                           key=lambda f: f.stat().st_mtime)
    best: list[dict] = []
    tails = 0
    for path in files:
        if best and path.stat().st_mtime < best[0]["t"]:
            break
        if (ran_on := _session_login(path) if login else None) not in (None, login):
            continue
        if (tails := tails + 1) > CODEX_FILES:
            break
        samples = [x for x in _last_limits(path) if ran_on == login or (
            ran_on is None and x["t"] >= since)]
        if samples and (not best or samples[0]["t"] > best[0]["t"]):
            best = samples
    return best


def claude_samples(data: dict, now: float) -> list[dict]:
    """The OAuth usage response's windows. A null window is one not yet opened: 0%. A
    per-model weekly limit ("7d Fable") is only in `limits`, as a weekly_scoped entry
    naming its model; the seven_day_<model> keys beside it stay null on current plans."""
    windows = []
    for key, (name, seconds) in CLAUDE_WINDOWS.items():
        if key not in data:  # a changed shape reads unavailable, never as 0%
            raise KeyError(key)
        w = data[key] or {}
        windows.append((name, seconds, w.get("utilization"), w.get("resets_at")))
    for limit in data.get("limits") or []:
        model = ((limit.get("scope") or {}).get("model") or {}).get("display_name")
        if limit.get("kind") == "weekly_scoped" and model:
            windows.append((f"7d {model}", 7 * 86400, limit.get("percent"), limit.get("resets_at")))
    return [{"window": name, "seconds": seconds, "t": now, "pct": float(pct or 0),
             "resets_at": resets and _epoch(resets)} for name, seconds, pct, resets in windows]


def env_for(provider: str, config: Path) -> dict:
    """The environment that points the agent at this config dir: none for the provider's
    default (~/.claude keeps its .claude.json beside it, not in it), else the override."""
    return {} if config == Path.home() / f".{provider}" else {ENV[provider]: str(config)}


def oauth_account(config: Path, env: dict) -> dict:
    """The non-secret identity Claude Code keeps beside its credentials: .claude.json
    inside an overridden config dir, else next to the default one. {} when signed out."""
    meta = config / ".claude.json" if env.get(ENV["claude"]) else config.parent / ".claude.json"
    try:
        account = json.loads(meta.read_text()).get("oauthAccount")
    except (OSError, ValueError, AttributeError):
        return {}
    return account if isinstance(account, dict) else {}


def _login_key(user, account) -> str | None:
    """A Codex login as a digest of its user and workspace ids. Both, like Claude's person
    plus organisation: a workspace is shared by a team, and one person in two workspaces is
    two plans. No email: the user id names the person and outlives an email change."""
    if all(isinstance(x, str) and x for x in (user, account)):
        return hashlib.sha256(f"codex:{user}:{account}".encode()).hexdigest()
    return None


def codex_login(config: Path) -> tuple[str | None, float]:
    """The Codex login in this dir (_login_key) and when its auth.json was written; (None,
    0) for an API key, a keyring login or anything unreadable. auth.json holds the tokens,
    so this decodes the id_token's claims (unverified: they only name the login) for the
    two ids and keeps only their digest. The write time bounds the login from below: a
    sign-in rewrites the file (so does a token refresh, which only makes it later)."""
    auth = config / "auth.json"
    with suppress(OSError, ValueError, AttributeError, TypeError, LookupError, RecursionError):
        # One open for the checks and the read: Codex writes a small regular file, and a
        # pipe or a file swapped in between must neither block nor be read whole.
        # (open() closes the descriptor itself if it is a directory.)
        with open(auth, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > AUTH_MAX:
                return None, 0.0
            tokens = json.loads(f.read(AUTH_MAX)).get("tokens") or {}
        payload = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        login = claims.get("https://api.openai.com/auth") or {}
        user = login.get("chatgpt_user_id") or login.get("user_id") or claims.get("sub")
        if key := _login_key(user, tokens.get("account_id") or login.get("chatgpt_account_id")):
            return key, st.st_mtime
    return None, 0.0


def token(config: Path, now: float) -> str:
    """The OAuth token of this config dir, read in-process only. An expired one raises rather
    than refreshing: Claude Code owns that file."""
    oauth = json.loads((config / ".credentials.json").read_text())["claudeAiOauth"]
    if oauth.get("expiresAt", 0) / 1000 <= now:
        raise PermissionError("token expired")
    return oauth["accessToken"]


def fetch_claude(config: Path, now: float) -> list[dict]:
    """GET the usage endpoint with this config dir's OAuth token."""
    request = urllib.request.Request(USAGE_URL, headers={
        "Authorization": f"Bearer {token(config, now)}", "anthropic-beta": "oauth-2025-04-20"})

    def get() -> list[dict]:
        with OPENER.open(request, timeout=10) as response:
            return claude_samples(json.load(response), now)
    try:
        return get()
    except urllib.error.HTTPError:  # a status is an answer: a 401 won't fix itself in 2s
        raise
    except (urllib.error.URLError, TimeoutError):  # a network blip: one retry
        time.sleep(2)
        return get()


def project(samples: list[tuple[float, float]], resets_at: float, seconds: int,
            now: float) -> dict:
    """Where the window ends at the current pace: a least-squares slope over this window's
    samples, anchored at 0% when it opened, extended from now to the reset. The latest
    value holds until now (no new Codex event means no new use), so a quiet spell slows
    the pace instead of leaving a forecast in the past. Until PACE_BASIS of the window has
    passed, the pace is at most the use so far spread over that much: 3% in the first hour
    of a week is no evidence of 70% a day. `limit_at` is when that line crosses 100%, if
    before the reset."""
    start = resets_at - seconds
    points = [(start, 0.0), *((t, p) for t, p in samples if t >= start)]
    if now > points[-1][0]:
        points.append((now, points[-1][1]))
    n = len(points)
    mt, mp = sum(t for t, _ in points) / n, sum(p for _, p in points) / n
    var = sum((t - mt) ** 2 for t, _ in points)
    slope = max(0.0, sum((t - mt) * (p - mp) for t, p in points) / var) if var else 0.0
    t, p = points[-1]
    if t - start < PACE_BASIS * seconds:
        slope = min(slope, p / (PACE_BASIS * seconds))
    projected = p + slope * (resets_at - t)
    return {"projected": round(projected, 1),
            "limit_at": t + (100 - p) / slope if projected > 100 and p < 100 else None}


def thin(samples: list[tuple]) -> list[list[float]]:
    """At most SPARK_POINTS of these (t, pct) samples, newest kept, in ms."""
    step = max(1, -(-len(samples) // SPARK_POINTS))
    return [[t * 1000, p] for t, p in samples[::-1][::step][::-1]]


def ended(name: str, seconds: int, rows: list[tuple], now: float) -> list[dict]:
    """The windows these (t, pct, resets_at) samples show ending by now, oldest first,
    shaped like a current window: its final %, its trend, and when it reached 100%
    (`limit_at`). A window is told by its reset; consecutive ones are at least 5h apart, so
    a reset an hour or less from the last is the same window read again, and its latest
    read stands for it."""
    windows: list[list] = []
    for t, pct, resets in rows:
        if resets is None:  # not yet opened
            continue
        if not windows or resets > windows[-1][0] + 3600:
            windows.append([resets, []])
        windows[-1][0] = resets
        windows[-1][1].append((t, pct))
    return [{"window": name, "pct": max(p for _, p in samples), "resets_at": resets * 1000,
             "start": (resets - seconds) * 1000, "samples": thin(samples),
             "limit_at": next((t * 1000 for t, p in samples if p >= 100), None)}
            for resets, samples in windows if resets <= now]


def by_family(entry: dict, used) -> list[dict]:
    """A Google login's report, one row per model family: its pools are stored as windows
    named "5h Gemini" (google_quota), but each is a series of its own on the plain "5h"
    window, beside Claude's and Codex's, so the family names the row, not the window. A
    family nobody has used (its window not started, and `used(window name)` false: no
    reading above 0% in USED_DAYS) is left out: agy offers every family it serves, and a
    Claude pool at 0% beside the Gemini one in use is noise."""
    rows: dict[str, list[dict]] = {}
    for window in entry["windows"]:
        if window["resets_at"] is None and not used(window["window"]):
            continue
        span, _, fam = window["window"].partition(" ")
        w = {**window, "window": span}
        if "past" in w:
            w["past"] = [{**p, "window": span} for p in w["past"]]
        rows.setdefault(fam, []).append(w)
    rows_out = [{**entry, "family": fam, "windows": ws} for fam, ws in rows.items()]
    return rows_out or ([entry] if entry["error"] else [])


class PlanUsage:
    """Discovers accounts from the panes, samples them into History, reports for the UI."""

    def __init__(self, history, fetch=fetch_claude, read=read_codex, profiles=None, google=None):
        self.history, self.fetch, self.read, self.google = history, fetch, read, google
        # The config dirs worth metering with no pane on them: the daemon passes the listed
        # accounts; alone, each provider's default dir.
        self.profiles = profiles or (lambda: [(t, Path.home() / f".{t}") for t in ENV])
        self.accounts: dict[tuple[str, str], dict] = {}
        self._fetched: dict[str, float] = {}
        self._errors: dict[tuple[str, str], str | None] = {}
        self._unsaved: set[tuple[str, str]] = set()  # fetched, but the write failed
        # Odd while poll() fetches, publishes accounts and writes their samples: lifted()
        # reads neither then, nor across a change, so neither a cleared error nor a fresh
        # reading meets the samples it replaces, and readers never wait.
        self._writes = 0
        self._adopted: set[tuple[Path, str]] = set()

    def discover(self, panes: list[dict], birth) -> dict[tuple[str, str], dict]:
        """Every account a live agent pane uses, plus the known profiles' (accounts.py)."""
        found: dict[tuple[str, str], dict] = {}
        listed = self.profiles()
        # Once per pane: a pane id reborn mid-discovery must not read one process's env and
        # record the next one's birth as the pane it was read from.
        # So with its agent, named before its env is read: a client started in the same shell
        # since, on another account, is then never taken for the one read (lifted).
        tools = {p["pane_id"]: p.get("tool") for p in panes}
        seen: dict[str, tuple] = {}  # pane id -> (birth, the agent's program, its process)
        def born(pane_id: str) -> str | None:
            if pane_id not in seen:
                pid, tool = birth(pane_id), tools.get(pane_id)
                seen[pane_id] = pid, tool, pid and tool and _held(pid, tool)
            return seen[pane_id][0]
        sources = [(t, env_for(t, d), None) for t, d in listed if t in ENV] + pane_envs(
            panes, born, [d for t, d in listed if t == "claude"], fresh=True)
        for tool, env, pane_id in sources:
            config = home(tool, env)
            if tool == "codex":  # keyed by its login, like Claude: a dir can change hands
                # (a keyring login has no readable id: its dir stands in). A home that has
                # logged nothing yet reads "no data yet".
                ident = config.is_dir() and {"key": codex_login(config)[0] or str(config)}
            else:
                meta = oauth_account(config, env)
                ident = meta.get("accountUuid") and {"key": meta["accountUuid"]}
            if ident:
                account = found.setdefault((tool, ident["key"]), {**ident, "homes": [],
                                                                  "panes": [], "sole": {}})
                # One user in two organizations reads one meter here: lifted() trusts neither.
                account.setdefault("orgs", set()).add(
                    tool == "claude" and str(meta.get("organizationUuid")))  # any shape
                account["homes"] += [config] if config not in account["homes"] else []
                account["panes"] += [pane_id] if pane_id not in (None, *account["panes"]) else []
                # omp may rotate among its profile's logins, as cached: never surely one.
                # Else surely this login if it was read from the agent holding the terminal:
                # not another client's, nor an unreadable env (another user's) read as none,
                # and signed in by that login, not by a name in ELSEWHERE.
                agent = pane_id and tools.get(pane_id) != "omp" and seen[pane_id][2]
                environ = (agent and tmux.proc_read(agent, "environ")) or ""
                if environ and not _elsewhere(tool, agent, environ, config) and env == _environ(
                        agent, ("HOME", ENV[tool])):
                    account["sole"][pane_id] = seen[pane_id]
        if self.google:  # off unless the daemon passes it: a test must not read the keyring
            found |= self.google.accounts(google_envs(panes, birth),
                                          [d for t, d in listed if t == "antigravity"])
        return found

    def _read_codex(self, key: str, homes: list[Path]) -> list[dict]:
        """The newest reading among the homes on this login (read_codex). A home that fails
        to read is skipped while another answers with a reading as new as the one shown.
        Once per home and login, the readings it saved under its own key (meters were once
        keyed by home) since its login was written are copied to the login's, so its chart
        carries on, unless another login's session logged there since, whose readings no
        row tells apart; the rows stay, for a rollback."""
        reads, failed = [], None
        for config in homes:
            try:
                login, since = codex_login(config)
                if (login or str(config)) != key:  # signed in again since discover()
                    continue
                samples = self.read(config, login, since)
                if codex_login(config) != (login, since):  # ... or while it was read
                    continue
                reads.append(samples)
                if self.history and login and (config, key) not in self._adopted:
                    if not others_since(config, login, since):
                        self.history.copy_usage("codex", str(config), key, since)
                    self._adopted.add((config, key))
            except Exception as e:  # noqa: BLE001 - raised below if no home answers
                failed = e
        best = max(reads, key=lambda r: max((x["t"] for x in r), default=0), default=[])
        shown = self.history.latest_usage("codex", key) if self.history else []
        if failed and max((x["t"] for x in best), default=0) < max((r[2] for r in shown),
                                                                   default=1):
            raise failed
        return best

    def _fetch_any(self, homes: list[Path], now: float) -> list[dict]:
        """One account can be logged in under several config dirs, and one dir's token may
        be stale while another's works: the first that answers wins."""
        for config in homes[:-1]:
            with suppress(Exception):
                return self.fetch(config, now)
        return self.fetch(homes[-1], now)

    def poll(self, panes: list[dict], birth, now: float | None = None) -> None:
        self._writes += 1  # odd from the first fetch: its readings are pending (lifted)
        try:
            self._poll(panes, birth, now)
        finally:
            self._writes += 1

    def _poll(self, panes: list[dict], birth, now: float | None) -> None:
        now = time.time() if now is None else now
        with tmux.proc_pass():
            accounts = self.discover(panes, birth)
        rows = []
        for (tool, key), account in accounts.items():
            # The last fetch's verdict outlives the account's absence from one poll.
            account["error"] = self._errors.get((tool, key))
            try:
                if tool == "codex":
                    samples, account["error"] = self._read_codex(key, account["homes"]), None
                elif tool not in ENV:  # a Google login: at most every CLAUDE_TTL too
                    samples = []
                    if now - self._fetched.get(f"{tool} {key}", 0) >= CLAUDE_TTL:
                        self._fetched[f"{tool} {key}"] = now
                        samples = self.google.fetch(tool, account, now, self._prior(tool, key, now))
                        account["error"] = None
                elif now - self._fetched.get(key, 0) >= CLAUDE_TTL:
                    self._fetched[key] = now
                    samples, account["error"] = self._fetch_any(account["homes"], now), None
                else:
                    samples = []
            except Exception as e:  # noqa: BLE001 - any failure reads as "unavailable"
                # The type only: an HTTP error's text could echo request details.
                logger.info("plan usage unavailable for a %s account: %s", tool, type(e).__name__)
                samples, account["error"] = [], "unavailable"
            self._errors[(tool, key)] = account["error"]
            rows += [(tool, key, s["window"], s["seconds"], s["t"], s["pct"], s["resets_at"])
                     for s in samples]
        self.accounts = accounts  # first: a failed write (logged by run()) loses only samples
        if rows and self.history:
            # Until its samples land, an account's published verdict is newer than
            # its stored readings, so lifted() must not read them.
            written = {(r[0], r[1]) for r in rows}
            self._unsaved |= written
            self.history.record_usage(rows)
            self._unsaved -= written

    def lifted(self, pane_id: str, birth: str | None, since: float, now: float) -> float | None:
        """When the limit a pane has read as quota-blocked since `since` reset, or None
        while its account's meter cannot show that. A pane's screen keeps its limit notice
        until the agent next works, so the model reads it blocked long after the reset.
        Lifted takes both: a window of the pane's one account read at 100% with its reset
        after the notice and now past, and every window of that account under its limit
        now, as the meter reads it. A pane that may be on several accounts (omp's)
        cannot tell which, and stays blocked, as does one whose id was
        reborn since discovery (`birth`), or whose agent holding the terminal is not still
        the process discovered (another client in its shell may be on another account). Google
        panes stay blocked: their meter groups models and projects, so a reset it shows
        need not be the limit the pane hit. The notice's own
        "resets 3pm" is not matched: it is free text, which code must not read (AGENTS.md, Parser).
        So a limit the meter has no window for stays blocked unless one of its windows hit
        and reset after the notice too."""
        if (writes := self._writes) % 2:  # a meter write under way: next tick
            return None
        on = [(k, a) for k, a in self.accounts.items() if pane_id in a["panes"]]
        if (len(on) != 1 or not self.history or not birth
                or on[0][0] in self._unsaved or len(on[0][1].get("orgs", ())) > 1):
            return None
        born, program, agent = on[0][1].get("sole", {}).get(pane_id) or (None, None, None)
        if born != birth or not agent:
            return None
        rows = self._readings(*on[0][0], on[0][1], now)
        if not rows or any(pct >= 100 and not (resets and resets <= now)  # still at it
                           for *_, pct, resets in rows):
            return None
        at = self.history.limit_reset(*on[0][0], since, now)
        return at if at and _held(birth, program) == agent and self._writes == writes else None

    def _readings(self, tool: str, key: str, account: dict, now: float) -> list[tuple]:
        """The latest reading, or none once a failed read leaves it older than STALE_OK:
        older numbers would mislead."""
        rows = self.history.latest_usage(tool, key) if self.history else []
        stale = account["error"] and now - max((r[2] for r in rows), default=0) > STALE_OK
        return [] if stale else rows

    def _used(self, tool: str, key: str, now: float, name: str) -> bool:
        """Whether this window's family read above 0% lately, under any window length: a
        pool read as 7d that refills is read as 5h next (google_quota.span)."""
        fam = name.split(" ", 1)[-1]
        return bool(self.history) and any(
            self.history.used_since(tool, key, f"{google_quota.window_name(s)} {fam}",
                                    now - USED_DAYS * 86400) for s in google_quota.SPANS)

    def _prior(self, tool: str, key: str, now: float) -> dict:
        """The length each window still open was read as (google_quota.span)."""
        rows = self.history.latest_usage(tool, key) if self.history else []
        return {name: seconds for name, seconds, _, _, resets in rows if resets and resets > now}

    async def run(self, watcher) -> None:
        while True:
            try:
                await asyncio.to_thread(self.poll, list(watcher.states), watcher.pane_birth)
            except Exception:  # one bad poll must not end sampling
                logger.warning("plan usage poll failed", exc_info=True)
            await asyncio.sleep(POLL)

    def _window(self, tool: str, key: str, row: tuple, now: float, past: float) -> dict:
        """One window for the UI, in ms: its latest %, its trend thinned to SPARK_POINTS,
        and the projection over every sample; with `past` (days), the windows that ended
        in that time too, for the usage view's sawtooth."""
        name, seconds, observed, pct, resets = row
        out = {"window": name}
        if past:  # from a window's length earlier, so the oldest tooth starts at its start
            since = now - past * 86400
            recent = self.history.usage_between(tool, key, name, since - seconds, now)
            out["past"] = [w for w in ended(name, seconds, recent, now)
                           if w["resets_at"] >= since * 1000]
        if resets is None or resets <= now:  # the window reset since: nothing used yet
            return {**out, "pct": 0.0, "resets_at": None, "samples": []}
        # Up to the row's own observation: a poll landing in between can't skew the trend.
        samples = [(t, p) for t, p, _ in
                   self.history.usage_between(tool, key, name, resets - seconds, observed)]
        trend = project(samples, resets, seconds, now)
        return {**out, "pct": pct, "resets_at": resets * 1000,
                "start": (resets - seconds) * 1000, "samples": thin(samples),
                "projected": trend["projected"],
                "limit_at": trend["limit_at"] and trend["limit_at"] * 1000,
                # When it reached 100%, from every sample: the thinned trend can miss it by hours.
                "hit_at": next((t * 1000 for t, p in samples if p >= 100), None)}

    def report(self, now: float | None = None, past: float = 0) -> list[dict]:
        now = time.time() if now is None else now
        accounts = self.accounts  # one snapshot: poll() swaps it from a worker thread
        out = []
        for (tool, key), account in accounts.items():
            # A failed read keeps showing the last reading while it is recent (_readings),
            # marked with its age. No History: none to show.
            rows = self._readings(tool, key, account, now)
            newest = max((r[2] for r in rows), default=0)
            error = None if rows else account["error"] or (
                "no data yet" if self.history else "unavailable")  # not "no limits": unknown
            # Named by the UI, from the profile its dirs belong to (accounts.py).
            entry = {"provider": tool, "dirs": [str(h) for h in account.get("homes", [])],
                     # A Google login's email: no profile names it (google_quota).
                     **({"name": account["name"]} if account.get("name") else {}),
                     "panes": account["panes"], "error": error,
                     "as_of": newest * 1000 if rows and account["error"] else None,
                     "windows": [self._window(tool, key, row, now, past) for row in rows]}
            out += [entry] if tool in ENV else by_family(entry, partial(self._used, tool, key, now))
        return sorted(out, key=lambda a: (a["provider"], a["dirs"], a.get("family", "")))
