"""Antigravity CLI (agy) and Gemini CLI plan quotas, from Google's Cloud Code service.

Both CLIs sign in with a personal Google login kept in the OS keyring (one slot per CLI,
machine-wide; agy's other accounts each in their own dir's token file, antigravity.py), and
both ask the same undocumented Cloud Code API how much quota is left:
agy `retrieveUserQuotaSummary` (a 5h and a weekly bucket per pool of models), Gemini CLI
`retrieveUserQuota` (a bucket per model). Each bucket has a remaining fraction and a reset
time; this module turns those into PlanUsage samples, one series per pool or model family,
at its most-constrained model. The token is read in-process from the CLI's own store and
never refreshed here: the CLI owns it. Sign-ins by gcloud ADC are not metered (no plan
window to read). See docs/design/plan-usage.md.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from jeepney import DBusAddress, new_method_call
from jeepney.io.blocking import open_dbus_connection

from . import antigravity

logger = logging.getLogger(__name__)
TOOLS = ("antigravity", "gemini")
# agy's own endpoint (its logs show it calls the daily host). It answers an Antigravity
# plan only to a client that names itself one, and includes the Gemini pool only for a
# recent agy version (1.0.0 gets the Claude and GPT pool alone), so the User-Agent says both.
AGY_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal"
AGY_AGENT = "tmux-rc antigravity/cli/1.5.28"
GEMINI_URL = "https://cloudcode-pa.googleapis.com/v1internal"
# The keyring items each CLI signs in to (agy through go-keyring, Gemini CLI through keytar).
ITEMS = {"antigravity": {"service": "gemini", "username": "antigravity"},
         "gemini": {"service": "gemini-cli-oauth", "account": "main-account"}}
# The windows a quota may have. A per-model quota has a reset time but no length: untouched,
# it resets one full window from now, so the window is the shortest that fits the time left.
SPANS = (5 * 3600, 86400, 7 * 86400)
SLACK = 120  # seconds the reset may run past a window's length (the answer's own latency)
# agy's summary: its windows' lengths, and its pools by their bucket ids ("3p-weekly").
AGY_WINDOWS = {"5h": 5 * 3600, "weekly": 7 * 86400}
AGY_POOLS = {"gemini": "Gemini", "3p": "Claude & GPT"}
SECRETS = DBusAddress("/org/freedesktop/secrets", bus_name="org.freedesktop.secrets",
                      interface="org.freedesktop.Secret.Service")


def keyring(attrs: dict) -> bytes | None:
    """The secret of the unlocked keyring item with these attributes, over the Secret
    Service's plain session (D-Bus to this user's own keyring daemon), else None. A locked
    item is left alone: unlocking would prompt on the desktop."""
    try:
        with open_dbus_connection(bus="SESSION") as bus:
            _, session = bus.send_and_get_reply(
                new_method_call(SECRETS, "OpenSession", "sv", ("plain", ("s", ""))), timeout=5).body
            unlocked, _ = bus.send_and_get_reply(
                new_method_call(SECRETS, "SearchItems", "a{ss}", (attrs,)), timeout=5).body
            if not unlocked:
                return None
            (secrets,) = bus.send_and_get_reply(new_method_call(
                SECRETS, "GetSecrets", "aoo", (unlocked[:1], session)), timeout=5).body
    except Exception as e:  # noqa: BLE001 - no bus, no keyring daemon: nobody signed in here
        logger.debug("keyring unreadable: %s", type(e).__name__)
        return None
    return next((bytes(s[2]) for s in secrets.values()), None)


def _epoch(stamp: str) -> float:
    """An RFC 3339 time; Go's has nanoseconds, which fromisoformat takes only up to micro."""
    head, dot, rest = stamp.partition(".")
    if dot:
        digits = len(rest) - len(rest.lstrip("0123456789"))
        stamp = f"{head}.{rest[:min(digits, 6)]}{rest[digits:]}"
    return datetime.fromisoformat(stamp).timestamp()


def agy_login(raw: bytes | None) -> dict | None:
    """agy's keyring item: an OAuth token, its expiry and the login's email."""
    try:
        data = json.loads(raw or b"null")
        return {"token": data["token"]["access_token"], "expires": _epoch(data["token"]["expiry"]),
                "email": data.get("id_token_email") or ""}
    except (ValueError, KeyError, TypeError, AttributeError):  # a null or numeric expiry too
        return None


def agy_login_at(config: Path, read=None) -> dict | None:
    """The login agy signs in with on this account's dir (antigravity.py): for the default,
    the keyring's, which agy itself reads first there; else, and for every other dir, the
    dir's token file, in the same format."""
    raw = (read or keyring)(ITEMS["antigravity"]) if config == antigravity.default() else None
    return agy_login(raw or _token(config / antigravity.TOKEN))


def _token(path: Path) -> bytes | None:
    with suppress(OSError):
        return path.read_bytes()
    return None


def gemini_login(raw: bytes | None, home: Path) -> dict | None:
    """Gemini CLI's login: its keyring item, else the oauth_creds.json older builds (and
    GEMINI_FORCE_FILE_STORAGE) keep in <home>/.gemini. The email is google_accounts.json's
    active one."""
    gemini = home / ".gemini"
    try:
        if raw:
            token = json.loads(raw)["token"]
            login = {"token": token["accessToken"], "expires": token.get("expiresAt", 0) / 1000}
        else:
            creds = json.loads((gemini / "oauth_creds.json").read_text())
            login = {"token": creds["access_token"], "expires": creds.get("expiry_date", 0) / 1000}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    with suppress(OSError, ValueError, AttributeError):
        login["email"] = json.loads((gemini / "google_accounts.json").read_text()).get("active")
    return {**login, "email": login.get("email") or ""}


def span(left: float, prior: int = 0) -> int:
    """The window a quota with `left` seconds to its reset runs in: the shortest that fits,
    and no shorter than this window was already read as (`prior`), since a weekly quota's
    last hours fit a 5h window too."""
    return next((s for s in SPANS if s >= max(left - SLACK, prior)), SPANS[-1])


def window_name(seconds: int) -> str:
    return f"{seconds // 86400}d" if seconds % 86400 == 0 else f"{seconds // 3600}h"


def family(model: str) -> str:
    """A Gemini CLI model's family: its id without "gemini", version or "preview", so
    gemini-2.5-flash-lite is "Flash Lite", and every Pro shares one meter."""
    words = [w for w in model.removeprefix("models/").split("-")
             if w and w not in ("gemini", "preview") and not w[0].isdigit()]
    return " ".join(w.title() for w in words) or model


def sample(fam: str, seconds: int, left: float, at: float, now: float) -> dict:
    """One PlanUsage sample, named "<window> <family>". An untouched pool's reset is just now
    + its window, rolling forward on every read: nothing has started it, so it reads as a
    window not yet opened, as Claude's null one."""
    return {"window": f"{window_name(seconds)} {fam}", "seconds": seconds, "t": now,
            "pct": round(max(0.0, 1 - left) * 100, 1), "resets_at": at if left < 1 else None}


def samples(quotas: list[tuple[str, float, str | None]], now: float, prior: dict) -> list[dict]:
    """(family, remaining fraction, reset time) per model, as one sample per family at its
    most-constrained model. A model with no reset time is one no plan limits (agy's
    autocomplete) and is left out. `prior` is each window name's length as already read for
    its current window."""
    worst: dict[str, tuple[float, float]] = {}
    for fam, left, reset in quotas:
        if reset is not None and left is not None:
            at = _epoch(reset)
            if fam not in worst or left < worst[fam][0]:
                worst[fam] = (float(left), at)
    out = []
    for fam, (left, at) in sorted(worst.items()):
        known = next((s for name, s in prior.items() if name.split(" ", 1)[-1] == fam), 0)
        out.append(sample(fam, span(at - now, known), left, at, now))
    return out


def agy_samples(data: dict, now: float) -> list[dict]:
    """retrieveUserQuotaSummary's buckets: every pool's 5h and weekly limits. A window it
    adds later is skipped, not guessed at."""
    out = []
    for bucket in (b for group in data["groups"] for b in group["buckets"]):
        pool = bucket["bucketId"].partition("-")[0]
        if seconds := AGY_WINDOWS.get(bucket.get("window")):
            # Protobuf JSON can leave out a zero, so an exhausted bucket may have no fraction,
            # and an idle window, one nothing has started, no reset time.
            reset = bucket.get("resetTime")
            out.append(sample(AGY_POOLS.get(pool, pool), seconds,
                              float(bucket.get("remainingFraction", 0.0)),
                              _epoch(reset) if reset else now + seconds, now))
    return out


def agy_quotas(data: dict) -> list[tuple]:
    """fetchAvailableModels' Gemini models, which share one pool. Its other models are left
    out: it reports the Claude ones untouched while their pool is spent."""
    out = []
    for model in (data["models"] or {}).values():  # a changed shape raises: "unavailable"
        info = model.get("quotaInfo") or {}
        if model.get("modelProvider") == "MODEL_PROVIDER_GOOGLE":
            out.append(("Gemini", info.get("remainingFraction", 0.0), info.get("resetTime")))
    return out


def gemini_quotas(data: dict) -> list[tuple]:
    """retrieveUserQuota's buckets, one per model (and token type); a spent one may leave
    out its zero fraction."""
    return [(family(b.get("modelId") or ""), b.get("remainingFraction", 0.0), b.get("resetTime"))
            for b in data["buckets"] or [] if b.get("modelId")]


def _home(env: dict) -> Path:
    """The home a Gemini CLI pane keeps its .gemini in."""
    return Path(env.get("GEMINI_CLI_HOME") or env.get("HOME") or Path.home())


def login_dir(tool: str, env: dict) -> Path | None:
    """The dir a pane's login is kept for: a Gemini CLI pane's .gemini; an agy pane's account
    dir (plan_usage.google_envs reads it into the flag's key) when SSH_TTY agrees, as agy
    reads the keyring without it and the dir's token file with it (antigravity.py). So a dir
    without SSH_TTY is on the default's keyring login, and the default with it on its own token
    file, which its meter reads where no keyring answers (a headless host over SSH)."""
    if tool != "antigravity":
        return _home(env) / ".gemini"
    default = antigravity.default()
    config = Path(env.get(antigravity.FLAG) or default)
    if bool(env.get("SSH_TTY")) == (config != default):
        return config
    return default if not env.get("SSH_TTY") or (default / antigravity.TOKEN).exists() else None


def _signed_in(home: Path) -> float:
    """When Gemini CLI last signed in under this home (it writes google_accounts.json)."""
    try:
        return (home / ".gemini" / "google_accounts.json").stat().st_mtime
    except OSError:
        return 0


def adc(tool: str, env: dict) -> bool:
    """An agy pane signed in by gcloud ADC: it neither uses nor refreshes the keyring login."""
    return tool == "antigravity" and env.get("AGY_ADC_AUTH", "").lower() in ("1", "true")


def settings(home: Path | str | None = None) -> Path:
    """agy's settings file in an account dir (the default account's unless named)."""
    return Path(home or antigravity.default()) / antigravity.DATA / "settings.json"


def credits_off(home: Path | str | None = None) -> bool:
    """Whether agy leaves the account's Google One AI credits unused: its useG1Credits
    setting is off unless set, and agy writes nothing while it is off, so a spent pool blocks
    a pane with credits still in the account. False with no agy settings to read."""
    try:
        return not json.loads(settings(home).read_text()).get("useG1Credits")
    except (OSError, ValueError, AttributeError):
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):  # urllib would carry the token to any redirect target
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def post(base: str, method: str, token: str, body: dict, agent: str = "tmux-rc") -> dict:
    request = urllib.request.Request(f"{base}:{method}", data=json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "User-Agent": agent})
    with OPENER.open(request, timeout=15) as response:
        return json.load(response)


class GoogleQuota:
    """The signed-in agy and Gemini CLI logins, and their quotas. Each login is read from
    its keyring slot at most once a minute (PlanUsage's poll), its quota at its TTL."""

    def __init__(self, read=keyring, post=post, hidden=tuple):
        self.read, self.post = read, post
        self.hidden = hidden  # the dirs removed from the list, which a pane there leaves unmetered
        self._projects: dict[str, str] = {}  # a Gemini CLI login's Code Assist project
        self._homes: set[Path] = set()  # every home a Gemini CLI pane has run under

    def login(self, tool: str, home: Path) -> dict | None:
        if tool == "antigravity":
            return agy_login_at(home, self.read)
        return gemini_login(self.read(ITEMS[tool]), home)

    def accounts(self, envs: list[tuple[str, dict, str]],
                 agy_dirs=()) -> dict[tuple[str, str], dict]:
        """Every signed-in login, keyed by email, with the panes on it: each CLI's own slot,
        and each agy account dir's (`agy_dirs`, beside the default), whether or not a pane
        runs it, so the meters show before one starts. An agy pane on gcloud ADC
        (AGY_ADC_AUTH) is not on that login."""
        envs = [(t, e, p) for t, e, p in envs if not adc(t, e)]
        homes = {Path.home(), *(_home(e) for t, e, _ in envs if t == "gemini")}
        self._homes |= homes
        # Gemini CLI's keyring slot is machine-wide like agy's: every home is on one login,
        # named by the home that signed in last (its google_accounts.json was written then),
        # including a home whose panes have closed, so the name holds when they do.
        # Only file logins are per home.
        shared = self.read(ITEMS["gemini"])
        gemini = sorted(self._homes)  # a closed pane's home keeps its login till it expires
        live = {login_dir(t, e) for t, e, _ in envs if t == "antigravity"} - {
            None, *map(Path, self.hidden())}
        agy = sorted({antigravity.default(), *agy_dirs, *live})
        groups = [*(("antigravity", [d]) for d in agy),
                  *([("gemini", gemini)] if shared else [("gemini", [h]) for h in gemini])]
        out: dict[tuple[str, str], dict] = {}
        for tool, group in groups:
            login = self.login(tool, max(group, key=_signed_in))
            where = group if tool == "antigravity" else [h / ".gemini" for h in group]
            running = any(t == tool and login_dir(t, e) in where for t, e, _ in envs)
            if not login or (login["expires"] <= time.time() and not running):
                continue  # signed out, or a token left to expire by a CLI nobody runs
            key = login["email"] or str(where[0])
            account = out.setdefault((tool, key), {"key": key, "homes": [], "panes": [],
                                                   "name": login["email"], "login": login,
                                                   "project": None})
            account["homes"] += [w for w in where if w not in account["homes"]]
            if login["expires"] > account["login"]["expires"]:  # one email, two file homes
                account["login"] = login
        for tool, env, pane_id in envs:
            for (t, _), account in out.items():
                if t == tool and login_dir(tool, env) in account["homes"]:
                    account["panes"] += [pane_id] if pane_id not in account["panes"] else []
                    account["project"] = account["project"] or env.get(
                        "GOOGLE_CLOUD_PROJECT") or env.get("GOOGLE_CLOUD_PROJECT_ID")  # as the CLI
        return out

    def fetch(self, tool: str, account: dict, now: float, prior: dict) -> list[dict]:
        login = account["login"]
        if login["expires"] <= now:
            raise PermissionError("token expired")
        if tool == "antigravity":
            def ask(method: str) -> dict:
                return self.post(AGY_URL, method, login["token"], {}, AGY_AGENT)
            found = agy_samples(ask("retrieveUserQuotaSummary"), now)
            if not any(s["window"].endswith(" Gemini") for s in found):
                # Left out for a client it finds too old. Each model still has the tighter
                # of its limits, so Gemini keeps a meter, but maybe not its weekly one.
                logger.info("agy's quota summary has no Gemini pool: is AGY_AGENT too old?")
                try:  # a failed fallback costs only Gemini's meter, not the pools read above
                    found += samples(agy_quotas(ask("fetchAvailableModels")), now, prior)
                except (OSError, ValueError, KeyError, TypeError) as e:
                    if not found:
                        raise
                    logger.info("agy's per-model quota is unreadable: %s", e)
            return _some(found)
        project = account.get("project") or self._projects.get(account["key"])
        if not project:  # as Gemini CLI finds it: the project Code Assist assigns the login
            meta = {"ideType": "IDE_UNSPECIFIED", "platform": "PLATFORM_UNSPECIFIED",
                    "pluginType": "GEMINI"}
            project = self.post(GEMINI_URL, "loadCodeAssist", login["token"],
                                {"metadata": meta})["cloudaicompanionProject"]
        self._projects[account["key"]] = project  # outlives the panes that named it
        data = self.post(GEMINI_URL, "retrieveUserQuota", login["token"], {"project": project})
        return _some(samples(gemini_quotas(data), now, prior))


def _some(found: list[dict]) -> list[dict]:
    """An answer with no metered model reads "unavailable", so an old reading goes stale
    rather than standing as current."""
    if not found:
        raise ValueError("no quota in the answer")
    return found
