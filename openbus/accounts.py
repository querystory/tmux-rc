"""Agent accounts: one per provider config dir (CLAUDE_CONFIG_DIR, CODEX_HOME, or agy's
--gemini_dir: antigravity.py).

A profile is a provider plus a config dir. They are found in ~/.claude, ~/.claude-*,
~/.codex*, ~/.gemini*, the dirs live panes use, and the ones added here, and named by the user's
label, else by the dir's non-secret account info (agy's: its login's email, read as its
meter reads it). The store keeps only labels, colours and forgotten dirs; nothing here
copies or links a login. See
docs/design/agent-accounts.md.
"""
from __future__ import annotations

import base64
import contextlib
import glob
import hashlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import agent_history, antigravity, google_quota, plan_usage, tmux
from .expunge import _FILES, Refused, Session, _registration, config_dir
from .plan_usage import ENV
from .plan_usage import canonical as _canonical

COLORS = 6  # web/m/style.css draws --acct-0 .. --acct-5
# What a new account may share with the provider's default dir, one symlink each, and
# whether the add flow ticks it: settings often carry work-only hooks, MCP servers or
# permissions. The login (.credentials.json, auth.json), .claude.json and the transcripts
# are never offered.
SHARED = {"claude": {"CLAUDE.md": True, "skills": True, "hooks": True, "statusline.sh": True,
                     "settings.json": False},
          "codex": {"AGENTS.md": True, "prompts": True, "config.toml": False}}
# The provider's own sign-in. Plain `codex login` redirects the browser to a callback on
# this machine's localhost, which a remote browser cannot reach: the sheet takes the address
# it landed on and replays it here (codex_callback). `--device-auth` avoids that, where the
# workspace allows device codes.
LOGIN = {"claude": ["claude"], "codex": ["codex", "login"],
         "antigravity": ["agy", "login", "--no-browser"]}  # a window of its own: not the sheet's
CODEX_CALLBACK_PORT = 1455  # where `codex login` waits for the browser's redirect
RESUME = {"claude": ["claude", "--resume"], "codex": ["codex", "resume"],
          "antigravity": ["agy", "--conversation"]}
PROVIDERS = tuple(RESUME)  # ENV's, and agy's, whose account is a flag (antigravity.py)
# What a session needs to resume on another account: of the files Expunge knows it by,
# Claude's transcript, its subagents' and tool results' folder and its /rewind snapshots;
# Codex's rollouts. The rest is per process or rebuilt when the agent starts.
MOVED = {"claude": _FILES["claude"][:3], "codex": _FILES["codex"][:4],
         "antigravity": _FILES["antigravity"]}
# Each provider's other config dirs in HOME, and what in one says it is the provider's.
MORE = {"claude": ".claude-*", "codex": ".codex?*", "antigravity": antigravity.MORE}
INSIDE = {"antigravity": antigravity.DATA}  # ~/.gemini is Gemini CLI's too
# The logs in a session's folders an agent may be appending to as it is copied: all of
# Claude's; of agy's (whose folder holds whatever the agent made), its transcript alone.
LOGS = {"antigravity": ".system_generated/logs/transcript.jsonl"}
SNAPSHOT_S = 10  # how long a move waits for a database another process has locked
# One store transaction at a time: the PlanUsage thread and the API's worker threads all
# read-modify-write it. Re-entrant, since add() and edit() look profiles up inside theirs.
_LOCK = threading.RLock()


def store_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "tmux-rc" / "accounts.json"


def load() -> dict:
    try:
        data = json.loads(store_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def default_dir(provider: str) -> Path:
    return antigravity.default() if provider == "antigravity" else Path.home() / f".{provider}"


def tilde(path: str) -> str:
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def identity(provider: str, config: Path, codex_says: bool = False) -> dict | None:
    """Who is signed in to this dir; None when nobody is. Claude's comes from non-secret
    files. Codex keeps no such file: it is signed in when its auth.json exists, else when
    `codex login status` said so (codex_says, asked by the caller), and its key is only a
    digest's input read from that auth.json (_codex_key). agy's is its login's email, from
    the same store its meter reads (google_quota)."""
    if provider == "antigravity":
        email = (google_quota.agy_login_at(config) or {}).get("email")
        return email and {"who": email, "plan": "", "_key": [email]}
    if provider == "codex":
        signed_in = (config / "auth.json").exists() or codex_says
        return {"who": "", "plan": "", "_key": _codex_key(config)} if signed_in else None
    account = plan_usage.oauth_account(config, plan_usage.env_for("claude", config))
    if not account.get("accountUuid"):
        return None
    # A personal plan's organisation is named for its owner's email: show just the email.
    email, org = account.get("emailAddress") or "", account.get("organizationName") or ""
    org = email if email and org in (f"{email}'s Organization", f"{email}'s Organisation") else org
    plan = (account.get("organizationType") or "").removeprefix("claude_").replace("_", " ")
    return {"who": org or account.get("displayName") or email, "plan": plan.title(),
            # Tell apart two people of one organisation: the display name, else the email's
            # local part; the full email only if those clash too (see _distinguish).
            "_more": [account.get("displayName") or email.split("@")[0], email],
            # The login itself: one person in one organisation, whatever either is called;
            # without the organisation's id, no key, since a name may be shared.
            "_key": account.get("organizationUuid") and [account["accountUuid"],
                                                          account["organizationUuid"]]}


_CODEX_KEYS: dict[Path, tuple[tuple[int, int], list[str] | None]] = {}  # auth.json -> (stamp, key)


def _codex_key(config: Path) -> list[str] | None:
    """The Codex login in this dir as ["codex", user, workspace], for the digest that names
    it to a hub (_profiles); None for an API key, a keyring login or anything unreadable.

    auth.json holds the tokens, so this reads it for these two ids alone and keeps nothing
    else: no token, no email, nothing logged. The id_token's claims are decoded unverified,
    since they only name the login (a forged file fools nobody but its own machine). Like
    Claude's person plus organisation, it takes both ids: the ChatGPT account id is the
    workspace, which a whole team shares, and one person in two workspaces is two plans.
    The email is left out: the user id already names the person, and stays when the email
    changes. Cached by the file's mtime and size, since the accounts are read on every poll."""
    auth = config / "auth.json"
    try:
        st = auth.stat()
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    if (seen := _CODEX_KEYS.get(auth)) and seen[0] == stamp:
        return seen[1]
    key = None
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError, LookupError):
        tokens = json.loads(auth.read_text()).get("tokens") or {}
        payload = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        login = claims.get("https://api.openai.com/auth") or {}
        user = login.get("chatgpt_user_id") or login.get("user_id") or claims.get("sub")
        account = tokens.get("account_id") or login.get("chatgpt_account_id")
        key = ["codex", user, account] if user and account else None
    _CODEX_KEYS[auth] = (stamp, key)
    return key


_CODEX_SEEN: dict[Path, tuple[float, bool]] = {}  # dir -> (when answered, the answer)
CODEX_FRESH = 3.0  # seconds a `codex login status` answer is kept


def _codex_logins(dirs: list[Path]) -> dict[Path, bool]:
    """Whether Codex itself says each dir is signed in. Its login may live in the OS keyring
    (cli_auth_credentials_store), where no file shows it; `codex login status` sees both.
    The stale ones are asked at once (up to 8, a bound on processes), so a pass waits about
    one timeout per 8 dirs. A pass's answers share one timestamp, from when the last came,
    so the next pass of the same report finds them all fresh, and the sheet's polling costs
    one probe per dir per interval however often the accounts are read."""
    stale = [d for d in dirs if time.monotonic() - _CODEX_SEEN.get(d, (-1e9, False))[0]
             >= CODEX_FRESH]
    with ThreadPoolExecutor(max_workers=min(max(len(stale), 1), 8)) as pool:
        seen = list(pool.map(_codex_status, stale))
    done = time.monotonic()
    _CODEX_SEEN.update({d: (done, s) for d, s in zip(stale, seen, strict=True)})
    return {d: _CODEX_SEEN[d][1] for d in dirs}


def _codex_status(config: Path) -> bool:
    # Only what a tmux session would get: none of the daemon's secrets. D-Bus stays: the
    # keyring login this probe exists to see is reached through it.
    env = {k: v for k, v in tmux.safe_env().items() if k != ENV["codex"]}
    env |= plan_usage.env_for("codex", config)
    path = tmux.server_path()  # None: tmux can't say; "" is an answer (an empty PATH)
    env["PATH"] = env.get("PATH", "") if path is None else path
    try:
        return subprocess.run(["codex", "login", "status"], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=3, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def codex_callback(url: str) -> str | None:
    """The path and query to replay here from the address a remote browser landed on after
    `codex login`, or None unless it is exactly that callback: http on localhost or
    127.0.0.1, Codex's port, /auth/callback, a printable query, no credentials or fragment.
    Nothing else may be requested, so this is no proxy."""
    try:
        u = urlsplit(url.strip())
        ok = (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")
              and u.port == CODEX_CALLBACK_PORT and u.path == "/auth/callback"
              and re.fullmatch(r"[\x21-\x7e]+", u.query) and "@" not in u.netloc
              and "#" not in url)
    except ValueError:  # a port that is no number
        return None
    return f"{u.path}?{u.query}" if ok else None


def sign_in_link(screen: str) -> dict:
    """The sign-in page a Codex login window shows (the last on screen, whole: tmux joins
    wrapped lines), and the one-time code the device flow shows beside it; "" for each it
    has not shown yet. A labelled terminal link reaches here as `[label](url)`
    (tmux._materialize_links): its target ends at the `)` that closes it, and a URL
    label ends at its `]`."""
    url = r"https://auth\.openai\.com/[^\s\x00-\x1f"
    urls = [a or b for a, b in re.findall(rf"\]\(({url}]+)\)(?!\S)|({url}\]]+)", screen)]
    code = re.findall(r"\b[A-Z0-9]{4}-[A-Z0-9]{4,5}\b", screen)
    return {"url": urls[-1] if urls else "", "code": code[-1] if code else ""}


def oauth_state(url: str) -> str:
    """The OAuth `state` an authorize link or a callback address carries ("" for none)."""
    return parse_qs(urlsplit(url).query).get("state", [""])[0]


def _get_local(path: str) -> tuple[int, str, str]:
    """GET a path from the `codex login` listening here: status, body start, Location."""
    conn = http.client.HTTPConnection("127.0.0.1", CODEX_CALLBACK_PORT, timeout=15)
    try:
        conn.request("GET", path)
        reply = conn.getresponse()
        text = reply.read(500).decode(errors="replace")
        return reply.status, text, reply.getheader("Location") or ""
    finally:
        conn.close()


def replay_codex_callback(path: str) -> tuple[int, str] | None:
    """GET a codex_callback path from the `codex login` listening on this machine, as the
    browser would have: its status and the start of its body, or None when nothing is
    listening. Codex answers a good code with a redirect to its own success page, and only
    exits once that page is loaded too, so a redirect to the same server (and only that) is
    followed once; any other host is left alone."""
    try:
        status, text, location = _get_local(path)
        u = urlsplit(location)
        same = (not u.netloc or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")
                                 and u.port == CODEX_CALLBACK_PORT))
        if 300 <= status < 400 and same and u.path.startswith("/") and not u.path.startswith("//"):
            page = _get_local(u.path + (f"?{u.query}" if u.query else ""))  # its failure is ours
            if page[0] >= 400:
                return page[:2]
        return status, text
    except (OSError, http.client.HTTPException):  # nothing there, or no HTTP spoken
        return None


def profiles(pane_dirs=()) -> list[dict]:
    """Every account tmux-rc lists: signed in or added here, and not forgotten. A dir seen
    for the first time gets the lowest colour no other has, kept in the store."""
    with _LOCK:
        return _profiles(pane_dirs)


def in_home() -> dict[str, str]:
    """Each provider's config dirs in HOME, the default and its siblings: dir -> provider."""
    return {str(d): t for t in PROVIDERS
            for d in [default_dir(t), *sorted(Path.home().glob(MORE[t]))]
            if (d / INSIDE.get(t, "")).is_dir()
            and ".pre-import-" not in d.name}  # not an import's backup


def codex_homes() -> list[str]:
    """Every Codex config dir known here, signed in or not: those in HOME and those added."""
    added = {config: entry.get("provider") for config, entry in load().items()}
    return [d for d, provider in (in_home() | added).items() if provider == "codex"]


def _profiles(pane_dirs) -> list[dict]:
    store, found = load(), in_home()
    for tool, config in pane_dirs:  # what runs there says the provider, not the dir's name
        found[_canonical(str(config))] = tool
    for config, entry in store.items():  # an added dir's provider was chosen, not guessed
        if entry.get("provider") in PROVIDERS:
            found[config] = entry["provider"]
    used, dirty, out = {e.get("color") for e in store.values()}, False, []
    ask = [Path(c) for c, t in found.items() if t == "codex" and not store.get(c, {}).get("hidden")
           and not (Path(c) / "auth.json").exists()]
    codex_says = _codex_logins(ask)
    for config, provider in found.items():
        entry = store.get(config, {})
        if entry.get("hidden"):  # before identity(): a forgotten dir costs no codex call
            continue
        ident = identity(provider, Path(config), codex_says.get(Path(config), False))
        if not (ident or config in store):
            continue
        if "color" not in entry:
            free = sorted(set(range(COLORS)) - used) or [len(used) % COLORS]
            entry = store[config] = {**entry, "provider": provider, "color": free[0]}
            used.add(free[0])
            dirty = True
        name = entry.get("label") or (ident or {}).get("who") or (
            provider.title() if Path(config) == default_dir(provider)
            else Path(config).name.lstrip("."))
        out.append({"dir": config, "tilde": tilde(config), "provider": provider, "name": name,
                    "label": entry.get("label"), "color": entry["color"], "panes": [],
                    "signed_in": bool(ident), "default": Path(config) == default_dir(provider),
                    **(ident or {"who": "", "plan": ""})})
    if dirty:
        _save(store)
    _distinguish([p for p in out if not p["label"]])
    for p in out:  # dirs signed in to one login (a stray /login): flag each, by dir
        p["same_as"] = [q["dir"] for q in out if q is not p and p.get("_key")
                        and q.get("_key") == p["_key"]]
    for p in out:  # the login's email, which the UI shows to tell each dir's login apart
        p["login"] = p.pop("_more", ["", ""])[1]
        # The login as another machine's daemon names it too, so a hub can tell one account
        # on two machines from two accounts (peers.merge_accounts); a digest, not the ids.
        key = p.pop("_key", None)
        p["identity"] = hashlib.sha256(":".join(key).encode()).hexdigest()[:16] if key else None
    return out


def _distinguish(unlabelled: list[dict]) -> None:
    """Unlabelled profiles that read the same ("QSI" twice) become "QSI · sam" and
    "QSI · alex", or carry the full email if those clash too. A label always wins."""
    for i in range(2):
        names = [p["name"] for p in unlabelled]
        for p in unlabelled:
            if names.count(p["name"]) > 1 and p.get("_more", ["", ""])[i]:
                p["name"] = f"{p['who']} · {p['_more'][i]}"


def find(config: str, provider: str | None = None) -> dict | None:
    """The listed profile for this config dir (and provider, if given), or None."""
    path = _canonical(config)
    return next((p for p in profiles() if p["dir"] == path
                 and provider in (None, p["provider"])), None)


def metered() -> list[tuple[str, Path]]:
    """The signed-in profiles' dirs, for PlanUsage to meter with or without a pane."""
    return [(p["provider"], Path(p["dir"])) for p in profiles() if p["signed_in"]]


def command(provider: str, config: str, cmd: str | list[str]) -> list[str]:
    """`cmd` on this account whatever the session's default: the provider's variable set
    to the dir, or unset for the default dir; agy's flag (antigravity.py). A string runs
    through sh, as tmux would."""
    other = None if Path(config) == default_dir(provider) else config
    if provider == "antigravity":
        return antigravity.command(other, cmd)
    return pinned(provider, other, cmd)


def pinned(provider: str, value: str | None, cmd: str | list[str]) -> list[str]:
    """`cmd` with the provider's variable set to `value`, or unset when that is empty."""
    var = ENV[provider]
    pin = [f"{var}={value}"] if value else ["-u", var]
    return ["env", *pin, *(cmd if isinstance(cmd, list) else ["sh", "-c", cmd])]


def resume_command(entry: dict, config: str | None = None) -> list[str]:
    """agent-history's resume argv for `entry`, on account `config`, else the one whose dir
    holds its transcript (agent_history.account_of): a session resumes only under the config
    dir it was written in, and a copy (Move) leaves the id in two."""
    argv = entry.get("resume_argv") or []
    provider = {run[0]: p for p, run in RESUME.items()}.get((argv or [""])[0])
    config = config or agent_history.account_of({"harness": provider, **entry})
    return command(provider, config, argv) if provider and config else argv


def session_defaults(sessions) -> dict[str, dict[str, str | None]]:
    """Each session's account per provider: the dir a new window there inherits from tmux,
    the session's environment over the global one; None when nothing sets it (unset, or
    removed with -r), so it falls back to the provider's default dir. Under "": a new
    session's, from the global environment alone. agy has no account default, but is
    "gcloud" where AGY_ADC_AUTH puts it on a project, which no account pick changes."""
    glob = tmux.show_env()
    out = {}
    for session in ["", *sessions]:
        env = {**glob, **(tmux.show_env(session) if session else {})}
        out[session] = {t: _canonical(v) if (v := env.get(ENV[t])) else None for t in ENV}
        out[session]["antigravity"] = "gcloud" if google_quota.adc("antigravity", env) else None
    return out


def report(states: list[dict], birth) -> dict:
    """GET /api/accounts: the profiles with the panes on each, and, once a provider has
    several (the only time the UI asks), each session's default account."""
    # A pane on another HOME's default dir is outside this user's accounts: it could be
    # neither read (its .claude.json sits beside that dir) nor launched on as one.
    mine = str(Path.home())
    claude = [d for t, d in metered() if t == "claude"]  # omp panes join these (plan_usage)
    panes = [(pane_id, tool, plan_usage.home(tool, env))
             for tool, env, pane_id in plan_usage.pane_envs(states, birth, claude)
             if env.get(ENV[tool]) or _canonical(env.get("HOME") or mine) == _canonical(mine)]
    panes += [(pane_id, tool, Path(env[antigravity.FLAG])) for tool, env, pane_id
              in plan_usage.google_envs(states, birth)
              if tool == "antigravity" and not google_quota.adc(tool, env)]  # bills a project
    listed = profiles([(tool, config) for _, tool, config in panes])
    by_dir = {p["dir"]: p for p in listed}
    for pane_id, _, config in panes:
        if profile := by_dir.get(_canonical(str(config))):
            profile["panes"].append(pane_id)
    several = any(sum(p["provider"] == t and p["signed_in"] for p in listed) > 1
                  for t in PROVIDERS)
    sessions = sorted({s["session"] for s in states if s.get("session")})
    return {"profiles": listed, "sessions": session_defaults(sessions) if several else {},
            "shared": SHARED}


def add(provider: str, config: str, label: str, link: list[str]) -> dict:
    """Create (mode 700) or reuse the dir, symlink the chosen shared files from the
    provider's default dir, and list it. Never deletes or overwrites anything."""
    with _LOCK:
        return _add(provider, config, label, link)


def _add(provider: str, config: str, label: str, link: list[str]) -> dict:
    path = Path(_canonical(config))
    if not path.is_absolute():
        raise ValueError("the config dir must be an absolute path")
    if (listed := find(str(path))) and listed["signed_in"]:  # a sign-in never finished: resumed
        raise FileExistsError(f"{tilde(str(path))} is already an account")
    if bad := set(link) - set(SHARED[provider]):
        raise ValueError(f"not shareable: {', '.join(sorted(bad))}")
    existed = path.exists()
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    linked = []
    for name in link:
        src, dst = default_dir(provider) / name, path / name
        if src.exists() and not (dst.exists() or dst.is_symlink()):
            dst.symlink_to(src)
            linked.append(name)
    store = load()
    entry = {k: v for k, v in store.get(str(path), {}).items() if k != "hidden"}
    store[str(path)] = {**entry, "provider": provider, "label": label.strip() or None}
    _save(store)
    return {"dir": str(path), "existed": existed, "linked": linked}


def edit(config: str, label: str | None = None, *, forget: bool = False) -> None:
    """Rename (the label only) or forget a profile. Forgetting only drops it from the
    list (and from sessions' defaults): the dir, its login and its transcripts stay on
    disk."""
    with _LOCK:
        _edit(config, label, forget=forget)


def _edit(config: str, label: str | None, *, forget: bool) -> None:
    profile = find(config)
    if profile is None:
        raise LookupError("unknown account")
    if forget and profile["default"]:
        raise ValueError("the default account can't be removed")
    store = load()
    entry = store.setdefault(profile["dir"], {"provider": profile["provider"]})
    if forget:
        entry["hidden"] = True
        # A session defaulting to it would keep starting panes there, unbadged once the
        # picker goes: such sessions fall back to the provider's default dir.
        try:
            sessions = {p.session for p in tmux.list_panes()}
        except subprocess.CalledProcessError:  # no tmux: no session defaults either
            sessions = set()
        for session, chosen in session_defaults(sessions).items():  # "": the global env
            if chosen.get(profile["provider"]) == profile["dir"]:
                with contextlib.suppress(subprocess.CalledProcessError):  # gone meanwhile
                    tmux.set_env(ENV[profile["provider"]], None, session=session or None)
    if label is not None:
        entry["label"] = label.strip() or None
    _save(store)


def set_default(session: str, profile: dict) -> None:
    """Make this profile the session's default: `tmux set-environment`, as by hand, so
    every window created there afterwards (prefix c included) starts on it."""
    tmux.set_env(ENV[profile["provider"]], None if profile["default"] else profile["dir"],
                 session=session)


def files(s: Session, root: Path) -> list[Path]:
    """The session's files (MOVED) under one account's dir."""
    return paths(s.harness, s.session_id, root)


def paths(harness: str, session_id: str, root: Path) -> list[Path]:
    return [p for g in MOVED[harness] for p in root.glob(g.format(id=glob.escape(session_id)))]


def holds(harness: str, session_id: str, config: str) -> bool:
    """Whether this account's dir holds a resumable copy of the session."""
    return resumable(paths(harness, session_id, Path(config)))


def holders(harness: str, session_id: str) -> list[dict]:
    """The listed profiles whose dir holds a resumable copy of this session."""
    return [p for p in profiles() if p["provider"] == harness
            and holds(harness, session_id, p["dir"])]


def _tree(paths: list[Path]):
    """Each path and everything under it."""
    for p in paths:
        yield p
        yield from p.rglob("*")


def _has_record(log: Path) -> bool:
    """Whether the log holds one whole line yet, read a chunk at a time until it does. One
    that can't be read (gone meanwhile, say) has none."""
    try:
        with log.open("rb") as f:
            return any(b"\n" in chunk for chunk in iter(lambda: f.read(1 << 16), b""))
    except OSError:
        return False


def resumable(paths: list[Path]) -> bool:
    """Whether a session's files (from files()) include its transcript with at least one
    whole record in it, which a resume needs: agy's is its SQLite file."""
    return any(p.is_file() and (_has_record(p) if p.suffix == ".jsonl" else p.suffix == ".db"
                                and p.stat().st_size > 0) for p in paths)


def confined(paths: list[Path], target: Path) -> list[Path]:
    """`paths`, refused if any, or anything under one, resolves out of the account's dir: a
    symlinked projects/ (say) would carry a write, a delete or a resume to another
    account's files."""
    dst = target.resolve()
    if any(not p.resolve().is_relative_to(dst) for p in _tree(paths)):
        raise ValueError("a path in that account's dir links outside it")
    return paths


def copied_at(s: Session, target: Path) -> float | None:
    """When the account's copy of the session was made (its files' latest ctime: a copy
    keeps the original's mtime), or None if it has none."""
    return max((p.lstat().st_ctime for p in files(s, target)), default=None)


def running(s: Session, target: Path, pids: list[str] | None = None) -> bool:
    """Whether an agent other than `s` runs this session on `target`, or may: by any of three
    signs: Claude's registration of it there (a live pid with the start time it recorded,
    or a registration that can't be read, which could be it); a
    process holding one of its files there open (Codex's app-server keeps the rollout open);
    or, before either exists, the session id on a command line, as a move's resume has.
    `pids`: look only at these processes (a move's own window), not every one."""
    for path in target.glob("sessions/*.json"):
        try:
            reg = _registration(path)
        except Refused:
            return True
        if (reg.get("sessionId") == s.session_id and reg["pid"] != s.pid
                and tmux.proc_stat(reg["pid"])[19:20] == [reg["procStart"]]):
            return True
    dst, held = target.resolve(), {str(p.resolve()) for p in _tree(files(s, target))}
    if s.harness == "antigravity":  # or its lock, which is what says it is open (expunge)
        held.add(str((dst / antigravity.DATA / "presence" / f"{s.session_id}.lock").resolve()))
    for pid in filter(str.isdigit, os.listdir("/proc") if pids is None else pids):
        if int(pid) == s.pid:
            continue
        if s.session_id in tmux.proc_read(pid, "cmdline").split("\0"):
            with contextlib.suppress(Refused):
                if config_dir(int(pid), s.harness).resolve() == dst:
                    return True
        with contextlib.suppress(OSError):
            fds = Path(f"/proc/{pid}/fd")
            if any(_link(fds / fd) in held for fd in os.listdir(fds)):
                return True
    return False


def _link(path: Path) -> str:
    """Where a link points, or "" once it is gone (a descriptor closed meanwhile)."""
    try:
        return os.readlink(path)
    except OSError:
        return ""


def _whole_records(log: Path) -> None:
    """Cut a record the running agent was still appending when the log was copied, so the
    copy ends on a whole JSON line. The agent appends, so everything before it is whole.
    Read backwards a chunk at a time: a Codex rollout can run to hundreds of MB."""
    with log.open("r+b") as f:
        pos = f.seek(0, os.SEEK_END)
        cut = 0
        while pos:
            n = min(pos, 1 << 16)
            pos -= n
            f.seek(pos)
            if (i := f.read(n).rfind(b"\n")) >= 0:
                cut = pos + i + 1
                break
        f.truncate(cut)


def _snapshot(src: Path, dst: Path) -> None:
    """A SQLite database as it stands, write-ahead log included, by SQLite's own backup: the
    agent may be writing it (agy's conversation). A failure is an OSError, as a copy's, and
    a lock held past SNAPSHOT_S a TimeoutError (backup would retry it forever)."""
    deadline = time.monotonic() + SNAPSHOT_S
    def waited(status: int, *_) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise TimeoutError("the conversation's database stayed locked: try again")
    dst.touch(0o600)  # sqlite would create it by the umask: a conversation stays private
    try:
        with contextlib.closing(sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True)) as db, \
                contextlib.closing(sqlite3.connect(dst)) as out:
            db.backup(out, progress=waited)
    except sqlite3.Error as e:
        raise OSError(f"the conversation's database could not be read: {e}") from e


class Kept(OSError):  # noqa: N818 - an outcome: the older copy is kept, not lost
    """A failed replace left some of the older copy in its staging folder, which it names."""


def copy_session(s: Session, target: Path, *, replace: bool = False) -> list[str]:
    """Copy the session's files into another account's dir, at the same relative paths, so
    the agent there resumes it; the original stays. Refuses, copying nothing, when there
    is no transcript yet, when either dir holds the other or a folder on the way links out
    of the target, or when the target already has the session, unless `replace`: then that
    session's files there, and nothing else, are deleted, once the new copy is whole and the
    session is still not open there. A copy that fails partway changes nothing. The caller
    runs one at a time (server._MOVES), so two moves can never both pass the check and then
    overwrite each other's copy."""
    src, dst = s.root.resolve(), target.resolve()
    if src.is_relative_to(dst) or dst.is_relative_to(src) or src.samefile(dst):  # a bind mount
        raise ValueError("one account's dir is inside the other's")
    def state() -> list:  # the target's copy as it stands: every file, and when it changed
        return sorted((str(p), st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
                      for p in _tree(files(s, target)) for st in [p.lstat()])
    before, paths, old = state(), files(s, s.root), files(s, target)
    if not resumable(paths):  # a session only registered so far
        raise LookupError("this session has no transcript to resume yet")
    confined([*old, *(target / p.relative_to(s.root) for p in paths)], target)
    if any(p.is_symlink() for p in _tree(paths)):
        raise ValueError("the session's files include a link, which could lead out of the account")
    if old and not replace:
        raise FileExistsError("that account already has this session")
    # All of it is copied into a fresh private folder in the target first, the older copy
    # moved aside into it, and the new one put in place, so a failure at any step (a file
    # or database that can't be read, a full disk) leaves the older copy where it was.
    stage = Path(tempfile.mkdtemp(prefix=".incoming-", dir=target))
    new, aside, done = stage / "new", stage / "old", []
    try:
        moved = [p for p in paths if not p.name.endswith(("-wal", "-shm"))]  # in a snapshot
        for src in moved:
            dst = new / src.relative_to(s.root)
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            elif src.suffix == ".db":
                _snapshot(src, dst)
            else:
                shutil.copy2(src, dst)
            logs = dst.glob(LOGS.get(s.harness, "**/*.jsonl")) if src.is_dir() else [dst]
            for log in (p for p in logs if p.suffix == ".jsonl"):
                _whole_records(log)
        if running(s, target) or state() != before:  # opened, written or copied there meanwhile
            raise FileExistsError("that account's copy changed meanwhile: nothing was replaced")
        for here, there in [*((p, aside / p.relative_to(target)) for p in old),
                            *((new / p.relative_to(s.root), target / p.relative_to(s.root))
                              for p in moved)]:
            there.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            here.replace(there)
            done.append((here, there))
    except OSError:
        left = []  # where each step that could not be undone left its file
        for here, there in reversed(done):  # the older copy back where it was, the new gone
            try:
                there.replace(here)
                left = [p for p in left if p != here]  # what was left there is back as it was
            except OSError:
                left.append(there)
        if left:
            if any(p.is_relative_to(aside) for p in left):
                stage = None  # holds what of the older copy could not go back
            raise Kept("the move stopped partway, and these are left where it put them: "
                       + ", ".join(tilde(str(p)) for p in left)) from None
        raise
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)
    return [p.name for p in moved]
