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
from typing import NamedTuple

from . import llm_compatible
from .telemetry import emit_parse

# config sorts above telemetry, on lines the compatible-endpoint client also fills in.
from .config import metrics_log, summary_language_prompt  # isort: skip

logger = logging.getLogger(__name__)


@cache
def genai_types():
    """The google.genai `types` module, imported on first use and cached.

    Importing google.genai costs ~0.9s, which `import openbus.server` and every tool that
    imports this module would otherwise pay for a dependency most of them never touch. The
    daemon calls this once at startup when parsing goes to Google, so the freeze there
    covers the library (server.lifespan); everyone else pays on first use. One accessor
    rather than a deferred import in every function that needs a Schema or a Blob."""
    from google.genai import types  # noqa: PLC0415 - the whole point of this function

    return types


# Gemini 3.1 Flash Lite — cheap/fast, strong at reading terminal text & screenshots.
# Override with TMUXRC_GEMINI_MODEL if a newer flash-lite ships.
DEFAULT_MODEL = "gemini-3.1-flash-lite"
_MODEL = os.environ.get("TMUXRC_GEMINI_MODEL", DEFAULT_MODEL)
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
DEFAULT_RATES = _RATES[DEFAULT_MODEL][-1][1:]  # the default model's list price (llm_replay)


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


class Usage(NamedTuple):
    """One call's tokens (`in_tok` includes `cached`) and cost. `unpriced`: it spent tokens of a
    sort with no price, so the cost is short."""

    in_tok: int
    cached: int
    out_tok: int
    cost: float
    unpriced: bool = False


def _unpriced(in_tok: int, out_tok: int, per_in: float, per_out: float, *,
              named: bool = False) -> bool:
    """Whether tokens were spent at no price. A $0 the environment sets is one, except for a
    model the call `named`, whose price it doesn't set."""
    return bool((in_tok and not per_in and (named or _IN_PER_M is None))
                or (out_tok and not per_out and (named or _OUT_PER_M is None)))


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
                      provider: str, model: str, unpriced: bool = False,
                      kind: str = "live") -> None:
    """Fold one Live Mode session's cumulative usage into the running totals (called once
    at session end with the session's totals). Best-effort — metering never breaks a
    session."""
    try:
        _live_totals["sessions"] += 1
        _live_totals["in_tokens"] += in_tokens
        _live_totals["out_tokens"] += out_tokens
        _live_totals["cost"] += cost
        if in_tokens or out_tokens or cost:  # one that never connected is no sample of the cost
            _log_usage(kind, provider, model,
                       Usage(in_tokens, cached, out_tokens, cost, unpriced))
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
    """Where a call goes, so a replay can go to the same place. A URL is hashed: a gateway's
    may carry a credential, which has no place in the capture."""
    def hashed(url: str) -> str:
        return url and hashlib.sha256(url.encode()).hexdigest()[:16]

    if endpoint is not None:
        return f"{endpoint.api}:{hashed(endpoint.base_url.geturl())}"
    if provider() == "vertex":
        return (f"vertex:{os.environ['GOOGLE_CLOUD_PROJECT']}:"
                f"{os.environ.get('VERTEX_AI_REGION_GEMINI', 'global')}:"
                f"{hashed(os.environ.get('GOOGLE_VERTEX_BASE_URL', ''))}")
    # The SDK's own overrides, both.
    return f"gemini-api:{hashed(os.environ.get('GOOGLE_GEMINI_BASE_URL', ''))}"


def _vet(fd: int, path: str, flags: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):  # a FIFO would hand the text to its reader
        raise OSError(f"{path} is not a regular file")
    if flags & (os.O_WRONLY | os.O_RDWR):
        os.fchmod(fd, 0o600)  # a file that already existed kept its own mode
    elif info.st_uid != os.geteuid() or info.st_mode & 0o022:
        # A reader leaves the mode alone, and sends on what it reads: only the user's words.
        raise OSError(f"{path} belongs to, or can be written by, another user")


def _owner_only(path: str, flags: int) -> int:
    # Nonblocking: opening a FIFO planted at the path would wait for a reader, lock held.
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _vet(fd, path, flags)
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
    """generate_content under the overall deadline (see _DEADLINE_S)."""
    return _with_deadline(lambda: _client().models.generate_content(**kwargs), "vertex", deadline,
                          slots)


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


# Explicit Vertex/Gemini context caching (see docs/design/llm-caching.md). Implicit prefix
# caching misses on parser calls (~0% hit rate), whereas an explicit CachedContent holding
# the system prompt gets deterministic 90%-discounted hits. Only prompts >= _CACHE_MIN_CHARS
# (~4k tokens, Gemini 3.x minimum) and seen >= _CACHE_MIN_HITS times within
# _CACHE_HIT_WINDOW_S are cached, starting at a 10m TTL and extending to full TTL on active
# refresh. Create/update runs on a bounded background worker pool isolated from _slots so
# caching never adds latency to pane reads or starves generation calls.
_CACHE_DISABLED = frozenset({"0", "false", "off", "no"})
_CACHE_MIN_CHARS = 16_000
_CACHE_DEFAULT_TTL_S = 1800
_CACHE_INITIAL_TTL_S = 600
_CACHE_MARGIN_S = 120
_CACHE_MIN_HITS = 3
_CACHE_HIT_WINDOW_S = 600
_CACHE_RENEW_WINDOW_S = 240
_CACHE_RETRY_PERM_S = 3600
_CACHE_RETRY_TEMP_S = 300
_CACHE_MAX_WORKERS = 4
_cache_slots = threading.BoundedSemaphore(_CACHE_MAX_WORKERS)
_bad_ttl_warned: str | None = None
_BOOTTIME = getattr(time, "CLOCK_BOOTTIME", None)


def _cache_now() -> float:
    """Monotonic clock that advances across host suspend (Linux CLOCK_BOOTTIME), so cache
    expiry bounds stay aligned with Gemini's server clock across host sleep."""
    return time.clock_gettime(_BOOTTIME) if _BOOTTIME is not None else time.monotonic()


class _CacheEntry:
    __slots__ = (
        "ambiguous_update",
        "cached_hits",
        "hits",
        "inflight",
        "live",
        "probe_retry_after",
        "retry_after",
        "server_expire",
        "used",
    )

    def __init__(self) -> None:
        self.live: tuple[str, float, float] | None = None  # (name, safe_until, max_until)
        self.used = False                           # True once current live cache served a call
        self.inflight = False                       # True while background create/update/probe runs
        self.ambiguous_update: float | None = None  # pre-bump orig_max_until after timeout/5xx
        self.server_expire: float | None = None     # last confirmed server expire_time timestamp
        self.retry_after: float | None = None
        self.probe_retry_after = 0.0                # throttles caches.get() without blocking create
        self.hits: list[float] = []                 # last <= _CACHE_MIN_HITS request stamps
        self.cached_hits: list[float] = []          # last <= _CACHE_MIN_HITS cached read stamps


_cache_lock = threading.Lock()  # guards only in-memory cache state; never held across I/O
_prompt_caches: dict[tuple[str, str, str, str, str], _CacheEntry] = {}
_cache_workers: set[threading.Thread] = set()


def _clear_prompt_caches() -> None:
    with _cache_lock:
        _prompt_caches.clear()


def _wait_prompt_caches(timeout: float = 5.0) -> None:
    """Wait for any in-flight background cache workers to finish (for deterministic tests)."""
    with _cache_lock:
        workers = list(_cache_workers)
    for worker in workers:
        worker.join(timeout)


def _cache_enabled() -> bool:
    return os.environ.get("TMUXRC_LLM_CACHE", "").strip().lower() not in _CACHE_DISABLED


def _cache_ttl_s() -> int:
    global _bad_ttl_warned  # noqa: PLW0603 - warn once per distinct invalid env value
    raw = (os.environ.get("TMUXRC_LLM_CACHE_TTL_S") or "").strip()
    if not raw:
        return _CACHE_DEFAULT_TTL_S
    try:
        return max(60, int(raw))
    except ValueError:
        if _bad_ttl_warned != raw:
            _bad_ttl_warned = raw
            logger.warning(
                "Ignoring invalid TMUXRC_LLM_CACHE_TTL_S=%r; using %ds",
                raw, _CACHE_DEFAULT_TTL_S,
            )
        return _CACHE_DEFAULT_TTL_S


def _cache_key(model: str, system: str) -> tuple[str, str, str, str, str]:
    dest = provider()
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "") if dest == "vertex" else ""
    location = os.environ.get("VERTEX_AI_REGION_GEMINI", "global") if dest == "vertex" else ""
    return dest, project, location, model, hashlib.sha256(system.encode()).hexdigest()


def _error_code(exc: BaseException) -> int | None:
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


def _note_cache_failure(
    entry: _CacheEntry, exc: Exception, op: str, *, min_cooldown: int = 0,
) -> None:
    code = _error_code(exc)
    base = _CACHE_RETRY_PERM_S if code in (400, 403, 404, 501) else _CACHE_RETRY_TEMP_S
    cooldown = max(base, min_cooldown)
    now = _cache_now()
    with _cache_lock:
        entry.retry_after = max(entry.retry_after or 0.0, now + cooldown)
        remaining = round(max(0.0, entry.retry_after - now))
        keep_live = op == "update" and entry.live is not None and now < entry.live[1]
    effect = (
        "pausing renewal (keeping live cache until expiry)"
        if keep_live else "falling back uncached"
    )
    logger.warning(
        "Prompt cache %s failed (%s); %s for %ds", op, str(exc)[:120], effect, remaining,
    )


def _delete_cache_best_effort(caches, name: str) -> None:
    if (delete := getattr(caches, "delete", None)) is not None:
        with suppress(Exception):
            delete(name=name)


def _warm_cache_auth(client) -> None:
    """Refresh Vertex ADC credentials before stamping t_send so a slow token refresh does
    not widen the [t_send, t_recv] expiry uncertainty interval."""
    api = getattr(client, "_api_client", None)
    if api is None or not getattr(api, "vertexai", False) or getattr(api, "api_key", None):
        return
    token_fn = getattr(api, "_access_token", None)
    if callable(token_fn):
        token_fn()


def _note_probe_failure(entry: _CacheEntry, exc: Exception, *, permanent: bool = False) -> None:
    """Throttle read-only caches.get() probes without touching entry.retry_after so failed
    probes never delay new cache creation once max_until elapses."""
    code = _error_code(exc)
    cooldown = (
        _CACHE_RETRY_PERM_S if (permanent or code in (400, 403, 404, 501))
        else _CACHE_RETRY_TEMP_S
    )
    now = _cache_now()
    with _cache_lock:
        entry.probe_retry_after = max(entry.probe_retry_after, now + cooldown)
        remaining = round(max(0.0, entry.probe_retry_after - now))
    logger.warning(
        "Prompt cache probe failed (%s); pausing probe for %ds", str(exc)[:120], remaining,
    )


def _timestamp(val) -> float | None:
    ts = getattr(val, "timestamp", None)
    return ts() if callable(ts) else None


def _cache_expiry(
    res, ttl: int, t_send: float, t_recv: float,
) -> tuple[float | None, float, float]:
    """Return (server_expire_ts, safe_until, max_until) monotonic bounds.

    Because Gemini executed the create/update at some instant in [t_send, t_recv], its
    true expiry lies in [t_send + remaining, t_recv + remaining]. Reads stop at
    safe_until (never hitting an expired cache), while replacements wait until max_until
    (never buying a duplicate cache while the old one could still be alive)."""
    exp_ts = _timestamp(getattr(res, "expire_time", None))
    orig_ts = _timestamp(getattr(res, "update_time", None) or getattr(res, "create_time", None))
    remaining = max(0.0, exp_ts - orig_ts) if exp_ts is not None and orig_ts is not None else ttl
    return exp_ts, t_send + remaining, t_recv + remaining


def _record_stamp(stamps: list[float], now: float) -> list[float]:
    cutoff = now - _CACHE_HIT_WINDOW_S
    kept = [t for t in stamps if t > cutoff]
    kept.append(now)
    return kept[-_CACHE_MIN_HITS:]


def _mark_cache_used(entry: _CacheEntry, cache_name: str) -> None:
    now = _cache_now()
    with _cache_lock:
        if entry.live is not None and entry.live[0] == cache_name:
            entry.used = True
            entry.cached_hits = _record_stamp(entry.cached_hits, now)


def _evict_cache(entry: _CacheEntry, cache_name: str, *, permanent: bool = False) -> None:
    """Compare-and-clear an evicted cache. Permanent errors get a 1h cooldown; a fresh cache
    rejected before its first successful use gets a 5m cooldown to stop create→404 loops."""
    with _cache_lock:
        was_used = True
        if entry.live is not None and entry.live[0] == cache_name:
            was_used = entry.used
            entry.live = None
            entry.used = False
            entry.ambiguous_update = None
            entry.server_expire = None
            entry.probe_retry_after = 0.0
            entry.cached_hits.clear()
        cooldown = (
            _CACHE_RETRY_PERM_S if permanent
            else (_CACHE_RETRY_TEMP_S if not was_used else 0.0)
        )
        if cooldown > 0:
            until = _cache_now() + cooldown
            entry.retry_after = max(entry.retry_after or 0.0, until)


def _is_cache_error(exc: Exception) -> tuple[bool, bool]:
    """(is_cache_error, is_permanent) for a generate_content failure using cached_content."""
    code = _error_code(exc)
    status = (getattr(exc, "status", None) or "").upper()
    msg = str(exc)
    low = msg.lower()
    if code == 404 or status == "NOT_FOUND" or "NOT_FOUND" in msg:
        return True, False
    if code == 400 and "cache" in low:
        return True, ("expired" not in low and "not found" not in low)
    if (code == 403 or status == "PERMISSION_DENIED" or "PERMISSION_DENIED" in msg) and (
        "cached" in low or "cachedcontent" in low
    ):
        return True, True
    return False, False


def _run_cache_worker(
    entry: _CacheEntry,
    model: str,
    system: str,
    types,
    ttl: int,
    target_name: str | None,
    slots: threading.BoundedSemaphore,
    *,
    probe: bool = False,
) -> None:
    try:
        try:
            client = _client()
            caches = getattr(client, "caches", None)
        except Exception:  # noqa: BLE001 - _generate surfaces any client config error
            return
        if caches is None:
            return

        if probe and target_name is not None:
            get_fn = getattr(caches, "get", None)
            if not callable(get_fn):
                _note_probe_failure(entry, RuntimeError("caches.get unavailable"), permanent=True)
                return
            try:
                _warm_cache_auth(client)
                fetched = get_fn(name=target_name)
            except Exception as e:  # noqa: BLE001 - 404 confirms gone; other errors hold
                code = _error_code(e)
                status = (getattr(e, "status", None) or "").upper()
                if not (code == 404 or status == "NOT_FOUND" or "NOT_FOUND" in str(e)):
                    _note_probe_failure(entry, e)
                    return
                logger.warning("Prompt cache probe confirmed expired (%s)", str(e)[:120])
                # Cache is confirmed dead: fall through to recreate at short initial TTL.
                ttl = min(ttl, _CACHE_INITIAL_TTL_S)
            else:
                new_expire = _timestamp(getattr(fetched, "expire_time", None))
                unconfirmable = False
                with _cache_lock:
                    if (entry.live is None or entry.live[0] != target_name
                            or entry.ambiguous_update is None):
                        return
                    if new_expire is None or entry.server_expire is None:
                        unconfirmable = True
                    else:
                        orig_max_until = entry.ambiguous_update
                        old_safe_until = entry.live[1]
                        delta = new_expire - entry.server_expire
                        if delta > 0:
                            entry.live = (
                                target_name,
                                old_safe_until + delta,
                                orig_max_until + delta,
                            )
                            entry.server_expire = new_expire
                        else:
                            entry.live = (target_name, old_safe_until, orig_max_until)
                        entry.ambiguous_update = None
                        entry.probe_retry_after = 0.0
                if unconfirmable:
                    _note_probe_failure(
                        entry, RuntimeError("caches.get missing expire_time"), permanent=True,
                    )
                return

        ttl_str = f"{ttl}s"
        if not probe and target_name is not None:
            update_sent = False
            try:
                _warm_cache_auth(client)
                t_send = _cache_now()
                update_sent = True
                updated = caches.update(
                    name=target_name,
                    config=types.UpdateCachedContentConfig(ttl=ttl_str),
                )
                t_recv = _cache_now()
                server_exp, safe_until, max_until = _cache_expiry(updated, ttl, t_send, t_recv)
                discarded = False
                with _cache_lock:
                    if entry.live is not None and entry.live[0] == target_name:
                        entry.live = (target_name, safe_until, max_until)
                        entry.server_expire = server_exp
                        entry.ambiguous_update = None
                        entry.probe_retry_after = 0.0
                    else:
                        discarded = True
                if discarded:
                    _delete_cache_best_effort(caches, target_name)
                return
            except Exception as e:  # noqa: BLE001 - recreate only on 404 / NOT_FOUND
                code = _error_code(e)
                status = (getattr(e, "status", None) or "").upper()
                if not (code == 404 or status == "NOT_FOUND" or "NOT_FOUND" in str(e)):
                    is_ambiguous = update_sent and (code is None or code >= 500) and code != 501
                    if is_ambiguous:
                        # Server may have already extended TTL before the timeout/5xx: keep
                        # safe_until conservative for reads, bump max_until to avoid dups.
                        possible_until = _cache_now() + ttl
                        with _cache_lock:
                            if entry.live is not None and entry.live[0] == target_name:
                                orig_max = entry.live[2]
                                entry.live = (
                                    target_name,
                                    entry.live[1],
                                    max(orig_max, possible_until),
                                )
                                entry.ambiguous_update = orig_max
                    _note_cache_failure(entry, e, "update")
                    return
                logger.warning("Prompt cache update failed (%s)", str(e)[:120])

        try:
            create_config = types.CreateCachedContentConfig(
                system_instruction=system, ttl=ttl_str,
            )
            _warm_cache_auth(client)
        except Exception as e:  # noqa: BLE001 - cache failure must never break a parse
            _note_cache_failure(entry, e, "create")
            return

        with _cache_lock:
            paused = entry.retry_after is not None and _cache_now() < entry.retry_after
            if target_name is not None:
                evicted = entry.live is None or entry.live[0] != target_name
                if not evicted:
                    entry.live = None
                    entry.used = False
                    entry.ambiguous_update = None
                    entry.server_expire = None
                    entry.probe_retry_after = 0.0
                    entry.cached_hits.clear()
                if paused or evicted:
                    return
            elif paused:
                return

        create_sent = False
        t_send = _cache_now()
        try:
            create_sent = True
            created = caches.create(model=model, config=create_config)
            t_recv = _cache_now()
        except Exception as e:  # noqa: BLE001 - cache failure must never break a parse
            code = _error_code(e)
            is_ambiguous = create_sent and (code is None or code >= 500) and code != 501
            _note_cache_failure(entry, e, "create", min_cooldown=ttl if is_ambiguous else 0)
            return
        name = getattr(created, "name", None)
        if not name:
            _note_cache_failure(entry, RuntimeError("cache create returned no name"), "create")
            return
        server_exp, safe_until, max_until = _cache_expiry(created, ttl, t_send, t_recv)
        discarded = False
        with _cache_lock:
            if entry.retry_after is None or _cache_now() >= entry.retry_after:
                entry.live = (name, safe_until, max_until)
                entry.used = False
                entry.ambiguous_update = None
                entry.server_expire = server_exp
                entry.probe_retry_after = 0.0
                entry.cached_hits.clear()
            else:
                discarded = True
        if discarded:
            _delete_cache_best_effort(caches, name)
    finally:
        with _cache_lock:
            entry.inflight = False
            _cache_workers.discard(threading.current_thread())
        slots.release()


def _spawn_cache_worker(
    entry: _CacheEntry,
    model: str,
    system: str,
    types,
    ttl: int,
    target_name: str | None,
    *,
    probe: bool = False,
) -> None:
    """Start at most one background worker for `entry`, bounded by `_cache_slots`.
    Caller holds `_cache_lock` and has verified `not entry.inflight`."""
    slots = _cache_slots
    if not slots.acquire(blocking=False):
        return
    entry.inflight = True
    worker = threading.Thread(
        target=_run_cache_worker,
        args=(entry, model, system, types, ttl, target_name, slots),
        kwargs={"probe": probe},
        daemon=True,
        name="vertex-cache",
    )
    _cache_workers.add(worker)
    try:
        worker.start()
    except RuntimeError:
        _cache_workers.discard(worker)
        entry.inflight = False
        slots.release()


def _get_prompt_cache(model: str, system: str, types) -> tuple[_CacheEntry | None, str | None]:
    """Return (entry, cached_content_name) immediately without blocking on network I/O.

    Cache creation and TTL refresh run asynchronously on `_cache_slots` (isolated from
    `_slots`). Never raises and never arms the global `_backoff`."""
    if len(system) < _CACHE_MIN_CHARS or not _cache_enabled():
        return None, None
    key = _cache_key(model, system)
    full_ttl = _cache_ttl_s()
    initial_ttl = min(full_ttl, _CACHE_INITIAL_TTL_S)
    margin = min(_CACHE_MARGIN_S, initial_ttl / 3)
    renew_window = min(_CACHE_RENEW_WINDOW_S, initial_ttl / 2)
    now = _cache_now()

    with _cache_lock:
        entry = _prompt_caches.get(key)
        if entry is None:
            entry = _CacheEntry()
            _prompt_caches[key] = entry

        entry.hits = _record_stamp(entry.hits, now)

        in_cooldown = entry.retry_after is not None and now < entry.retry_after
        live = entry.live
        if live is not None and now < live[1]:
            if now >= live[1] - margin and not entry.inflight and not in_cooldown:
                renew_cutoff = now - renew_window
                entry.cached_hits = [t for t in entry.cached_hits if t > renew_cutoff]
                if len(entry.cached_hits) >= _CACHE_MIN_HITS:
                    _spawn_cache_worker(entry, model, system, types, full_ttl, live[0])
            return entry, live[0]

        if entry.inflight:
            return entry, None
        if live is not None and now < live[2]:
            # Inside [safe_until, max_until): never serve a potentially-expired cache or buy
            # a blind duplicate. After an ambiguous update timeout's cooldown, probe read-only
            # via caches.get to restore an extended cache or confirm 404.
            probe_ready = not in_cooldown and now >= entry.probe_retry_after
            if (entry.ambiguous_update is not None and probe_ready
                    and len(entry.hits) >= _CACHE_MIN_HITS):
                _spawn_cache_worker(entry, model, system, types, full_ttl, live[0], probe=True)
            return entry, None
        if live is not None:
            entry.live = None
            entry.used = False
            entry.ambiguous_update = None
            entry.server_expire = None
            entry.probe_retry_after = 0.0
            entry.cached_hits.clear()
        if not in_cooldown and len(entry.hits) >= _CACHE_MIN_HITS:
            _spawn_cache_worker(entry, model, system, types, initial_ttl, None)
        return entry, None


def _complete(
    endpoint: llm_compatible.ClassifierEndpoint | None,
    system: str | None,
    text: str,
    *,
    image_png: bytes | None = None,
    thinking: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    slots=None,
) -> tuple[str, Usage]:
    # A `timeout` other than the panes' (the client's own) moves the overall deadline too.
    deadline = timeout and timeout + 10
    if endpoint is not None:
        def priced(in_tok, cached, out_tok):
            return Usage(
                in_tok, cached, out_tok,
                (in_tok * _COMPAT_IN_PER_M + out_tok * _COMPAT_OUT_PER_M) / 1e6,
                _unpriced(in_tok, out_tok, _COMPAT_IN_PER_M, _COMPAT_OUT_PER_M))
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
    model_name = model or _MODEL
    config = {"temperature": 0.0}
    cache_entry, cache_name = None, None
    if system is not None:
        config.update(
            response_mime_type="application/json",
            thinking_config=_thinking_config(thinking, types),
        )
        cache_entry, cache_name = _get_prompt_cache(model_name, system, types)
        if cache_name is not None:
            config["cached_content"] = cache_name
        else:
            config["system_instruction"] = system
    if timeout:
        config["http_options"] = types.HttpOptions(timeout=int(timeout * 1000))
    try:
        resp = _generate(model=model_name, contents=parts,
                         config=types.GenerateContentConfig(**config), deadline=deadline,
                         slots=slots)
    except Exception as e:
        is_cache_err, permanent = _is_cache_error(e) if cache_name is not None else (False, False)
        if not is_cache_err or cache_entry is None or cache_name is None:
            raise
        logger.warning(
            "Prompt cache %s rejected (%s); retrying uncached", cache_name, str(e)[:120],
        )
        _evict_cache(cache_entry, cache_name, permanent=permanent)
        config.pop("cached_content", None)
        config["system_instruction"] = system
        resp = _generate(model=model_name, contents=parts,
                         config=types.GenerateContentConfig(**config), deadline=deadline,
                         slots=slots)
    else:
        if cache_entry is not None and cache_name is not None:
            _mark_cache_used(cache_entry, cache_name)
    answer = resp.text
    usage = _tokens_cost(resp, model)
    if not isinstance(answer, str) or not answer.strip():
        e = llm_compatible.InvalidCompletionError()
        e.usage = usage  # billed all the same: all of it thought, say
        raise e
    return answer, usage


def _ask(endpoint, system: str | None, text: str, epoch: int | None = None, *,
         image_png: bytes | None = None, thinking: str | None = None):
    """(answer, usage): the parsed object under a system prompt, else one plain line."""
    answer, usage = _complete(endpoint, system, text, image_png=image_png, thinking=thinking)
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


def _log_error(exc: Exception, backend: str, kind: str) -> None:
    """A failed call's metrics line: the error's type and status only. Its message may echo what
    was sent, and this log holds no pane text; the daemon's own log has the message."""
    code = getattr(exc, "status", None) if isinstance(
        exc, llm_compatible.ClassifierHTTPError) else _error_code(exc)
    _metrics.info(json.dumps({"ts": time.time(), "kind": kind, "provider": backend,
                              "error": type(exc).__name__ + (f" {code}" if code else "")}))


def _failure(exc: Exception, t0: float, backend: str, kind: str, epoch: int) -> str:
    msg = _handle_llm_error(exc, t0, backend)
    last_error["msg"] = msg
    _totals["errors"] += 1
    _log_error(exc, backend, kind)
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


def _thinking(thinking: str | None, endpoint=None) -> str:
    """The level a structured call sends: `thinking`, else TMUXRC_LLM_THINKING; "" for none, as
    a compatible `endpoint` always gets. Resolved before a call, so its capture names what was
    sent and a replay never inherits a different environment's."""
    if endpoint is not None:
        return ""
    raw = os.environ.get("TMUXRC_LLM_THINKING") if thinking is None else thinking
    val = (raw or "").strip().lower()
    if val and val not in _THINKING_LEVELS:
        logger.warning("Ignoring unknown thinking setting %r", raw)
        return ""
    return val


def _thinking_config(thinking: str | None, types):
    """A Gemini thinking level (see _thinking), or None to send none. No zero budget: Google
    warns it can fail Gemini 3 calls, and minimal is the floor."""
    level = _thinking(thinking)
    return types.ThinkingConfig(thinking_level=level) if level else None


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
    who = pane_label
    backend, model, usage = "configuration", None, None
    try:
        endpoint = llm_compatible.classifier_endpoint()
        backend, model = (endpoint.api, endpoint.model) if endpoint else (provider(), _MODEL)
        thinking = _thinking(thinking, endpoint)
        who = f"{pane_label} {pane_uid} {hashlib.sha256(text.encode()).hexdigest()[:12]}"
        result, usage = _ask(endpoint, system, text, epoch, image_png=image_png, thinking=thinking)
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
        usage, failed = usage or getattr(e, "usage", None), e
    if usage:  # an answer of no use was still billed
        _record(usage, backend, used, kind)
    if msg:
        _totals["errors"] += 1
        _log_error(failed, backend, kind)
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
        answer, usage = _ask(endpoint, None, prompt)
    except Exception as e:  # noqa: BLE001
        if billed := getattr(e, "usage", None):
            _record(billed, backend, model, kind)
        _failure(e, t0, backend, kind, epoch)
        return None
    _record(usage, backend, model, kind)
    _capture(epoch, kind, endpoint, model, None, prompt, "", answer, usage)  # sends no thinking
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


def _tokens_cost(resp, model: str | None = None) -> Usage:
    """The Usage off `model`'s response — one source of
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
    return Usage(in_tok, cached, out_tok, gemini_cost(in_tok, cached, out_tok, (per_in, per_out)),
                 _unpriced(in_tok, out_tok, per_in, per_out, named=model is not None))


def gemini_cost(in_tok: int, cached: int, out_tok: int, per_m: tuple[float, float]) -> float:
    return ((in_tok - cached) + cached * 0.1) / 1e6 * per_m[0] + out_tok / 1e6 * per_m[1]


def _log_usage(kind: str, backend: str, model: str, usage) -> None:
    u = Usage(*usage)
    _metrics.info(json.dumps({
        "ts": time.time(), "kind": kind, "provider": backend, "model": model,
        "in": u.in_tok, "cached": u.cached, "out": u.out_tok, "cost": u.cost,
        "unpriced": u.unpriced,
    }))


def _record(usage, backend: str, model: str, kind: str) -> None:
    """Update running totals and append a metrics line. Best-effort — metering must
    never break a parse."""
    try:
        in_tok, _cached, out_tok, cost = usage[:4]
        _totals["calls"] += 1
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
        in_tok, cached, out_tok, cost = usage[:4] if usage else (0, 0, 0, 0.0)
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
