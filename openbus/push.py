"""Web Push delivery for panes that are blocked on the user.

The watcher remains the source of truth.  This module only routes stable, actionable
waits to subscribed browsers and validates notification action replies against the
still-live answer contract before typing anything into tmux.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import os
import queue
import secrets
import subprocess
import tempfile
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlparse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

from . import scratch, tmux
from .classify import _host_tool, is_approval
from .config import state_dir
from .history import snoozed

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 5.0
RATE_WINDOW_SECONDS = 15 * 60.0
RATE_MAX = 3
NONCE_SECONDS = 10 * 60.0
MAX_SUBSCRIPTIONS = 16
READY_QUIET_SECONDS = 120.0  # after "Ready", a pane's Needs-you without answers says nothing new
LANDED_FRESH_SECONDS = 60.0  # a promised page that landed between two scans: still news
ASK_COOLDOWN_SECONDS = 10 * 60.0  # the same ask on a pane, under a new turn: not news yet
ANSWERED_QUIET_SECONDS = 30.0  # input from the app just went to this pane: it is being handled
DEFAULT_PUSH_HOSTS = (
    "web.push.apple.com",
    "fcm.googleapis.com",
    "updates.push.services.mozilla.com",
    ".notify.windows.com",
)


def _valid_key(value, size: int) -> bool:
    if not isinstance(value, str):
        return False
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, TypeError):
        return False
    return len(raw) == size


def _allowed_hosts() -> tuple[str, ...]:
    configured = os.environ.get("TMUXRC_PUSH_ALLOWED_HOSTS", "")
    return tuple(
        item.strip().lower() for item in configured.split(",") if item.strip()
    ) or DEFAULT_PUSH_HOSTS


def _valid_subscription(subscription) -> bool:
    if not isinstance(subscription, dict):
        return False
    endpoint = subscription.get("endpoint")
    if not isinstance(endpoint, str) or len(endpoint) > 4096:
        return False
    try:
        parsed = urlparse(endpoint)
        port = parsed.port
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    trusted_host = any(
        host == rule or (rule.startswith(".") and host.endswith(rule))
        for rule in _allowed_hosts()
    )
    keys = subscription.get("keys")
    return bool(
        parsed.scheme == "https" and host and not parsed.username and not parsed.password
        and port in (None, 443) and trusted_host and not parsed.fragment
        and isinstance(keys, dict) and _valid_key(keys.get("p256dh"), 65)
        and _valid_key(keys.get("auth"), 16)
    )


def _apple(subscription: dict) -> bool:
    return urlparse(subscription["endpoint"]).hostname == "web.push.apple.com"


def _declarative(payload: dict, subscription: dict) -> dict:
    """The payload as Declarative Web Push for an Apple relay's device whose app origin is known.
    An iOS home-screen app often never runs the worker's notificationclick for a tap (WebKit bug
    268797), so a push that leaves its address to sw.js opens the app on its last screen; a
    declarative one is opened at `navigate` by iOS itself (18.4+; older iOS hands it to sw.js
    like any push). WebKit takes only an absolute `navigate`, hence the stored origin. Safari
    shows no actions, so answering from the notification loses nothing there. A chat tap stays
    the worker's: a navigation would reload away the chat that lives in the open page."""
    origin = subscription.get("origin")
    if not origin or not _apple(subscription) or payload.get("chat"):
        return payload
    return {"web_push": 8030, "notification": {
        "title": payload["title"], "body": payload["body"], "tag": payload["tag"],
        "silent": bool(payload.get("silent")), "navigate": origin + payload["url"]}}


def default_path() -> Path:
    return state_dir() / "push.json"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _new_keys() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    # py-vapid's string form is the 32-byte P-256 scalar, base64url encoded (not PEM).
    private = _b64(key.private_numbers().private_value.to_bytes(32, "big"))
    public = _b64(key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    ))
    return private, public


class PushStore:
    """Owner-only, atomic persistence for VAPID keys and browser credentials."""

    def __init__(self, path: Path | None = None):
        self.path = path or default_path()
        self._lock = threading.Lock()
        self._data: dict | None = None

    def _load(self) -> dict:
        if self._data is not None:
            return self._data
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            private, public = _new_keys()
            data = {"private_key": private, "public_key": public, "subscriptions": [],
                    "turns": {}}
            self._data = data
            self._save()
            return data
        if (not isinstance(data, dict) or not _valid_key(data.get("private_key"), 32)
                or not _valid_key(data.get("public_key"), 65)
                or not isinstance(data.get("subscriptions"), list)):
            raise ValueError("invalid push subscription store")
        os.chmod(self.path, 0o600)
        subscriptions = [item for item in data["subscriptions"] if _valid_subscription(item)]
        changed = subscriptions != data["subscriptions"]
        data["subscriptions"] = subscriptions[-MAX_SUBSCRIPTIONS:]
        changed = changed or len(subscriptions) > MAX_SUBSCRIPTIONS
        if not isinstance(data.get("turns"), dict):  # a store from before turns were kept
            data["turns"] = {}
        self._data = data
        if changed:
            self._save()
        return data

    def _save(self) -> None:
        assert self._data is not None
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.path.parent, 0o700)
        fd, name = tempfile.mkstemp(prefix=".push-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump(self._data, out, separators=(",", ":"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(name, self.path)  # last: already 0600, so a raise means nothing landed
        except Exception:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
            raise

    def keys(self) -> tuple[str, str]:
        with self._lock:
            data = self._load()
            return data["private_key"], data["public_key"]

    def subscriptions(self) -> list[dict]:
        with self._lock:
            return [
                {"endpoint": item["endpoint"], "keys": dict(item["keys"])}
                | ({"origin": item["origin"]} if item.get("origin") else {})
                for item in self._load()["subscriptions"]
            ]

    def upsert(self, subscription: dict) -> None:
        with self._lock:
            data = self._load()
            subscriptions = [
                item for item in data["subscriptions"]
                if item.get("endpoint") != subscription["endpoint"]
            ] + [subscription]
            data["subscriptions"] = subscriptions[-MAX_SUBSCRIPTIONS:]
            self._save()

    def remove(self, endpoint: str) -> bool:
        with self._lock:
            data = self._load()
            old = data["subscriptions"]
            data["subscriptions"] = [item for item in old if item.get("endpoint") != endpoint]
            changed = len(old) != len(data["subscriptions"])
            if changed:
                self._save()
            return changed

    def told(self, turn: str | None) -> bool:
        """Was the user already told about this turn, from any pane? Two panes can show
        one agent (a tmux client inside a pane, as `scientists attach` runs, shows another
        pane), and both read its transcript's turn: one question, one notification."""
        with self._lock:
            return turn is not None and turn in self._load()["turns"].values()

    def tell(self, pane: str, turn: str | None) -> None:
        """Remember `turn` as the pane's last one the user was told about, or that ended
        without an ask. Kept across restarts: the same turn read again is not news."""
        with self._lock:
            turns = self._load()["turns"]
            if turn is not None and turns.get(pane) != turn:
                turns[pane] = turn
                self._save()

    def forget(self, pane: str) -> None:
        """Clear a pane's told-turn record so an expiring snooze can alert once more."""
        with self._lock:
            turns = self._load()["turns"]
            if pane in turns:
                turn = turns.pop(pane)
                try:
                    self._save()
                except BaseException:  # still on disk: keep it, so the next snooze retries
                    turns[pane] = turn
                    raise

    def keep(self, panes: set[str], machines: set[str] = frozenset()) -> None:
        """Forget the turns of panes gone (not in `panes`): what bounds the store. A pane of
        one of `machines` (peers out of sight) is kept: it may be there still, and its
        turn told about must not buzz again once its machine is back."""
        def kept(key: str) -> bool:
            return key in panes or key.partition(":")[0] in machines
        with self._lock:
            data = self._load()
            if not all(map(kept, data["turns"])):
                data["turns"] = {k: v for k, v in data["turns"].items() if kept(k)}
                self._save()

    def revoke_all(self) -> int:
        with self._lock:
            data = self._load()
            count = len(data["subscriptions"])
            data["subscriptions"] = []
            if count:
                self._save()
            return count


class PushSender:
    """Small, lossy worker queue: push relay trouble must never stall the watcher."""

    def __init__(self, store: PushStore):
        self.store = store
        self._queue: queue.Queue[dict | None] = queue.Queue(maxsize=16)
        self._state_lock = threading.Lock()
        self._closed = False
        # Each push a device's relay took (endpoint, tag, address, time), for an iPhone app
        # a tap brings forward without opening its address (/api/push/sent, app.js): as many
        # as a phone is likely to still be showing.
        self._delivered: deque[dict] = deque(maxlen=200)
        self._thread = threading.Thread(target=self._run, name="tmux-rc-push", daemon=True)
        self._thread.start()

    def send(self, payload: dict) -> bool:
        with self._state_lock:
            if self._closed or not self.store.subscriptions():
                return False
            try:
                self._queue.put_nowait(payload)
            except queue.Full:
                # Keep already-accepted work intact. Returning False lets PushManager
                # remove this payload's nonce and retry its still-current wait later.
                logger.warning("push queue full; deferring notification")
                return False
        return True

    def delivered(self, endpoint: str) -> list[dict]:
        """The pushes `endpoint`'s relay took, oldest first."""
        with self._state_lock:
            return [{k: v for k, v in d.items() if k != "endpoint"}
                    for d in self._delivered if d["endpoint"] == endpoint]

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._queue.put_nowait(None)
                except queue.Full:
                    return
        self._thread.join(timeout=2)

    def _run(self) -> None:
        while (payload := self._queue.get()) is not None:
            private, _ = self.store.keys()
            subscriptions = self.store.subscriptions()
            if not subscriptions:
                continue
            # One slow relay/device must not serially delay every other subscribed device.
            with ThreadPoolExecutor(
                max_workers=len(subscriptions), thread_name_prefix="tmux-rc-webpush"
            ) as pool:
                futures = [pool.submit(self._deliver, subscription, payload, private)
                           for subscription in subscriptions]
                # _deliver contains and logs endpoint-specific errors; never log an endpoint.
                sent = sum(future.result() for future in futures)
            if sent:
                # kind and silent: asks counted by kind, a silent refresh of one apart.
                logger.info("push sent to %d of %d devices: %s %r kind=%s silent=%s", sent,
                            len(subscriptions), payload.get("tag"), payload.get("title"),
                            payload.get("kind"), bool(payload.get("silent")))

    def _deliver(self, subscription: dict, payload: dict, private: str) -> bool:
        # A quiet re-send only refreshes a held ask's buttons. Safari shows none, and iOS
        # shows every push as a new banner, so on an Apple device it is the same ask again.
        if payload.get("silent") and _apple(subscription):
            return False
        try:
            _post(subscription, payload, private)
            if payload.get("url") and "chat" not in payload:  # a chat's tap is the worker's (sw.js)
                with self._state_lock:  # at once: a tap may come back before slower relays answer
                    _stamp(self._delivered, {"endpoint": subscription["endpoint"],
                                             "tag": payload.get("tag"), "url": payload["url"]})
            return True
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {404, 410}:
                self.store.remove(subscription.get("endpoint", ""))
            else:
                # Intentionally no retry: an answer prompt delayed by a relay
                # outage is stale, and draining old alerts later is worse.
                logger.warning("push delivery failed: %s", exc)
        except Exception:
            logger.warning("push delivery failed", exc_info=True)
        return False


class Fanout:
    """Several senders as one: every sender is offered every payload, and it counts as
    sent if any of them took it (a desktop with no phone subscribed still notifies)."""

    def __init__(self, *senders):
        self.senders = senders

    def send(self, payload: dict) -> bool:
        taken = [sender.send(payload) for sender in self.senders]  # every one, before any()
        return any(taken)

    def close(self) -> None:
        for sender in self.senders:
            sender.close()


def renderable_options(question: dict) -> list[tuple[int, str]]:
    options = question.get("options")
    if not isinstance(options, list):
        return []
    out = []
    for index, option in enumerate(options):
        # The row the model marks as opening the agent's own free-text field is left to
        # the composer, which is always there.
        if not isinstance(option, str) or not option.strip() or index == question.get("free_text"):
            continue
        out.append((index, option))
    return out


def _same_ask(held: tuple, same: tuple, same_screen: bool) -> bool:
    """Whether two reads hold one ask (PushService.evaluate). The model reads a heading only
    now and then, and quotes as much of it as it likes, so on one screen it says nothing;
    on a new screen, a heading other than the held one is another question."""
    return held[:4] == same[:4] and (same_screen or held[4] == same[4])


def contract(pane: dict, birth: str | None) -> tuple[str, dict | None]:
    question = pane.get("question") if isinstance(pane.get("question"), dict) else None
    value = {
        "birth": birth,
        "activity": pane.get("activity"),
        "waiting_on": pane.get("waiting_on", "user"),
        "prompt": question.get("prompt") if question else pane.get("headline"),
        # Keep the complete source array as well as the renderable indices. Menu mapping
        # depends on the original option count, including pseudo/non-string rows.
        "options": question.get("options") if question else [],
        "renderable": renderable_options(question) if question else [],
        "style": question.get("answer_style") if question else None,
        # The same "Do you want to proceed?" over a different command is a different ask:
        # a notification describing one must not approve the other.
        "context": question.get("context") if question else None,
        # Likewise "Do 1 now?" over a different row 1: the body shows the rows it names.
        "items": question.get("items") if question else None,
        "subject": question.get("subject") if question else None,
        # The body is the restatement: one that arrives late (a retried call) re-notifies.
        # An ask that only repeats the prompt is the same body, and the model drops and
        # restores such an ask between reads: hashed as itself, each read was a new ask.
        "ask": question.get("ask") if question and question.get("ask") != question.get(
            "prompt") else None,
    }
    # A key notice's keys, like its labels: a remap is a new ask. Only when set, so no
    # other question's digest moves.
    if question and question.get("keys"):
        value["keys"] = question["keys"]
    digest = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
    return digest, question


def _pane_key(pane: dict) -> str:
    """A pane across restarts: ids are recycled, so with its birth."""
    return f"{pane['pane_id']}:{pane.get('birth')}"


def held_question(watcher, pane_id: str, fingerprint: str) -> tuple[dict, str]:
    """The pane's held question and birth, only while it is still the one `fingerprint`
    (contract's digest) names: an answer tapped on one ask must never land on the next."""
    if watcher.is_stale() or not watcher.pane_parse_valid(pane_id):
        raise ValueError("pane state is temporarily unavailable")
    pane = next((dict(s) for s in watcher.states if s.get("pane_id") == pane_id), None)
    birth = watcher.pane_birth(pane_id)
    if pane is None or contract(pane, birth)[0] != fingerprint:
        raise ValueError("the pending question has changed")
    if not birth:
        raise ValueError("the pane has changed")
    question = pane.get("question")
    if not isinstance(question, dict):
        raise ValueError("the pending question has changed")  # noqa: TRY004
    return question, birth


def claim_question(watcher, pane_id: str, fingerprint: str, generation: int, frame: str) -> None:
    """Run under the pane's send lock, just before an answer's keys go out: refuse unless
    the pane still holds the question the answer was offered on (held_question), has taken
    no input since (the generation) and still shows the frame that question was parsed
    from (keyboard input never reaches the generation), then consume the generation, so
    only the first of two answers to one question can pass.

    Residual risk, accepted: the send lock orders only tmux-rc's own senders, and tmux
    has no compare-and-send, so a key typed at an attached client in the milliseconds
    between this capture and send-keys can still answer the question first (send_keys
    runs this guard last for that reason). Closing that gap needs the agent itself to
    check a prompt identity, which no supported agent offers."""
    if watcher.pane_input_generation(pane_id) != generation:
        raise ValueError("the pane received newer input")
    question, _ = held_question(watcher, pane_id, fingerprint)
    # The frame hashes the normalized screen plus the question's own rows verbatim, so
    # neither animation nor "sleep 10s" becoming "sleep 20s" fools it.
    try:
        text = tmux.capture_pane(pane_id, mark_dim=True)
    except subprocess.CalledProcessError as e:  # closed or timed out: nothing was sent
        raise ValueError("the pane has changed") from e
    if watcher.frame_fp(text, question) != frame:
        raise ValueError("the pending question has changed")
    watcher.consume_answer(pane_id, watcher.frame_fp(text), frame)


@contextmanager
def pane_input(watcher, pane_id: str, *, invalidate: bool = True, reply: bool = False):
    """Wrap one input attempt on a pane. Before it, invalidate push actions and app menu
    tokens ahead of competing for the pane's send lock. After it, unless a claim refused
    it, invalidate them again before that lock is released: a parse that read the
    generation while the keys were still going out captured the old screen, and no
    other sender may claim its token in between. Whatever the outcome, force a reparse:
    input changes the screen, so an answered question clears from its card within a
    capture, and only a fresh parse reissues a token. Never reparse before delivery:
    that parse could stamp the new generation on the old screen. `pane_id` must be
    canonical: the watcher matches its forced set against pane.id, and the send lock is
    keyed by it. A delivered `reply` ends the snooze the pane had as it went out, and no
    later one: the question it brings up can be snoozed before the delivery returns."""
    bump = getattr(watcher, "invalidate_input_actions", None)
    if invalidate and bump is not None:
        tmux.before_send(pane_id, lambda: bump(pane_id))
    try:
        with tmux._pane_lock(pane_id):  # noqa: SLF001 - reentrant; the delivery retakes it
            held = reply and getattr(watcher, "held_snooze", lambda _pane: None)(pane_id)
            try:
                yield
                if held:
                    watcher.wake_pane(pane_id, only=held)
            except ValueError:  # a refused claim (claim_question): no key went out
                bump = None
                raise
            finally:
                if bump is not None:
                    bump(pane_id)
    finally:
        if watcher is not None:
            watcher.request_reparse(pane_id)


# The styles answered by one keystroke alone: an Enter after it would confirm whatever
# comes next.
ONE_KEY = ("menu", "key")

# A typed message is held while its pane shows choices to pick from: most agents' pickers
# ignore the pasted text, and the Enter after it picks the highlighted row, usually Yes.
# Claude Code is the exception (typed_held).
PICKS = "It is showing choices to pick from, and Enter would pick the highlighted one."
UNREAD = "Its screen could not be read to check for choices."
FRESH_READ_SECONDS = 12


class Held(Exception):  # noqa: N818 - a hold, not a fault: its message says why (typed_held)
    """A typed message and its Enter were held, and nothing was sent."""


def typed_held(watcher, pane_id: str) -> str | None:
    """Why a typed message and its Enter must not go to `pane_id` now, else None: the
    model's read shows a menu, cursor or key question. A read older than the screen is
    not trusted either way (a box may have opened, or closed, since): the pane is read
    again and that read decides, even if the screen moved on during it, since a working
    agent keeps printing output and a moving screen is no question. With no read in
    time, or no capture, the message is held. With
    no model (TMUXRC_NO_LLM) nothing reads choices: it goes. Runs in a worker thread."""
    def card() -> dict:
        return next((s for s in watcher.states if s.get("pane_id") == pane_id), {})

    # Claude Code keeps its box open and queues the text: a hold there only costs a tap.
    # Known by its process, as classify knows it, never by what the screen says.
    if not watcher.use_llm:
        return None
    try:
        pane = tmux.find_pane(pane_id)
    except subprocess.CalledProcessError:  # a tmux timeout: nothing was checked
        return UNREAD
    if not pane or _host_tool(pane) == "claude":
        return None
    state = card()
    try:
        screen = tmux.capture_pane(pane_id, mark_dim=True)
    except subprocess.CalledProcessError:  # a tmux timeout too: nothing was checked
        return UNREAD
    if not (watcher.pane_parse_valid(pane_id) and not watcher.is_stale()
            and watcher.frame_fp(screen, state.get("question")) == state.get("frame")):
        asked, until = time.time(), time.monotonic() + FRESH_READ_SECONDS
        watcher.request_reparse(pane_id)
        while ((state := card()).get("parsed_at", 0) < asked
               or not watcher.pane_parse_valid(pane_id)):
            if time.monotonic() >= until:  # no read in time: what is on it is unknown
                return UNREAD
            time.sleep(0.2)
    def picks(question) -> bool:
        return isinstance(question, dict) and question.get("answer_style") in (*ONE_KEY, "cursor")
    # Choices read but not yet confirmed (Watcher._confirmed) are not on the card to pick
    # from: held as unread, with no pick advice.
    return PICKS if picks(state.get("question")) else UNREAD if picks(
        state.get("unconfirmed")) else None


def typed(question: dict, keys: str) -> bool:
    """Whether an answer's keys go as text: all but a key notice's chord ("C-k"), which
    goes by its tmux name (classify.one_key), as answerBody sends it."""
    return question.get("answer_style") != "key" or len(keys) == 1


def option_keys(question: dict, index: int) -> str:
    options = question.get("options")
    if not isinstance(options, list) or index < 0 or index >= len(options):
        raise ValueError("option is no longer available")
    option = options[index]
    if not isinstance(option, str) or not option.strip():
        raise ValueError("option is no longer available")
    style = question.get("answer_style", "text")
    if style == "cursor":
        raise ValueError("cursor questions must be answered in the app")
    if style == "menu":  # mirrors answerBody in web/cursor-pick.js: always the row's digit
        if index >= 9:  # "10" would commit row 1 on its first key
            raise ValueError("use the keyboard for menu rows past 9")
        return str(index + 1)
    if style == "key":  # mirrors answerBody: the option's own key, as classify checked it
        return question["keys"][index]
    return option


PUSH_BODY_MAX = 400


def _mtime(path: Path) -> int | None:
    try:
        return path.stat(follow_symlinks=False).st_mtime_ns
    except OSError:
        return None


def _push_text(value, limit: int) -> str:
    """Bound encrypted payload size while keeping the full question in the deep link."""
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _post(subscription: dict, payload: dict, private: str, ttl: int = 600) -> None:
    # pywebpush mutates the claims dict with endpoint-specific aud/exp claims,
    # so every endpoint gets a fresh one.
    claims = {"sub": os.environ.get("TMUXRC_PUSH_SUBJECT", "mailto:tmux-rc@openbus.io")}
    webpush(
        subscription_info=subscription,
        data=json.dumps(_declarative(payload, subscription), separators=(",", ":")),
        vapid_private_key=private,
        vapid_claims=claims,
        timeout=(3, 7),
        ttl=ttl,
        headers={"Urgency": "high"},
    )


class ReadOnlyStore(PushStore):
    """The daemon's store as another process sees it: never written, so it cannot undo the
    daemon's writes (a new subscription, a dropped one) or mint keys of its own."""

    def _save(self) -> None:
        pass


def send_now(title: str, body: str, url: str, tag: str, store: PushStore | None = None) -> int:
    """One notification to every subscribed device, from a script outside the daemon (a
    timer's), synchronously; how many devices took it. Dropping a dead subscription stays
    the daemon's job."""
    store = store or ReadOnlyStore()
    if not store.path.exists():  # no daemon has made keys yet, so no device subscribed
        return 0
    private, _ = store.keys()
    payload = {"title": _push_text(title, 100), "body": _push_text(body, PUSH_BODY_MAX),
               "tag": tag, "url": url, "actions": []}
    sent = 0
    for subscription in store.subscriptions():
        try:
            _post(subscription, payload, private, ttl=3600)
            sent += 1
        except Exception as exc:  # noqa: BLE001 - one dead device must not stop the rest
            # Never the exception's text: a relay's error can quote the endpoint, a credential.
            logger.warning("push delivery failed: %s, status %s", type(exc).__name__,
                           getattr(getattr(exc, "response", None), "status_code", None))
    return sent


def _stamp(log: deque, entry: dict) -> None:
    """Log `entry` at a ms clock, strictly increasing however the clock steps: the app's cursor."""
    log.append({**entry, "at": max(int(time.time() * 1000), log[-1]["at"] + 1 if log else 0)})


class PushManager:
    def __init__(self, watcher, store: PushStore | None = None, *, clock=time.monotonic,  # noqa: PLR0913
                 wall_clock=time.time, sender=None, scratch: Path | None = None,
                 scratch_index=None, shoot=lambda _item: None,
                 settled=lambda _item: None, fleet=None, recent=list):
        self.watcher = watcher
        # Other machines' daemons (peers.py): a hub raises their panes' pushes too, since
        # the phone subscribes only here (docs/design/multi-machine.md, "Push
        # notifications from peers").
        self.fleet = fleet
        self.store = store or PushStore()
        self.sender = sender or PushSender(self.store)
        self.clock = clock
        self.wall_clock = wall_clock
        self._stable: dict[str, tuple[str, float, str | None]] = {}  # fp, since, turn
        self._rates: dict[tuple[str, str | None], deque[float]] = defaultdict(deque)
        # (pane key, fp or body and rows) -> when it was pushed; changed only under snooze_lock
        self._asked: dict[tuple[str, str | tuple], float] = {}
        # pane key -> the prompt, command and input generation its shown buttons answer,
        # their fp, nonce and its expiry, whether no other question was read since, and screen
        self._held: dict[str, tuple] = {}
        self._inputs: dict[str, tuple[int, float]] = {}  # pane key -> input generation, since
        self._nonces: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.snooze_lock = threading.Lock()  # orders push enqueue/tell against snooze+forget
        self._stopping = threading.Event()
        self._tasks: list[asyncio.Task] = []
        self.scratch = scratch  # the scratch dir whose pending pages notify as they land
        self.scratch_index = scratch_index  # live ScratchIndex when watching; None falls back
        self.shoot = shoot  # what queues a landed page's thumbnail (scratch_sidecars.queue)
        self.settled = settled  # told of every folder seen whole after a change, news or not
        self._mtimes: dict[str, tuple | int] | None = None
        self._revs_indexed = False
        self._published: dict[str, tuple] = {}  # a published folder's files and card metadata
        self._waiting: dict[tuple[str, int], str] = {}
        self._marked: dict[tuple[str, int], float] = {}  # when an update's mark was made
        self._done: set[tuple[str, int]] = set()
        self._unrecorded: set[str] = set()  # folders whose writer is to be recorded (_record)
        self._ready: dict[tuple, float] = {}  # (pane, birth) -> when its "Ready" went out
        # The last pages that landed, as their push said it, for every open app (/api/state):
        # its notice and its Recent.
        self.news: deque[dict] = deque(maxlen=10)
        self.recent = recent  # what the app's Recent scratch lists now (server._recent_scratch)
        self.recent_rev = ""  # its version at the last scan, in /api/state

    def start(self) -> None:
        # Needs-you each second; scratch, which stats every folder, every ten. Recent scratch
        # in a loop of its own: a read held up (a folder's lock) delays no alert.
        self._tasks = [asyncio.create_task(self._loop((self.evaluate, 1), (self.landed, 10))),
                       asyncio.create_task(self._loop((self.reread, 10)))]

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.sender.close()

    def subscribe(self, subscription: dict, origin: str | None = None) -> None:
        """`origin`: the app's, as the subscribing page sent it, for a declarative push's
        absolute address (_declarative); the page re-subscribes on every boot (push.js)."""
        if not _valid_subscription(subscription):
            raise ValueError("invalid push subscription")
        endpoint = subscription["endpoint"]
        keys = subscription["keys"]
        self.store.upsert({"endpoint": endpoint, "keys": {
            "p256dh": keys["p256dh"], "auth": keys["auth"],
        }} | ({"origin": origin} if origin and origin.startswith("https://") else {}))

    def chat(self, card: str, text: str) -> bool:
        """The chat assistant's card waits on a user who isn't looking (live._nudge). The tap
        brings back the chat holding that card id in the open page (sw.js); approving stays
        in the app. False when it was not queued (a full queue): the caller tries again."""
        return self.sender.send({"title": "Chat needs you", "body": _push_text(text, 400),
                          "tag": "chat", "url": "/m", "chat": card, "actions": []})

    def _redeem(self, nonce: str, option_index: int) -> dict:
        now = self.clock()
        with self._lock:
            issued = self._nonces.pop(nonce, None)
        if not issued or issued["expires"] < now:
            raise ValueError("notification answer expired or was already used")
        if option_index not in issued["indices"]:
            raise ValueError("option was not offered by this notification")
        return issued

    async def reply(self, nonce: str, option_index: int, headers=()) -> tuple[str, str]:
        """A notification's answer: typed here, or for a peer's pane sent to that peer.
        The hub adds no guard of its own to a peer's: it sends the menu digit with the
        question token the peer's /api/state carried, and the peer's /send claims it
        (claim_question) against its own pane, generation and screen, as for an answer
        tapped in the app. `headers`: the tap's, passed on for the peer's audit log."""
        issued = self._redeem(nonce, option_index)
        if "token" not in issued:
            return await asyncio.to_thread(self._type, issued, option_index)
        question = issued["question"]
        keys = option_keys(question, option_index)
        await self.fleet.send(issued["pane_id"], {
            "keys": keys, "enter": question.get("answer_style") not in ONE_KEY, "literal": True,
            "question": issued["token"]}, list(headers))
        return issued["pane_id"], keys

    def answer(self, nonce: str, option_index: int) -> tuple[str, str]:
        """A notification's answer on one of this machine's panes, typed here."""
        return self._type(self._redeem(nonce, option_index), option_index)

    def _type(self, issued: dict, option_index: int) -> tuple[str, str]:
        if "token" in issued:
            raise ValueError("a peer's pane is answered by its own machine")
        if (self.watcher.pane_input_generation(issued["pane_id"])
                != issued["input_generation"]):
            raise ValueError("the pane received newer input")
        question, birth = held_question(self.watcher, issued["pane_id"], issued["fingerprint"])
        keys = option_keys(question, option_index)
        with pane_input(self.watcher, issued["pane_id"], invalidate=False,  # claim bumps
                        reply=True):
            tmux.send_keys(
                issued["pane_id"], keys, enter=question.get("answer_style") not in ONE_KEY,
                literal=typed(question, keys), expected_pid=birth, guard=lambda: claim_question(
                    self.watcher, issued["pane_id"], issued["fingerprint"],
                    issued["input_generation"], issued["frame"]),
            )
        return issued["pane_id"], keys

    async def _loop(self, *steps: tuple) -> None:
        """Each (step, every n seconds) in turn, those after one not due skipped too."""
        for tick in itertools.count():
            await asyncio.sleep(1)
            for step, every in steps:
                if tick % every:
                    break
                try:
                    # Keep notification evaluation off the server event loop.
                    await asyncio.to_thread(step)
                except Exception:
                    logger.warning("push %s failed", step.__name__, exc_info=True)

    def reread(self) -> None:
        """Every ten seconds, in a loop of its own (start): when Recent scratch changed (a
        page made, edited, marked updating, or its agent stopped), every open app reads it
        again. A new process's hash differs: a restart reads it too."""
        if not self.scratch:
            return
        was, self.recent_rev = self.recent_rev, str(hash(json.dumps(self.recent(), sort_keys=True)))
        if was and was != self.recent_rev:
            self.watcher.nudge()

    def landed(self) -> None:
        """Each tick, read again the scratch folders whose entries, or meta.json, changed
        (all of them at startup); one that was pending (only its meta.json, its page being
        made) and has its page now sends "Ready" to every device. So does a page whose
        meta.json says it was `created` under a minute ago: one made faster than a scan was
        never seen pending, but was promised all the same (a meta.json tmux-rc generated, or
        one half-written, says no such thing). A page published in one go was never promised
        and does not notify; nor does any folder already there at startup that was not
        pending. One whose meta.json said `updating` and no longer does sends "Updated", if its
        page was written since that mark: a meta.json changed alone is no update."""
        now = self.clock()
        if not self.scratch:
            return
        revs = self.scratch_index.revisions() if self.scratch_index else None
        indexed = revs is not None
        if indexed:
            seen, self._mtimes = self._mtimes, revs
        else:
            # a meta.json finished in place: the folder's mtime alone wouldn't move
            seen, self._mtimes = self._mtimes, {
                e.name: (e.stat(follow_symlinks=False).st_mtime_ns,
                         _mtime(Path(e.path, "meta.json")))
                for e in os.scandir(self.scratch)}
        switched = seen is not None and indexed != self._revs_indexed
        self._revs_indexed = indexed
        # Removed: forgotten.
        self._waiting = {k: v for k, v in self._waiting.items() if k[0] in self._mtimes}
        self._done = {k for k in self._done if k[0] in self._mtimes}
        self._marked = {k: v for k, v in self._marked.items() if k in self._waiting}
        self._published = {k: v for k, v in self._published.items() if k in self._mtimes}
        # And an updating one each time: a fresh asset reads as pending for a minute, a change
        # in time alone that no mtime shows. And a published one: a file changed in place, or
        # below its top, changes neither its folder's mtime nor its meta.json.
        waiting = {name for (name, _), verb in self._waiting.items() if verb == "Updated"}
        # On a scan-mode switch (disk <-> index), recheck every existing folder once so a
        # brand-new or half-written page that finished across the switch is never missed.
        # _done still deduplicates push alerts, while opted-in non-updating pages are
        # deliberately re-checked once via settled() so any atomic same-mtime replacement
        # made before the watcher attached is still synced.
        checked = [n for n, at in self._mtimes.items()
                   if switched or seen is None or seen.get(n) != at
                   or n in waiting or n in self._published]
        for name in checked:
            item = (self.scratch_index.get(name) if indexed
                    else scratch.read(self.scratch, self.scratch / name))
            if item:
                self._record(name, item)
            key = item and (name, item["inode"])
            published = item and (item["listing"], item["title"], item["description"],
                                  item["publish"])
            was = self._published.get(name)  # kept through a read that failed
            if item and item["publish"]:
                self._published[name] = published
            elif item:
                self._published.pop(name, None)
            changed = (seen is None or seen.get(name) != self._mtimes[name]
                       if not switched else (
                           name not in seen or key in self._waiting
                           or bool(item and item["publish"])))
            if item and not (item["pending"] or item["revising"]) and (
                    changed or item["publish_failed"]
                    or (item["publish"] and was != published)):
                self.settled(item)  # its published copy follows (scratch_publish.ready), or
                # a failed one is tried again (when its backoff allows)
            if item:  # a folder replaced under its name: the old one's wait is over
                self._waiting = {k: v for k, v in self._waiting.items()
                                 if k[0] != name or k == key}
            if seen is None and item and not item["pending"]:
                self._done.add(key)  # there at startup: old news, however it changes later
            fresh = (item and key not in self._done and item["stamped"]
                     and time.time() - item["stamped"] < LANDED_FRESH_SECONDS)
            verb = self._waiting.get(key) or (fresh and "Ready")
            if item and (item["pending"] or item["revising"]):
                # a revision that drops its index for a moment is still an update
                self._waiting[key] = "Updated" if item["revising"] else self._waiting.get(
                    key, "Ready")
                if item["revising"]:
                    self._marked.setdefault(key, item["named"])
            elif verb == "Updated" and item["read"] and item["updated"] <= self._marked.get(key, 0):
                self._waiting.pop(key)  # its mark came and went, its page untouched: no news
            elif verb and item["read"] and (verb == "Updated" or item["href"].endswith("/")):
                if message := self._ready_push(item, now, verb):
                    _stamp(self.news, {**message, "created": item["stamped"]})  # which run
                    self.watcher.nudge()
                    self.shoot(item)  # the gallery's spinner polls for it
                    self._waiting.pop(key, None)
                    self._done.add(key)  # a later rewrite of its meta.json is not news
                else:  # a full queue: the next scan tries again, however old it is by then
                    self._waiting[key] = verb
                    self._mtimes.pop(name)
        for name in self._unrecorded - set(checked):
            self._record(name)

    def _record(self, name: str, item: dict | None = None) -> None:
        """Record who wrote a folder from the pane it names (scratch.record), retried each
        scan while that cannot be done yet: a scan sees an unchanged folder only once."""
        item = item or scratch.read(self.scratch, self.scratch / name)
        if not item or scratch.record(item, self.watcher.states if self.watcher.booted()
                                      else None):
            self._unrecorded.discard(name)
        else:
            self._unrecorded.add(name)

    def _ready_push(self, item: dict, now: float, verb: str = "Ready") -> dict | None:
        """Tell every device a pending page has landed, under a tag of its own: a page is news
        of its own, so it never silently replaces a Needs-you. A plain Needs-you right after
        it is skipped (evaluate), so one finish still buzzes once. An "Updated" page names no
        pane: its reviser need not be the pane that made it. The message once sent, or with
        no device to send it to; None for a full queue."""
        pane = verb == "Ready" and next(
            (s for s in self.watcher.states if s.get("pane_id") == item["pane"]
             and scratch.made_in(s, item["created"], item["server"])), None)
        body = item["description"] or (pane and f"{pane.get('tool')} finished it in "
                                       f"{scratch.where(pane)}")
        message = {
            "title": _push_text(f"{verb}: {item['title']}", 100),
            "body": _push_text(body or f"Its page is {verb.lower()}.", PUSH_BODY_MAX),
            "tag": f"scratch:{item['name']}",
            "url": "/m#" + urlencode({"view": "scratch", "open": f"/scratch/{item['href']}"}),
            "actions": []}
        sent = self.sender.send(message)
        if sent and pane:
            self._ready[(item["pane"], pane.get("birth"))] = now
        return message if sent or not self.store.subscriptions() else None

    def forget_turn(self, pane_id: str, birth: str | None) -> None:
        """Forget any sent push for this pane's current turn (used on snooze)."""
        if birth:
            self._forget(f"{pane_id}:{birth}")

    def _forget(self, key: str) -> None:
        """A pane's told turn and its asks' cooldowns, so a snooze that ends still reminds.
        Under snooze_lock, as _asked always is."""
        self.store.forget(key)
        self._held.pop(key, None)
        for asked in [k for k in self._asked if k[0] == key]:
            self._asked.pop(asked, None)

    def _generation(self, pane: dict) -> int:
        """The pane's input generation: a peer's as its state published it, ours live."""
        if "machine" in pane:
            return pane.get("input_generation", 0)
        return self.watcher.pane_input_generation(pane["pane_id"])

    def evaluate(self) -> None:
        if self._stopping.is_set():
            return
        now = self.clock()
        # A stale local watcher holds back only the local panes (their last states still
        # count as active, so their settle times and nonces keep): peers are followed apart.
        stale = self.watcher.is_stale()
        booted = not stale and self.watcher.booted()  # before the copy: then it lists every pane
        wall_now = self.wall_clock()
        panes = [dict(s) for s in self.watcher.states]
        # A peer's panes as the hub lists them ("lab:%3"), from a state its own watcher
        # says is live. Its parse validity and birth come with the state (server.get_state).
        remote, unseen = self.fleet.current() if self.fleet else ([], set())
        active: set[tuple[str, str]] = set()
        candidates = []
        inputs = {}
        for pane in panes + remote:
            pane_id = pane.get("pane_id")
            peer = "machine" in pane  # only fleet.panes() names one
            fresh = peer or not stale
            if not isinstance(pane_id, str):
                continue
            # Every input from the app bumps the pane's generation (pane_input): when it
            # moved is when the user last acted on the pane. A first sighting is no input.
            # A peer's comes with its state: the hub's answers go through its /send too.
            seen = self._inputs.get(key := _pane_key(pane))  # a recycled id starts afresh
            generation = self._generation(pane)
            inputs[key] = seen if seen and seen[0] == generation else (
                generation, now if seen else float("-inf"))
            if not (pane.get("parse_ok", True) if peer
                    else self.watcher.pane_parse_valid(pane_id)):
                continue
            if (pane.get("activity") != "waiting"
                    or pane.get("waiting_on") == "external"):
                if pane.get("activity") in ("idle", "waiting") and fresh:  # it ended asking nothing
                    self.store.tell(_pane_key(pane), pane.get("turn"))
                self._held.pop(key, None)  # a question asked again later is news
                continue
            if snoozed(pane, wall_now):
                if peer:  # its snooze cleared the peer's record, not ours: remind when it ends
                    with self.snooze_lock:
                        self._forget(key)
                continue
            # The snapshot's own birth: held_question checks it against the live one, so
            # a recycled pane id can never inherit this question.
            fp, question = contract(pane, pane.get("birth"))
            active.add((pane_id, fp))
            # The question the shown buttons answer, and the last screen it was read on:
            # another question read off that same screen is a misread; off a new one, or
            # over another command where both name one (the normalized screen may not tell
            # "sleep 10s" from "sleep 20s"), it ends the hold. The rows and heading a generic
            # prompt names ("Do 1 now?") are part of the question too (_same_ask).
            same = (str((question or {}).get("prompt")), (question or {}).get("context"),
                    generation, str((question or {}).get("items")),
                    str((question or {}).get("subject") or ""))
            with self.snooze_lock:  # a snooze's forget_turn must not be undone
                if held := self._held.get(key):
                    if _same_ask(held[0], same, held[5] == pane.get("screen")):
                        self._held[key] = (*held[:5], pane.get("screen"))
                    elif held[5] != pane.get("screen") or (
                            held[0][1] and same[1] and held[0][1] != same[1]):
                        self._held[key] = (*held[:4], False, held[5])
            previous = self._stable.get(pane_id)
            if previous is None or (previous[0], previous[2]) != (fp, pane.get("turn")):
                self._stable[pane_id] = (fp, now, pane.get("turn"))
                continue
            if now - previous[1] >= SETTLE_SECONDS and fresh:
                candidates.append((pane, fp, question, peer, same))

        if booted:  # the rest are gone; an unreachable peer's are only out of sight
            self.store.keep({_pane_key(p) for p in panes + remote
                             if isinstance(p.get("pane_id"), str)}, unseen)
        self._inputs = inputs
        self._ready = {k: at for k, at in self._ready.items() if now - at < READY_QUIET_SECONDS}
        with self.snooze_lock:
            self._held = {k: v for k, v in self._held.items() if k in inputs}
            for asked in [k for k, at in self._asked.items() if now - at >= ASK_COOLDOWN_SECONDS]:
                self._asked.pop(asked, None)
        self._stable = {pid: value for pid, value in self._stable.items()
                        if (pid, value[0]) in active}
        # Keep only the rolling 15-minute cap. Pane ids are recycled, so the birth token
        # is part of the bucket key and expired historical panes disappear entirely.
        for key, bucket in list(self._rates.items()):
            while bucket and now - bucket[0] >= RATE_WINDOW_SECONDS:
                bucket.popleft()
            if not bucket:
                self._rates.pop(key, None)
        with self._lock:
            for nonce, issued in list(self._nonces.items()):
                # A peer out of sight keeps its panes' nonces: back with the same question,
                # its turn is not told again, so the first push's buttons must still work.
                if (issued["expires"] < now
                        or ((issued["pane_id"], issued["fingerprint"]) not in active
                            and issued["pane_id"].partition(":")[0] not in unseen)):
                    self._nonces.pop(nonce, None)

        for pane, fp, question, peer, same in candidates:
            pane_id, key, turn = pane["pane_id"], _pane_key(pane), pane.get("turn")
            # A peer's pane's incarnation is the one its peer published; ours, the live one.
            birth = pane.get("birth") if peer else self.watcher.pane_birth(pane_id)
            if not question and (pane_id, pane.get("birth")) in self._ready:
                self.store.tell(key, turn)  # a plain turn ended: "Ready" was the news
                continue
            if now - inputs[key][1] < ANSWERED_QUIET_SECONDS:  # the user has just answered
                continue
            offered = renderable_options(question) if question else []
            # A widget's plain restatement ("Do you want to proceed?" alone says
            # nothing; classify._restate), else the prompt itself, then the list rows
            # it names ("Do 1 now?" alone says nothing either), led by what is being decided
            # when that still fits: the rows must, the subject is a bonus.
            items = (question or {}).get("items") or []
            # str(): raw model fields are unvalidated, and one bad headline must not stall
            # every pane's notifications.
            lines = [(question or {}).get("ask") or (question or {}).get(
                "prompt") or pane.get("headline") or "Needs your attention", *items]
            if (subject := (question or {}).get("subject")) and (
                    len("\n".join(map(str, lines))) + len(str(subject)) < PUSH_BODY_MAX):
                lines.insert(1, subject)
            body = "\n".join(map(str, lines))
            # A menu with no widget rows (one taller than classify reads, or none) can't
            # tell one "Do you want to proceed?" from the next, so its nonce could approve
            # a later command; an approval not yet restated (a failed call, retried) would
            # be approved blind. Nor is one whose named rows the body cannot fit. Either
            # way the notification only opens the app.
            style = (question or {}).get("answer_style")
            if (style == "cursor" or (style == "menu" and not question.get("context"))
                    or (style == "menu" and is_approval(question) and not question.get("ask"))
                    or (items and len(body) > PUSH_BODY_MAX) or not birth
                    # A peer's pane is answered by the peer, which guards only an answer
                    # that carries its question token, and it issues one for one-key styles alone.
                    or (peer and not (style in ONE_KEY and isinstance(question.get("fp"), str)))):
                offered = []
            # A key notice's chord ("C-k" approve) answers a command its body never names
            # (classify keeps no ask for a key question), so it too only opens the app. The
            # two-action cap comes after, so chords ahead of a "Retry" key can't crowd it out.
            keys = (question or {}).get("keys") or []
            offered = [(i, t) for i, t in offered if style != "key" or len(str(keys[i])) == 1][:2]
            # A turn moves with every line the agent writes and every capture of a pane
            # with no transcript, the user's own answer among them; the ask on the card may
            # not. So the same ask is not news again for a while, whatever the turn. One
            # with buttons is the exact ask they answer; one without is what the phone shows,
            # the rows on offer and the command they decide, so a re-read that rewords a
            # prompt the body does not show is no news.
            body = _push_text(body, PUSH_BODY_MAX)
            asked = (key, fp if offered else (body, (question or {}).get("context"),
                                              *renderable_options(question or {})))
            # The model rewords a held question's ask and labels between reads while its
            # prompt stays put: while the pane holds it unanswered, its buttons go out again
            # whenever they change or a reading in between voided them (the nonce cleanup
            # above), to answer the ask as it now reads, in place, unbuzzed. Once another
            # question was read, only the exact ask they answered can bring them back.
            shown = self._held.get(key)
            void = shown and shown[2] not in self._nonces and now < shown[3]
            quiet = bool(offered and shown) and _same_ask(
                shown[0], same, shown[5] == pane.get("screen")) and (
                void if shown[1] == fp else shown[4])
            if not quiet and asked in self._asked:
                continue
            # Evidence, not wording: a turn already told about (before a restart, too) is
            # not news however its card reads now (re-read after a resize, by a new parser),
            # and a new one is, however alike.
            rate = self._rates[(pane_id, birth)]
            if not quiet and (self.store.told(turn) or len(rate) >= RATE_MAX):
                continue
            nonce = secrets.token_urlsafe(24) if offered else None
            if nonce:
                with self._lock:
                    self._nonces[nonce] = {
                        "pane_id": pane_id, "fingerprint": fp,
                        "indices": {index for index, _ in offered},
                        # A peer's: the token its /send claims, and the rows it maps to keys.
                        **({"token": question["fp"], "question": question} if peer else {}),
                        # Both from the published snapshot the question came from, as
                        # /api/state takes them: a live generation would vouch for a
                        # stale frame whose successor's parse has not landed yet.
                        "input_generation": pane.get("input_generation", 0),
                        "frame": pane.get("frame", ""),
                        "expires": now + NONCE_SECONDS,
                    }
            deep_link = {"pane": pane_id, "from": "push"}
            if (question and question.get("answer_style") != "cursor"
                    and not renderable_options(question)):
                deep_link["compose"] = "1"
            url = "/m#" + urlencode(deep_link)
            payload = {
                "title": _push_text(
                    pane.get("title") or pane.get("label") or pane_id, 100
                ),
                "body": body,
                "tag": f"block:{pane_id}",
                "kind": (question or {}).get("kind"),  # logged, so asks can be counted by kind
                "url": url,
                "nonce": nonce,
                "silent": quiet,
                "actions": [{"action": f"answer:{index}", "title": _push_text(text, 50)}
                            for index, text in offered],
            }
            with self.snooze_lock:
                # Recheck live snooze state under the same lock that serializes snooze+forget
                # so a concurrent snooze never loses its forget_turn or gets a stray buzz.
                # An answer from the app since this scan sampled the pane defers the push
                # too: its generation moved, and the next scan starts its quiet window.
                is_snoozed = getattr(self.watcher, "is_snoozed", None)
                if ((callable(is_snoozed) and is_snoozed(pane_id, self.wall_clock()))
                        or self._generation(pane) != inputs[key][0]):
                    if nonce:
                        with self._lock:
                            self._nonces.pop(nonce, None)
                    continue
                if self._stopping.is_set() or not self.sender.send(payload):
                    if nonce:
                        with self._lock:
                            self._nonces.pop(nonce, None)
                    continue
                self.store.tell(key, turn)
                self._asked[asked] = now
                if offered:
                    # a quiet refresh keeps the heading the held ask was last read with
                    self._held[key] = ((*same[:4], same[4] or shown[0][4]) if quiet else same,
                                       fp, nonce, now + NONCE_SECONDS, True,
                                       pane.get("screen"))
                else:  # the phone shows a push without buttons now
                    self._held.pop(key, None)
            if not quiet:
                rate.append(now)
