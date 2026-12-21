"""Minimal Gemini Flash-Lite client (Vertex, or AI Studio by key) for the classification pass.

This is a deliberate reimplementation of the small slice of the main app's
`backend.genai.llm` we need, so tmux-rc stays standalone (no FastAPI/SQLAlchemy/
WorkOS pull-in). Vertex credentials come from Google ADC, with GOOGLE_CLOUD_PROJECT and an
optional region from the environment; without a project, GEMINI_API_KEY selects AI Studio.
A configured Chat Completions or Messages endpoint replaces that route for classification,
summaries and the digest; Live Mode keeps its own providers.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import stat
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import cache, partial
from http.client import HTTPException
from pathlib import Path

from . import classify, llm_compatible
from .telemetry import emit_parse

# config sorts above telemetry, on lines the compatible-endpoint client also fills in.
from .config import metrics_log, summary_language_prompt  # isort: skip

logger = logging.getLogger(__name__)


@cache
def genai_types():
    """The google.genai `types` module, imported on first use and cached.

    Importing google.genai costs ~0.9s, which would otherwise land on daemon startup for
    a dependency most requests never touch. One accessor rather than a deferred import in
    every function that needs a Schema or a Blob: the cost is paid once, on the first call
    that actually reaches Vertex, and the deferral is stated in one place instead of being
    re-argued at eleven call sites."""
    from google.genai import types  # noqa: PLC0415 - the whole point of this function

    return types


# Gemini 3.1 Flash Lite — cheap/fast, strong at reading terminal text & screenshots.
# Override with TMUXRC_GEMINI_MODEL if a newer flash-lite ships.
_MODEL = os.environ.get("TMUXRC_GEMINI_MODEL", "gemini-3.1-flash-lite")
# List prices by model, each from when it applies: (from, USD per 1M text tokens in, out);
# ai.google.dev, Dec 2026. One price for whatever model ran once put every cost ~2.5x under
# reality. A model not here logs its tokens at $0, which `make llm-costs` flags as unpriced.
# Cached input bills at 10% of list. A call may name QUALITY in place of _MODEL.
QUALITY = "gemini-3.8-flash"
_RATES = {"gemini-3.1-flash-lite": ((0, 0.25, 1.50),),
          "gemini-3.5-flash-lite": ((0, 0.30, 2.50),),
          "gemini-3-flash-preview": ((0, 0.50, 3.00),),
          QUALITY: ((0, 0.75, 3.75), (1798761600, 1.50, 7.50))}  # doubles on 2027-01-01
_UNPRICED = (0.0, 0.0)


def list_price(model: str) -> tuple[float, float]:
    """`model`'s list price now, USD per 1M tokens in and out; zeros when it has none."""
    return next((r[1:] for r in reversed(_RATES.get(model, ())) if r[0] <= time.time()),
                _UNPRICED)


# The daemon's own model's price, where the environment sets one; else its list price, now.
_IN_PER_M = float(v) if (v := os.environ.get("TMUXRC_IN_PER_M")) else None
_OUT_PER_M = float(v) if (v := os.environ.get("TMUXRC_OUT_PER_M")) else None
_COMPAT_IN_PER_M = float(os.environ.get("TMUXRC_IN_PER_M", "0"))
_COMPAT_OUT_PER_M = float(os.environ.get("TMUXRC_OUT_PER_M", "0"))

# Durable per-call metrics log (JSONL): one line per LLM call with tokens/cost/latency,
# so "add it all up / averages" is a real query (and the seed for QueryStory
# introspection). We had this data in every response's usage_metadata and were throwing
# it away — now it's recorded. Live totals also kept in-memory (see usage_totals()).
# Each line names its feature (`kind`), so `make llm-costs` can price one feature alone.
class _Ledger(logging.Handler):
    """Opened per line, so an eval can name the daemon's log after this module loads, and a
    path that can't be written costs a warning, not the call. New files are owner-only."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            path = Path(metrics_log())
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", opener=partial(os.open, mode=0o600)) as f:
                f.write(record.getMessage() + "\n")
        except OSError as e:
            logger.warning("LLM metrics log not written: %s", e)


_metrics = logging.getLogger("openbus.llm.metrics")
if not _metrics.handlers:
    _metrics.addHandler(_Ledger())
    _metrics.setLevel(logging.INFO)
    _metrics.propagate = False

_totals = {"calls": 0, "in_tokens": 0, "out_tokens": 0, "cost": 0.0, "errors": 0}
# Live Mode (voice) usage is tracked apart from the parser's: its tokens are mostly
# AUDIO, billed at a wholly different rate, and it's user-initiated rather than the
# per-tick parse loop — folding it into _totals would corrupt the parser's calls/min and
# token aggregates. Kept as its own bucket, summed into the status-bar readout so the
# top-bar cost reflects TOTAL spend (parser + voice). live.py owns the numbers.
_live_totals = {"sessions": 0, "cost": 0.0, "in_tokens": 0, "out_tokens": 0}
_started = time.time()


def record_live_usage(*, in_tokens: int, cached: int, out_tokens: int, cost: float,
                      provider: str, model: str, kind: str = "live") -> None:
    """Fold one Live Mode session's cumulative usage into the running totals (called once
    at session end with the session's totals). Best-effort — metering never breaks a
    session."""
    try:
        _live_totals["sessions"] += 1
        _live_totals["in_tokens"] += in_tokens
        _live_totals["out_tokens"] += out_tokens
        _live_totals["cost"] += cost
        _log_usage(kind, provider, model, (in_tokens, cached, out_tokens, cost))
    except Exception:  # noqa: BLE001
        pass


def usage_totals() -> dict:
    """Running totals since the server started, plus a plain average calls/min over the
    whole session (total calls / uptime) — stable, no noisy per-poll deltas. `cost` is
    the COMBINED parser+voice spend (what the top bar shows); the parser-only and
    live-only breakdowns ride alongside so a tooltip can split them."""
    mins = max((time.time() - _started) / 60, 1 / 60)
    return {
        **_totals,
        "cost": _totals["cost"] + _live_totals["cost"],
        "parser_cost": _totals["cost"],
        "live": dict(_live_totals),
        "rate_per_min": round(_totals["calls"] / mins, 1),
    }


# Trace of what the model saw and returned, to grep while debugging. Off unless
# TMUXRC_LLM_LOG names a file: it holds pane text. Opened per write, owner-only, and only as
# a regular file that isn't itself a symlink, since the path may be in /tmp. Its directories
# may be symlinks: the user chose them, and /tmp is one on macOS. At the size cap the log
# starts over; the first full one is kept aside, since it may be a log that was there before,
# which is not ours to drop.
_TRACE_LOG = os.environ.get("TMUXRC_LLM_LOG", "")
# Replay capture (scripts/llm_replay.py): off unless TMUXRC_LLM_CAPTURE names a file. One JSON
# line per call with the whole input, so a candidate prompt or model can rerun it; kept like
# the trace. A system prompt is written once per file, as {"prompt": id, "system": text}.
# Only the daemon turns it on (start_capture): Expunge can't reach another process's calls.
_CAPTURE = ""
_captured: set[str] = set()  # prompt ids already in the capture file
_TRACE_ASIDE = ".1"
_TRACE_MAX = 20_000_000
_trace_lock = threading.Lock()
_trace_epoch = 0  # bumped by clear_trace, so a call already in flight then writes nothing


def start_capture() -> None:
    global _CAPTURE  # noqa: PLW0603 - set once, at daemon start
    _CAPTURE = os.environ.get("TMUXRC_LLM_CAPTURE", "")


def trace_epoch() -> int:
    """For work queued now and sent later: a clear in between keeps it out of the logs. Inside
    dated(), the epoch when that block began."""
    since = _since.get()
    return _trace_epoch if since is None else since


_since: ContextVar[int | None] = ContextVar("since", default=None)


@contextmanager
def dated():
    """Calls in this block log only if nothing was cleared since it began: the text they send
    may have been gathered before an Expunge. Nested, the outer block's epoch holds."""
    token = _since.set(trace_epoch())
    try:
        yield
    finally:
        _since.reset(token)


def destination(endpoint) -> str:
    """Where a call goes, without secrets, so a replay can go to the same place."""
    if endpoint is not None:
        return f"{endpoint.api}:{endpoint.base_url.geturl()}"
    if provider() == "vertex":
        return (f"vertex:{os.environ['GOOGLE_CLOUD_PROJECT']}:"
                f"{os.environ.get('VERTEX_AI_REGION_GEMINI', 'global')}:"
                f"{os.environ.get('GOOGLE_VERTEX_BASE_URL', '')}")
    return f"gemini-api:{os.environ.get('GOOGLE_GEMINI_BASE_URL', '')}"  # the SDK's overrides


def _owner_only(path: str, flags: int) -> int:
    # Nonblocking: opening a FIFO planted at the path would wait for a reader, lock held.
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):  # a FIFO would hand the text to its reader
        os.close(fd)
        raise OSError(f"{path} is not a regular file")
    try:
        if flags & (os.O_WRONLY | os.O_RDWR):  # a reader leaves the mode alone
            os.fchmod(fd, 0o600)  # a file that already existed kept its own mode
    except OSError:
        os.close(fd)
        raise
    return fd


def _start_over(path: str) -> None:
    os.close(_owner_only(path, os.O_WRONLY))  # private first, so a bad aside can't leave it open
    with suppress(FileExistsError):  # one was kept already
        os.link(path, path + _TRACE_ASIDE)
    os.close(_owner_only(path + _TRACE_ASIDE, os.O_WRONLY))  # whichever it is, make it private
    os.unlink(path)


def _append(path: str, epoch: int, lines) -> bool:
    """Append `lines(fresh)` to `path`, fresh when the file starts empty. False on failure."""
    with _trace_lock:
        try:
            if epoch != _trace_epoch:
                return True  # cleared since the call began: nothing is owed
            size = os.lstat(path).st_size if os.path.lexists(path) else 0
            if size > _TRACE_MAX:
                _start_over(path)
                size = 0
            with open(path, "a+", errors="backslashreplace", opener=_owner_only) as f:
                if size and os.pread(f.fileno(), 1, size - 1) != b"\n":
                    f.write("\n")  # end a line a failed write cut off
                f.writelines(lines(size == 0))
        except OSError as e:
            logger.warning("LLM log %s not written: %s", path, e)
            if path == _CAPTURE:
                # A prompt may be missing from the file: write each again. Under the lock,
                # or the next capture would find its prompt listed and write a call without it.
                _captured.clear()
            return False
    return True


def _trace(epoch: int, *lines: str) -> None:
    if not _TRACE_LOG:
        return
    stamp = logging.Formatter().formatTime(logging.makeLogRecord({}))
    _append(_TRACE_LOG, epoch, lambda _: (f"{stamp} {line}\n" for line in lines))


def _capture(epoch: int, kind: str, endpoint, model: str, system: str | None, text: str,
             thinking: str | None, output, usage) -> None:
    if not _CAPTURE:
        return
    dest = destination(endpoint)
    pid = None if system is None else hashlib.sha256(system.encode()).hexdigest()[:16]

    def lines(fresh: bool):
        if fresh:
            _captured.clear()
        if pid is not None and pid not in _captured:
            _captured.add(pid)
            yield json.dumps({"prompt": pid, "system": system}) + "\n"
        yield json.dumps({"ts": time.time(), "kind": kind, "dest": dest, "model": model,
                          "prompt": pid, "text": text, "thinking": thinking, "output": output,
                          "usage": usage}) + "\n"

    _append(_CAPTURE, epoch, lines)


def clear_trace() -> bool:
    """Empty the trace log and replay capture, and the ones kept aside, for Expunge. They go
    whole: an entry is a screen, which doesn't say which session it came from. False if the
    text may still be there."""
    global _trace_epoch  # noqa: PLW0603 - one counter for the one log, under its lock
    cleared = True
    with _trace_lock:
        _trace_epoch += 1
        for path in (p + aside for p in (_TRACE_LOG, _CAPTURE) if p
                     for aside in ("", _TRACE_ASIDE)):
            try:
                with open(path, "r+", opener=_owner_only) as f:  # never creates it
                    f.truncate(0)
            except FileNotFoundError:
                pass  # nothing was traced
            except OSError as e:
                logger.warning("LLM trace log not cleared: %s", e)
                cleared = False
    return cleared


_TIMEOUT_MS = int(os.environ.get("TMUXRC_LLM_TIMEOUT_MS", "20000"))
# The HTTP timeout bounds only Vertex's own request. A fresh process first refreshes its
# ADC token (google-auth: 120s per attempt, retried) and resolves DNS (no timeout at all),
# and one of those hanging held a restart's first parse — and every pane queued behind
# it — for 10.5 minutes. So each call also gets an overall deadline, measured on a worker
# thread; a call past it fails as a timeout, and its thread is left to finish on its own.
# A thread per call, not a pool, so hung calls never queue the next ones behind them; but
# at most _MAX_CALLS live at once. A hung refresh does end (google-auth's retries are
# bounded), so past the cap a call fails fast as a timeout until one of them returns.
_DEADLINE_S = _TIMEOUT_MS / 1000 + 10
_MAX_CALLS = 8
_slots = threading.BoundedSemaphore(_MAX_CALLS)
_ask_slots = threading.BoundedSemaphore(2)  # ask's own: a person's call never takes a pane's


def _generate(deadline: float | None = None, slots=None, **kwargs):
    """generate() under the overall deadline (see _DEADLINE_S)."""
    return _with_deadline(partial(generate, **kwargs), "vertex", deadline, slots)


def _with_deadline(request, backend: str, deadline: float | None = None, slots=None):
    slots = slots or _slots  # the one this call took, released by this call's thread
    if not slots.acquire(blocking=False):
        raise TimeoutError
    future = Future()

    def call():
        try:
            future.set_result(request())
        except BaseException as e:  # noqa: BLE001 - handed to the caller, raised there
            future.set_exception(e)
        finally:
            slots.release()

    try:
        threading.Thread(target=call, daemon=True, name=backend).start()
    except RuntimeError:
        slots.release()
        raise
    return future.result(timeout=deadline or _DEADLINE_S)


_client_lock = threading.Lock()


def _client():
    """The one Vertex client, built on first use and shared by every parse thread.

    The lock is load-bearing: `functools.cache` does not stop concurrent first calls from
    each running the builder, and it keeps only one result. A burst of parses at startup
    (a reboot restoring a fleet) built one client per thread, and every client but the
    cached one was dropped the moment its caller took `.models` from it. `Client.__del__`
    closes its httpx client, but the `Models` object it handed out lives on mid-request,
    so those parses failed with "client has been closed"."""
    with _client_lock:
        return _build_client()


def provider() -> str:
    """Where the parse client goes: 'vertex' whenever GOOGLE_CLOUD_PROJECT is set, else
    'gemini-api' (AI Studio by GEMINI_API_KEY, which needs no GCP project at all)."""
    return "vertex" if os.environ.get("GOOGLE_CLOUD_PROJECT") else "gemini-api"


# google-genai 3 moved AI Studio's default API version to v1, which lacks some of v1beta's
# surface (the -latest model aliases; Live is documented on v1beta). Every AI Studio client
# here (the parse client below, Gemini Live in live_providers) pins what 2.x spoke.
AI_STUDIO_API_VERSION = "v1beta"


@cache
def _build_client():
    from google import genai  # noqa: PLC0415 - same ~0.9s import as genai_types

    types = genai_types()
    http = {"timeout": _TIMEOUT_MS}

    # The same model and request config on either backend (see provider()).
    if provider() == "vertex":
        where = {
            "vertexai": True,
            "project": os.environ["GOOGLE_CLOUD_PROJECT"],
            "location": os.environ.get("VERTEX_AI_REGION_GEMINI", "global"),
        }
    elif key := os.environ.get("GEMINI_API_KEY"):
        where = {"vertexai": False, "api_key": key}  # beats GOOGLE_GENAI_USE_* env
        http["api_version"] = AI_STUDIO_API_VERSION
    else:
        raise RuntimeError(
            "Neither GOOGLE_CLOUD_PROJECT (Vertex) nor GEMINI_API_KEY (AI Studio) is set; "
            "cannot reach Gemini."
        )
    # Per-request timeout on EVERY call. Without it, a hung ADC token refresh or a stalled
    # Vertex socket blocks the parse thread forever — the watcher loop awaits that thread
    # and never ticks again, freezing all cards with NO recorded error (exactly the ~9h
    # "stale, errors:0" wedge we hit). A timeout turns that hang into a caught exception
    # the parse path already handles (falls back, records the error).
    #
    # HttpOptions.timeout is MILLISECONDS in google-genai (verified against the field's own
    # description). That unit has historically been seconds in some clients, so a future
    # SDK bump that flipped it would silently turn 20s into a ~5.5h no-op timeout — assert
    # the ms contract so such a change fails loudly at startup instead.
    _desc = (types.HttpOptions.model_fields["timeout"].description or "").lower()
    if "millisecond" not in _desc:  # not assert: must survive `python -O`
        raise RuntimeError(
            f"google-genai HttpOptions.timeout unit changed ({_desc!r}); "
            "re-check TMUXRC_LLM_TIMEOUT_MS is still milliseconds"
        )
    return genai.Client(**where, http_options=types.HttpOptions(**http))


# Explicit prompt cache (docs/design/llm-caching.md), on Vertex unless TMUXRC_PROMPT_CACHE=0:
# each parser prompt (bare, or with a pane's hint appended) the classifier model reads sits in
# a Vertex CachedContent this daemon made. It is only ever an optimization: a read never waits
# for it, and one it fails goes out again uncached. Unused, it expires on its own.
_CACHE_TTL_S = 3600
_CACHE_RETRY_S = 300  # between attempts while the cache can't be made or used


def _storage_price(model: str, raw: str | None) -> float | None:
    """USD per 1M tokens per hour a cache of `model` is stored: `raw` (TMUXRC_CACHE_PER_M_H),
    else Flash-Lite's list price (Dec 2026) for Flash-Lite. None, and so no cache, for a model
    with neither or a price that is not a sum of money, rather than a guess the ledger would
    repeat (and a NaN /api/state could not serialize)."""
    if not raw:
        return 1.00 if model == "gemini-3.1-flash-lite" else None
    with suppress(ValueError):
        if math.isfinite(price := float(raw)) and price >= 0:
            return price
    logger.warning("TMUXRC_CACHE_PER_M_H=%r is not a price: prompt cache off", raw)
    return None


_CACHE_PER_M_H = _storage_price(_MODEL, os.environ.get("TMUXRC_CACHE_PER_M_H"))
_caches: dict[str, dict] = {}  # hash of the prompt -> {name, until, next, expires, tokens, busy}
_caches_lock = threading.Lock()


def _cached_prompt(model: str, system: str | None) -> str | None:
    """The live cache holding `system`, or None to send it as is. Starts the work of
    making or renewing one in the background, one attempt at a time."""
    if (os.environ.get("TMUXRC_PROMPT_CACHE") == "0" or provider() != "vertex"
            or model != _MODEL or _CACHE_PER_M_H is None):
        return None
    try:
        if not (system or "").startswith(classify.parser_prompt()):
            return None
    except (OSError, ValueError):  # a prompt fragment mid-edit: the read goes on uncached
        return None
    key = hashlib.sha256(system.encode()).hexdigest()[:32]
    now = time.time()
    with _caches_lock:
        entry = _caches.setdefault(key, {"name": None, "until": 0.0, "next": 0.0})
        live = entry["name"] if now < entry["until"] else None
        if now < entry["next"] or entry.get("busy"):
            return live
        entry["busy"] = True
    try:
        threading.Thread(target=_refresh_cache, args=(entry, live, key, model, system),
                         daemon=True, name="prompt-cache").start()
    except RuntimeError:  # no thread to spare: the next read tries again
        with _caches_lock:
            entry["busy"] = False
    return live


def _refresh_cache(entry: dict, live: str | None, key: str, model: str, system: str) -> None:
    """Renew the `live` cache, else make one. A failed renewal keeps the cache in use to the
    end it had, retrying in the meantime. What it bills goes on the ledger as kind
    "prompt-cache": the tokens written at the input rate when made, and storage for each
    stretch its expiry is pushed out."""
    t0, ttl = time.time(), f"{_CACHE_TTL_S}s"
    try:
        caches = _client().caches
        if live:
            got = caches.update(name=live, config={"ttl": ttl})
        else:
            got = caches.create(model=model, config={
                "display_name": f"tmux-rc-{key}", "system_instruction": system, "ttl": ttl})
        expires = got.expire_time.timestamp()
    except Exception as e:  # noqa: BLE001 - reads go on uncached
        logger.warning("Prompt cache unavailable, retrying in %ds: %s", _CACHE_RETRY_S, e)
        fresh = {"next": time.time() + _CACHE_RETRY_S}
    else:
        # Counted from before the request, less a minute, so it is never used past its end.
        fresh = {"name": got.name, "until": min(expires, t0 + _CACHE_TTL_S) - 60,
                 "next": t0 + _CACHE_TTL_S / 2, "expires": expires}
        # A renewal that does not say the cache's size is the size it was made with.
        held = getattr(got.usage_metadata, "total_token_count", None) or (
            live and entry.get("tokens"))
        fresh["tokens"] = held
        if held:  # else Vertex never said, and it goes unmetered
            written = 0 if live else held
            hours = (expires - (entry["expires"] if live else t0)) / 3600
            cost = (held * hours * _CACHE_PER_M_H + written * rates()[0]) / 1e6
            _record((written, held, 0, cost), "vertex", model, "prompt-cache", call=False)
    with _caches_lock:
        if not live or entry["name"] == live:  # unless it renewed a cache refused meanwhile
            entry.update(fresh)
        entry["busy"] = False


def generate(*, model: str, contents: list, config, cache: bool = False):
    """generate_content, with the parser prompt read from its cache when there is one and the
    caller, a pane read, asks for it."""
    send = partial(_client().models.generate_content, model=model, contents=contents)
    cached = cache and _cached_prompt(model, config.system_instruction)
    if not cached:
        return send(config=config)
    try:
        return send(config=config.model_copy(
            update={"system_instruction": None, "cached_content": cached}))
    except Exception as e:
        if getattr(e, "code", None) not in (400, 403, 404):  # not about the cache
            raise
        logger.warning("Prompt cache refused, dropping it: %s", e)
    with _caches_lock:  # before the retry, so a retry that fails cannot keep it in use
        for entry in _caches.values():
            if entry["name"] == cached:  # not one made since
                entry.update(name=None, until=0.0, next=time.time() + _CACHE_RETRY_S)
    return send(config=config)  # raises if the request itself was at fault


# Shared backoff for OPERATIONAL failures. Vertex quota errors come in bursts; without a
# backoff every heartbeat re-parse burns another call (and logged another full traceback)
# while the quota window resets. On failure we stop calling for `delay` seconds (15s
# doubling to a 2min cap), and any success resets it.
#
# It covers the SERVICE-HEALTH failures — quota, expired auth, timeouts — not just 429,
# because a failed parse now leaves the pane's screen UNREAD so the watcher retries it
# (see openbus/watcher.py). That retry is what makes a stuck card recover, but with no
# brake a sustained outage becomes a storm: one tick is 1.5s and every pane retries, so
# a 27-pane server would attempt ~18 calls a second and log a line for each.
#
# The test for arming it is "would every OTHER pane's next call fail the same way?" —
# which is true of an endpoint that is down, rate-limiting or refusing our credentials,
# and false of a model that returned junk for one particular screen. A per-pane content
# failure must not pause the other 26; see the JSONDecodeError branch below.
_backoff = {"delay": 0.0, "until": 0.0, "armed": 0.0, "reason": ""}
_backoff_lock = threading.Lock()  # parallel panes: arming and lifting never interleave


def _arm_backoff(reason: str, t0: float) -> float:
    """Start (or lengthen) the shared pause after a SERVICE-HEALTH failure, returning the
    delay. Doubles 15s → 120s so a long outage settles to one attempt every two minutes;
    any success resets it (see classify_text). Only for failures that would hit every
    pane alike — not a per-pane content failure like malformed JSON.
    A call that started (t0) before the brake was last armed is part of the burst that
    armed it: parallel panes fail together, and each must not double the delay again nor
    replace the reason the skipped calls report."""
    with _backoff_lock:
        if _backoff["armed"] < t0:
            delay = min(_backoff["delay"] * 2, 120.0) or 15.0
            _backoff.update(delay=delay, until=time.time() + delay, armed=time.time(),
                            reason=reason)
        return _backoff["delay"]


def _backoff_remaining() -> float:
    """Seconds until we may call Vertex again (0 = not backing off)."""
    return max(0.0, _backoff["until"] - time.time())


def _admit() -> tuple[float, float]:
    """(seconds still backing off, this call's start stamp), read together under the
    arming lock: a brake armed in between would otherwise look older than the call, so
    the call's success would lift it and its failure would double it again."""
    with _backoff_lock:
        return _backoff_remaining(), time.time()


def backing_off() -> bool:
    """True while the shared failure backoff is armed — callers with their own attempt budgets
    (e.g. bootstrap retries) should skip rather than burn attempts on calls that
    classify_text will refuse anyway."""
    return _backoff_remaining() > 0


def _handle_llm_error(e: Exception, t0: float | None = None, backend: str = "Google",
                      private: bool = False) -> str:
    """Log an LLM failure and return a short user-facing message.

    Known operational failures — quota, expired auth, timeouts, HTTP status, a
    connection error, malformed model output — log as one line. When every other pane
    would fail the same way, they also arm the shared backoff. Anything else keeps the
    exception message (a Vertex 403 stays the text Google returned) and exc_info."""
    message, t0 = str(e), time.time() if t0 is None else t0
    google = backend in ("Google", "vertex", "gemini-api")
    if isinstance(e, json.JSONDecodeError):
        # One pane's screen, not the endpoint: do not arm the shared backoff.
        short = f"model returned malformed JSON: {message[:80]}"
    elif isinstance(e, llm_compatible.InvalidCompletionError):
        short = "model returned an invalid response"
    elif isinstance(e, llm_compatible.ClassifierConfigError):
        short = message
        _arm_backoff(short, t0)
    elif isinstance(e, llm_compatible.ClassifierHTTPError):
        if e.status == 429:
            return _rate_limited(t0)
        short = f"{backend} classifier returned HTTP {e.status}"
        if e.status < 300:
            short += " with a body that is not JSON"
        if e.status in (401, 403, 404, 408) or e.status < 400 or e.status >= 500:
            _arm_backoff(short, t0)
    elif isinstance(e, TimeoutError) or "Timeout" in type(e).__name__:
        short = "Vertex request timed out" if google else f"{backend} request timed out"
        _arm_backoff(short, t0)
    elif backend in ("openai", "anthropic") and isinstance(e, (OSError, HTTPException)):
        short = f"{backend} classifier connection failed"
        _arm_backoff(short, t0)
    elif (getattr(e, "code", None) == 429 or "RESOURCE_EXHAUSTED" in message
            or " 429 " in message):
        return _rate_limited(t0)
    elif "Reauthentication is needed" in message or "RefreshError" in type(e).__name__:
        short = "Google auth expired — run: gcloud auth application-default login"
        _arm_backoff(short, t0)
    elif "timeout" in message.lower() or "DEADLINE_EXCEEDED" in message:
        short = "Vertex request timed out" if google else f"{backend} request timed out"
        _arm_backoff(short, t0)
    elif private:  # its text may echo what was sent: its type alone
        short = f"{backend} request failed ({type(e).__name__})"
    else:
        short = message[:200]
        # exc_info=e, not True: this helper is called from the handler rather than being
        # one, so there is no "current" exception for True to pick up.
        logger.warning("LLM parse failed (unexpected)", exc_info=e)
        return short
    logger.warning("LLM parse failed: %s", short)
    return short


def _rate_limited(t0: float) -> str:
    delay = t0 and _arm_backoff("rate limited (429)", t0)  # 0: a call that waits for no one (ask)
    short = "rate limited (429)" + (f" — backing off {delay:.0f}s" if delay else "")
    logger.warning("LLM %s", short)
    return short


def _parse_json(text: str, epoch: int | None = None, *, redact: bool = False) -> dict:
    """Parse the model's JSON reply, tolerating trailing garbage.

    flash-lite sometimes emits a valid object and then keeps going (e.g. the same block
    duplicated) even with response_mime_type=application/json. Plain json.loads raises
    "Extra data" on that tail and throws away a perfectly good parse. Take the first
    object and ignore the rest; only output with no leading object still raises."""
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        stripped = text.strip()  # raw_decode chokes on leading whitespace
        if not stripped.startswith("{"):
            raise
        obj, end = json.JSONDecoder().raw_decode(stripped)
        logger.warning(
            "LLM model returned trailing data after JSON; salvaged first object"
        )
        if not redact:
            _trace(_trace_epoch if epoch is None else epoch,
                   f"TRAILING after salvaged JSON: {stripped[end:][:500]!r}")
    if not isinstance(obj, dict):
        raise llm_compatible.InvalidCompletionError
    return obj


def _complete(
    endpoint: llm_compatible.ClassifierEndpoint | None,
    system: str | None,
    text: str,
    *,
    image_png: bytes | None = None,
    thinking: str | None = None,
    model: str | None = None,
    cache: bool = False,
    timeout: float | None = None,
    slots=None,
) -> tuple[str, tuple[int, int, int, float]]:
    # A `timeout` other than the panes' (the client's own) moves the overall deadline too.
    deadline = timeout and timeout + 10
    if endpoint is not None:
        def priced(in_tok, cached, out_tok):
            return in_tok, cached, out_tok, (
                in_tok * _COMPAT_IN_PER_M + out_tok * _COMPAT_OUT_PER_M) / 1e6
        try:
            answer, usage = _with_deadline(partial(
                llm_compatible.complete, endpoint, system, text, image_png=image_png,
                timeout=timeout or _TIMEOUT_MS / 1000,
            ), endpoint.api, deadline, slots)
        except llm_compatible.InvalidCompletionError as e:
            e.usage = e.usage and priced(*e.usage)
            raise
        return answer, priced(*usage)
    types = genai_types()
    parts = [text]
    if image_png is not None:
        parts.append(types.Part.from_bytes(data=image_png, mime_type="image/png"))
    config = {"temperature": 0.0}
    if system is not None:
        config.update(system_instruction=system, response_mime_type="application/json",
                      thinking_config=_thinking_config(thinking, types))
    if timeout:
        config["http_options"] = types.HttpOptions(timeout=int(timeout * 1000))
    resp = _generate(model=model or _MODEL, contents=parts, cache=cache,
                     config=types.GenerateContentConfig(**config), deadline=deadline,
                     slots=slots)
    answer = resp.text
    usage = _tokens_cost(resp, model)
    if not isinstance(answer, str) or not answer.strip():
        e = llm_compatible.InvalidCompletionError()
        e.usage = usage  # billed all the same: all of it thought, say
        raise e
    return answer, usage


def _ask(endpoint, system: str | None, text: str, epoch: int | None = None, *,
         image_png: bytes | None = None, thinking: str | None = None, cache: bool = False):
    """(answer, usage): the parsed object under a system prompt, else one plain line."""
    answer, usage = _complete(endpoint, system, text, image_png=image_png, thinking=thinking,
                              cache=cache)
    if system is None:
        return answer.strip()[:200], usage
    if endpoint is not None and endpoint.api == "anthropic":
        answer = _unwrap_json_fence(answer)
    try:
        return _parse_json(answer, epoch), usage
    except ValueError as e:  # billed all the same: the caller records it
        e.usage = usage
        raise


def _success(t0: float) -> None:
    with _backoff_lock:
        if _backoff["armed"] < t0:
            _backoff.update(delay=0.0, until=0.0)
            last_error["msg"] = None


def _failure(exc: Exception, t0: float, backend: str, kind: str, epoch: int) -> str:
    msg = _handle_llm_error(exc, t0, backend)
    last_error["msg"] = msg
    _totals["errors"] += 1
    _metrics.info(json.dumps({"ts": time.time(), "kind": kind, "provider": backend, "error": msg}))
    _trace(epoch, f"{kind} provider={backend} latency={time.time() - t0:.3f}s error={msg}")
    return msg


def _unwrap_json_fence(text: str) -> str:
    """Drop one surrounding ```json fence. Messages has no JSON mode, and a fenced
    object otherwise fails every parse. Anything that is not the whole reply stays."""
    stripped = text.strip()
    first, sep, rest = stripped.partition("\n")
    if not sep or first.strip().lower() not in ("```", "```json"):
        return text
    body = rest.rstrip()
    if not body.endswith("```"):
        return text
    return body[:-3].strip()


_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high"})


def _thinking(thinking: str | None) -> str:
    """`thinking`, else TMUXRC_LLM_THINKING, else "" (none): resolved before a call, so its
    capture names the setting and a replay never inherits a different environment's."""
    return os.environ.get("TMUXRC_LLM_THINKING", "") if thinking is None else thinking


def _thinking_config(thinking: str | None, types):
    """A Gemini thinking level from `thinking`, else TMUXRC_LLM_THINKING; unset sends none.
    No zero budget: Google warns it can fail Gemini 3 calls, and minimal is the floor."""
    raw = os.environ.get("TMUXRC_LLM_THINKING") if thinking is None else thinking
    val = (raw or "").strip().lower()
    if val in _THINKING_LEVELS:
        return types.ThinkingConfig(thinking_level=val)
    if val:
        logger.warning("Ignoring unknown thinking setting %r", raw)
    return None


def classify_text(
    system: str,
    text: str,
    image_png: bytes | None = None,
    changed: bool = True,
    pane_uid: str = "",
    pane_label: str = "",
    kind: str = "eval",
    thinking: str | None = None,
    epoch: int | None = None,
) -> dict | None:
    """Send pane text (and optionally a screenshot) to the classifier. Returns the parsed
    dict, or None on any failure (caller falls back). `changed` and the pane's stable
    `pane_uid`/`pane_label` pass through to the benchmark record. `thinking` caps a
    thinking model's effort on the Gemini route; a compatible endpoint ignores it. `epoch`
    (trace_epoch) dates text gathered earlier, so a clear since then keeps it out of the logs."""
    if os.environ.get("TMUXRC_NO_LLM") == "1":
        return None
    wait, t0 = _admit()
    if wait > 0:
        # Rate-limited: skip the call entirely (no tokens burned, no telemetry — nothing
        # happened). The UI still shows why cards are degrading via last_error.
        last_error["msg"] = f"{_backoff['reason']} — retrying in {wait:.0f}s"
        return None
    # Which pane, and which exact payload: the tail alone is the same auto-mode trailer on
    # every call, so it can't tell one call from another or spot a resend.
    # The uid too: split panes share a window label.
    epoch = trace_epoch() if epoch is None else epoch
    thinking = _thinking(thinking)
    who = pane_label
    backend, model, usage = "configuration", None, None
    try:
        endpoint = llm_compatible.classifier_endpoint()
        backend, model = (endpoint.api, endpoint.model) if endpoint else (provider(), _MODEL)
        who = f"{pane_label} {pane_uid} {hashlib.sha256(text.encode()).hexdigest()[:12]}"
        result, usage = _ask(endpoint, system, text, epoch, image_png=image_png, thinking=thinking,
                             cache=kind == "parse")
        _trace(epoch, f"IN{'+img' if image_png else ''} [{who}]: {text[-500:]!r}",
               f"OUT: {json.dumps(result)}")
    except Exception as e:  # noqa: BLE001 - parse pass must never break the watcher
        _trace(epoch, f"ERROR on IN [{who}]: {text[-500:]!r}")
        usage = usage or getattr(e, "usage", None)
        if usage:  # an answer that would not parse was still billed
            _record(usage, backend, model, kind)
        msg = _failure(e, t0, backend, kind, epoch)
        if model is not None:
            _emit(
                text, None, time.time() - t0, usage, changed, pane_uid, pane_label, msg,
                kind, backend, model,
            )
        return None
    _record(usage, backend, model, kind)
    if image_png is None:  # a screenshot call can't be replayed from text
        _capture(epoch, kind, endpoint, model, system, text, thinking, result, usage)
    _trace(epoch, f"{kind} provider={backend} latency={time.time() - t0:.3f}s ok")
    _emit(
        text, result, time.time() - t0, usage, changed, pane_uid, pane_label, None,
        kind, backend, model,
    )
    _success(t0)
    return result


def ask(system: str, text: str, *, kind: str, model: str | None = None,
        thinking: str | None = None, timeout: float | None = None) -> dict:
    """One call a person asked for, on `model` (one of _RATES, else the panes'; a compatible
    endpoint answers with its own): the parsed object, else a ValueError saying why. Unlike
    classify_text's, its failures are told to who asked: they say nothing of the panes' model,
    so they neither pause the panes' calls nor show as theirs, and a pause of those does not
    stop it. `timeout`: a long input may need longer than a pane read."""
    t0, epoch = time.time(), trace_epoch()
    backend, used, usage = "configuration", model, None
    try:
        endpoint = llm_compatible.classifier_endpoint()
        backend, used = (endpoint.api, endpoint.model) if endpoint else (provider(),
                                                                         model or _MODEL)
        answer, usage = _complete(endpoint, system, text, thinking=thinking, model=model,
                                  timeout=timeout, slots=_ask_slots)
        if endpoint is not None and endpoint.api == "anthropic":
            answer = _unwrap_json_fence(answer)
        result, msg = _parse_json(answer, epoch, redact=True), None
    except Exception as e:  # noqa: BLE001 - whatever it was, the person is told
        # At 0: before any pause, so none. Private: its words are a person's pages, not the
        # pane text the logs are for, and an unknown error's text may echo them.
        result, msg = None, _handle_llm_error(e, 0, backend, private=True)
        usage = usage or getattr(e, "usage", None)
    if usage:  # an answer of no use was still billed
        _record(usage, backend, used, kind)
    if msg:
        _totals["errors"] += 1
        _metrics.info(json.dumps(
            {"ts": time.time(), "kind": kind, "provider": backend, "error": msg}))
    _trace(epoch, f"{kind} provider={backend} latency={time.time() - t0:.3f}s {msg or 'ok'}")
    _emit("", None, time.time() - t0, usage, changed=True, pane_uid="", pane_label="",
          error=msg, kind=kind, backend=backend, model=used)
    if msg:
        raise ValueError(msg)
    return result


def summarize_events(event_texts: list[str]) -> str | None:
    """One-line summary of a burst of activity events (for the idle collapse)."""
    if not event_texts:
        return None
    joined = "\n".join(f"- {t}" for t in event_texts[-60:])
    return one_sentence("Summarize this burst of terminal activity in ONE short sentence "
                        f"(what was accomplished, past tense):\n{joined}")


def one_sentence(prompt: str, kind: str = "summary") -> str | None:
    """The model's one-line answer to `prompt` as plain text, or None on failure. Cheap: no
    schema, tiny output. `kind` names the feature in the metrics log and the replay capture."""
    if os.environ.get("TMUXRC_NO_LLM") == "1":
        return None
    wait, t0 = _admit()
    # The line after the rate-limit return is where a compatible endpoint names its
    # backend. The suffix stays here, still before that return, so both edits apply.
    prompt += summary_language_prompt("the sentence")
    if wait > 0:
        return None  # skip while rate-limited — same gate as classify_text
    epoch = trace_epoch()
    backend = "configuration"
    try:
        endpoint = llm_compatible.classifier_endpoint()
        backend, model = (endpoint.api, endpoint.model) if endpoint else (provider(), _MODEL)
        answer, usage = _ask(endpoint, None, prompt, thinking=(thinking := _thinking(None)))
    except Exception as e:  # noqa: BLE001
        if billed := getattr(e, "usage", None):
            _record(billed, backend, model, kind)
        _failure(e, t0, backend, kind, epoch)
        return None
    _record(usage, backend, model, kind)
    _capture(epoch, kind, endpoint, model, None, prompt, thinking, answer, usage)
    _trace(epoch, f"{kind} provider={backend} latency={time.time() - t0:.3f}s ok")
    _success(t0)
    return answer


def rates(model: str | None = None) -> tuple[float, float]:
    """USD per 1M tokens, in and out, of a `model` a call named, now; with none, _MODEL's."""
    listed = list_price(model or _MODEL)
    if model is not None:  # a model named is at its own list price, never the parser's
        return listed
    return (listed[0] if _IN_PER_M is None else _IN_PER_M,
            listed[1] if _OUT_PER_M is None else _OUT_PER_M)


def _tokens_cost(resp, model: str | None = None) -> tuple[int, int, int, float]:
    """(in_tokens, cached_tokens, out_tokens, cost) off `model`'s response — one source of
    truth for how usage comes off the wire, shared by _record (running totals) and _emit
    (telemetry). prompt_token_count INCLUDES cached tokens, which bill at 10% of list —
    cost must subtract them or a cache hit looks as expensive as a miss."""
    u = getattr(resp, "usage_metadata", None)
    in_tok = getattr(u, "prompt_token_count", 0) or 0
    cached = getattr(u, "cached_content_token_count", 0) or 0
    # Thinking is billed as output, and a thinking model spends most of its output there.
    out_tok = (getattr(u, "candidates_token_count", 0) or 0) + (
        getattr(u, "thoughts_token_count", 0) or 0)
    per_in, per_out = rates(model)
    cost = ((in_tok - cached) + cached * 0.1) / 1e6 * per_in + out_tok / 1e6 * per_out
    return in_tok, cached, out_tok, cost


def _log_usage(kind: str, backend: str, model: str, usage) -> None:
    in_tok, cached, out_tok, cost = usage
    _metrics.info(json.dumps({
        "ts": time.time(), "kind": kind, "provider": backend, "model": model,
        "in": in_tok, "cached": cached, "out": out_tok, "cost": cost,
    }))


def _record(usage, backend: str, model: str, kind: str, *, call: bool = True) -> None:
    """Update running totals and append a metrics line. Best-effort — metering must
    never break a parse. `call`: False for a charge no request made (cache storage)."""
    try:
        in_tok, _cached, out_tok, cost = usage
        _totals["calls"] += call
        _totals["in_tokens"] += in_tok
        _totals["out_tokens"] += out_tok
        _totals["cost"] += cost
        _log_usage(kind, backend, model, usage)
    except Exception:  # noqa: BLE001
        pass


def _emit(  # noqa: PLR0913, PLR0917 - one argument per field of the benchmark record
    text: str,
    result: dict | None,
    latency: float,
    usage,
    changed: bool,
    pane_uid: str,
    pane_label: str,
    error: str | None,
    kind: str,
    backend: str,
    model: str,
) -> None:
    """Adapt a classifier call to the OTLP benchmark record. Best-effort. TTFT isn't
    exposed by the non-streaming call, so it's left None (a streaming path can fill it)."""
    try:
        in_tok, cached, out_tok, cost = usage or (0, 0, 0, 0.0)
        emit_parse(
            model=model,
            provider=backend,
            pane_uid=pane_uid,
            pane_label=pane_label,
            pane_text=text,
            output=result,
            latency=latency,
            ttft=None,
            in_tokens=in_tok,
            cached_tokens=cached,
            out_tokens=out_tok,
            cost=cost,
            activity=(result or {}).get("activity"),
            changed=changed,
            error=error,
            kind=kind,
        )
    except Exception:  # telemetry must never break a parse
        logger.debug("telemetry emit failed", exc_info=True)  # visible, but never fatal


# Last LLM failure reason (or None if the last call succeeded), surfaced to the UI.
last_error: dict = {"msg": None}
