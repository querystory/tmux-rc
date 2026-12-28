"""Dive's own browser: tmux-rc's desktop UI in a headless Chromium on this machine, which a live
voice session (gpt_live) watches as video and works with a real mouse and keyboard, while the
user watches it from a phone. Why it is built this way: docs/design/dive-mode.md."""

from __future__ import annotations

import asyncio
import base64
import email
import itertools
import json
import logging
import os
import secrets
import socket
import subprocess
import tempfile
import time
from collections import deque
from contextlib import ExitStack, asynccontextmanager, nullcontext, suppress
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

import uvicorn
from starlette.responses import JSONResponse, Response
from starlette.websockets import WebSocketDisconnect

from . import live_providers, relay, scratch, scratch_markdown
from .agents import AGENTS
from .live_record import Recorder
from .scratch_sidecars import _isolated, _shell, browser

logger = logging.getLogger(__name__)
# The largest at which the voice still read every name and number (docs/design/dive-mode.md).
WIDTH, HEIGHT = 1440, 1300
ZOOM = 2.5  # a close-up, at most
FRAME_SECONDS = 0.15  # between pictures, at the fastest
ANSWER_SECONDS = 20  # the browser, to one command
LOAD_SECONDS = 15  # tmux-rc to show in that browser, before any paid call
TAP_SECONDS = 10  # for the user to tap Allow or Cancel, before the voice says one is waiting
HOLD_SECONDS = 60  # and then, while they ask for nothing else, before the step goes on without
QUIET_SECONDS = 2.5  # with no word from the user, and they have finished: few pauses are longer
TALK_SECONDS = 8  # for them to finish, before what waits for it is asked about instead
UNSEEN_SECONDS = 3  # a picture lost with its connection holds the next no longer than this
CARD = 500  # characters of a request shown on its card
READ_SECONDS = 5  # for what a step looks up, before the steps after it are dropped
CLOSE_SECONDS = 2  # for a phone on a bad link to take the last word
STEPS = 8  # one call's, at most: then the model looks again
VIEW_SECONDS = 1.0  # between looks for a change the user or the app made
_PAGE, _PEER = (Path(__file__).with_name(n).read_text() for n in ("dive_page.js", "dive_peer.js"))
KEYS = {"Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8, "Delete": 46, "PageUp": 33,
        "PageDown": 34, "End": 35, "Home": 36, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39,
        "ArrowDown": 40}
SCROLLS = {"up": -0.8 * HEIGHT, "down": 0.8 * HEIGHT, "top": -1e6, "bottom": 1e6}


def unavailable() -> str | None:
    """Why this host can't Dive, or None."""
    return None if browser() else (
        "Dive needs a browser on this machine: npx playwright install chromium-headless-shell")


# --- What its requests may do. The daemon decides, whatever the page or the model says. ---

driving: ContextVar[bool] = ContextVar("driving", default=False)  # this request is a Dive's
# Answered without running, as each would change the user's own view of a pane (its tmux focus,
# its window's size, its app's scroll) or speak for a real device.
_VIEWS = {"select", "fit", "wheel", "click"}
_DEVICE = ("/api/client-error", "/api/push/")
MARK = b"x-tmuxrc-dive"  # goes with a request the hub passes to another machine (peers.py)
# Said on no card: which screen a request was made on, and how a key press is sent as usual.
_INNER = {"birth", "ask_id", "question", "picker", "prompt"}
_USUAL = {("enter", "True"), ("literal", "True"), ("literal", "False"), ("prefix", "False")}
# Changes nothing, though it is a POST and may run a program here: asked about, but free to repeat.
_LOOKUPS = ("/api/launchers/models", "/api/side-by-side/source")
_POLLS = ("/api/state", "/live")  # open for as long as nothing changes, so no step waits for one


class Gate:
    """The daemon's app as a Dive's browser gets it, on a listener of its own (surface): a
    request is the Dive's because of where it arrived, so none can pass as the user's by losing
    a mark. All are marked `driving`, so none counts as the user looking."""

    def __init__(self, app, dive):
        self.app, self.dive = app, dive

    async def __call__(self, scope, receive, send):
        driving.set(True)
        path = scope["path"]
        if scope["type"] == "websocket":  # a Dive starts no Live or Chat of its own
            return await send({"type": "websocket.close", "code": 1008, "reason": "Not in a Dive"})

        async def answer(content, status=200):
            await JSONResponse(content, status)(scope, receive, send)
        # Its own app's writes name this door, which the daemon's origin check does not know; a
        # scratch page's name another, and ask nothing of the user.
        own = (b"origin", self.dive.base.encode())
        scope = {**scope, "headers": [*(h for h in scope["headers"] if h != own), (MARK, b"1")]}
        if scope["method"] not in ("GET", "HEAD") and dict(scope["headers"]).get(b"origin"):
            return await answer({"detail": "Only tmux-rc itself may"}, 403)
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            body, more = body + message.get("body", b""), message.get("more_body", False)
        try:
            # What an address says beside its path: which machine acts, and that it is a file.
            query = parse_qs(scope["query_string"].decode(), keep_blank_values=True)
            machine = query.get("machine", [""])[-1]
            fields = [*([("on machine", machine)] if machine else ()),
                      *([("download", "")] if any(query.get("download", ())) else ()),
                      *_fields(dict(scope["headers"]).get(b"content-type", b""), body)]
        except ValueError as e:
            return await answer({"detail": str(e)}, 400)
        dive, asks = self.dive, f"{scope['method']} {path}"
        ours = _typed(fields) and _said(fields) == dive.typed  # which the verdict uses up
        verdict = dive.verdict(scope["method"], path, fields)
        pane = _on_pane(path)[0]
        kept = {} if verdict == "read" else {
            "verdict": verdict, "request": asks, "words": dive.loggable(pane, _words(fields)),
            "by": "user" if dive.by_hand else "dive"}
        if verdict in ("refuse", "pretend"):
            dive.rec.event("request", **kept)
        if verdict == "refuse":
            return await Response(status_code=204)(scope, receive, send)  # the page stays
        if verdict == "pretend":
            return await answer({"ok": True, "sent": False, "attached": False})
        whole = iter([{"type": "http.request", "body": body, "more_body": False}])

        async def replay():
            return next(whole, None) or await receive()
        if path == "/api/state":  # what its page shows of each agent (who)
            scope = {**scope, "headers": [
                h for h in scope["headers"] if h[0] != b"accept-encoding"]}
            parts, good = [], False

            async def noted(message):
                nonlocal good
                good = message.get("status", 200 if good else 0) == 200
                parts.append(message.get("body", b""))
                if good and message["type"].endswith("body") and not message.get("more_body"):
                    dive.saw(b"".join(parts))
                await send(message)
            return await self.app(scope, replay, noted)
        if path.endswith(_POLLS):
            return await self.app(scope, replay, send)
        # What became of it, for the step that made it: None once done, or why it was not.
        end = asyncio.get_running_loop().create_future()
        (dive.asked if verdict == "read" else dive.held).append(end)
        to = dive.who(pane, fields)[0] or asks
        same, order = hash((asks, *fields)), dive.order  # an answer to a menu names its question
        by_hand, settled = dive.by_hand, ""
        status, reply, began, over = 500, b"", time.monotonic(), None

        async def noted(message):
            nonlocal status, reply
            status = message.get("status", status)
            if verdict != "read":
                reply += message.get("body", b"")
            await send(message)
        try:
            if verdict == "elsewhere":
                end.set_result(f"nothing was sent: that button answers {to}, whose page is not the "
                               "one open. If that is who the user means, open it first")
                return await answer({"detail": f"Open {to} first"}, 409)
            if verdict == "reworded":
                end.set_result(f"nothing was sent: {to} gets the user's own words, whole. Type "
                               "into its box with `said`, the mark of the line they start from, in "
                               "place of `text`, and send that as it is, their asides and orders "
                               "to you included")
                return await answer({"detail": "Only the user's own words go to an agent"}, 403)
            if verdict != "read" and not by_hand:
                settled = await dive.unsaid(order, asks, _said(fields), same, receive)
                if settled is None:  # they talk on and on, so only they can say
                    verdict = kept["verdict"] = "ask"
            if verdict != "read" and dive.hung_up:  # and no card for no one
                settled = "the call has ended"
            if settled:
                end.set_result(f"nothing was sent: {settled}")
                return await answer({"detail": settled.partition(", and ")[0]}, 403)
            if verdict != "read" and dive.who(pane, fields)[2]:  # by now
                end.set_result(f"nothing was sent: {to} no longer asks that")
                return await answer({"detail": f"{to} no longer asks that"}, 409)
            heard = dive.lately()
            if verdict == "ask" and not by_hand and _on_pane(path)[1] == "send" and (
                    dive.who(pane, fields)[1]) and dive.stopped != order and (
                    set(_plain(heard)) - set(_plain(dive.doing))):
                dive.stopped = order
                end.set_result(
                    f'nothing was sent yet. The user said: "{heard}". If "{dive.doing}" leaves out '
                    "any of that, as a limit or a wait, send it whole: a type step on the message "
                    f"box of {to}, with `said` and `told`. If not, press this again")
                return await answer({"detail": "Checking it against what you said"}, 403)
            if verdict != "read":
                dive.settled[same] = None
                upto = dive.upto if ours else len(dive.speech())
                if (ours or (not by_hand and path.endswith("/compose"))) and (
                        dive.passed[1] < upto):
                    dive.passed = dive.passed[1], upto
            if verdict == "ask" and not (ok := await dive.allowed(
                    scope["method"], path, fields, receive, end)):
                no = "the page stopped waiting" if ok is None else "the user tapped Cancel"
                over = ok
                end.set_result(f"{no}, so nothing went to {to}")
                return await answer(
                    {"detail": "you tapped Cancel, or the Dive ended"}, 403)
            if verdict != "read" and dive.hung_up:  # meanwhile
                end.set_result(f"the call has ended, so nothing went to {to}")
                return await answer({"detail": "the Dive ended"}, 403)
            await self.app(scope, replay, noted)
            if status < 300 and not by_hand and path.endswith("/compose"):
                dive.sent[asks] = max(order, dive.sent.get(asks, order), key=lambda by: by[1])
            if status < 300 and ours:  # to the letter, for the user to read what went
                said = _said(fields)
                await dive.tell({"type": "typed", "pane_id": pane, "label": pane,
                                 "text": said, "payload": said, "submitted": True})
        finally:
            if not end.done():
                end.set_result(f"tmux-rc refused it ({status})" if status >= 300
                               else f"{to} did not react to it: its question is still open"
                               if _ignored(reply) else None)
            if verdict != "read":
                dive.rec.event("request", **kept, to=to, result=end.result() or "done",
                               ms=round((time.monotonic() - began) * 1000))
                if not settled:
                    became = f"Not done ({end.result()})" if end.result() else "Done"
                    news = (f"{became}: {_on_pane(path)[1] or asks} for {to}: "
                            + json.dumps(_words(fields)))
                    # One order may press a key or look a thing up twice, not say or make it twice.
                    repeats = ("literal", "False") in fields or path.endswith(_LOOKUPS) or (
                        path.startswith("/api/side-by-side/") and path[-1].isdigit())
                    how = ("cancelled" if over is False else
                           "" if end.result() or repeats else "done")
                    dive._soon(dive.ended(end, news, same, how))  # noqa: SLF001


def _ignored(reply: bytes) -> bool:
    """A key sent to a menu that did not take it (/send)."""
    try:
        return json.loads(reply)["took"] is False
    except (ValueError, LookupError, TypeError):
        return False


def _on_pane(path: str) -> tuple[str, str]:
    """The pane a request is about, and what it does to it; empty for any other path."""
    before, _, rest = path.partition("/api/panes/")
    pane, _, what = rest.partition("/")
    return ("", "") if before else (pane, what)


def _fields(kind: bytes, body: bytes) -> list[tuple[str, str]]:
    """What a request of this content type carries, by field; a file by its name."""
    if kind.startswith(b"multipart/"):
        form = email.message_from_bytes(b"Content-Type: " + kind + b"\r\n\r\n" + body)
        if not form.is_multipart() or any(part.defects for part in form.walk()):
            raise ValueError("not a form")
        return [(str(part.get_param("name", header="content-disposition")), part.get_filename()
                 or (part.get_payload(decode=True) or b"").decode(errors="replace"))
                for part in form.get_payload()]
    try:
        return [(k, str(v)) for k, v in json.loads(body).items() if v is not None]
    except (ValueError, AttributeError):
        return [("body", body.decode(errors="replace"))] if body else []


def _said(fields: list[tuple[str, str]]) -> str:
    """A message's words, with a form's newlines as the page had them."""
    return "".join(v for k, v in fields if k == "text").replace("\r\n", "\n")


def _typed(fields: list[tuple[str, str]]) -> bool:
    """A message box's own Send of nothing but text."""
    return {"text"} <= {k for k, _ in fields} <= {"text", "birth"}


def _words(fields: list[tuple[str, str]]) -> str:
    """What a card says a request carries."""
    key = ("literal", "False") in fields
    words = "\n".join(
        "a password" if k == "secret" else f"the key {v}" if k == "keys" and key
        else "a sign-in code" if k == "url"
        else v if k in ("keys", "text") else f"{k}: {v}" for k, v in fields
        if v and k not in _INNER and (k, v) not in _USUAL)
    return words if len(words) <= CARD else f"{words[:CARD]}… ({len(words) - CARD} more characters)"


# --- The user's device. ---

async def _read(ws) -> dict:
    """What a page says next. Starlette's receive_json reads no more once a send has failed, and
    the End that was on its way is lost."""
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code") or 1006)
    return json.loads(message["text"])


class Line:
    """The user's device, across its connections. A phone's drops for seconds at a time (the
    tunnel, a lock, a lift), so the browser and the call outlive it: the session reads and
    writes this as its one socket, and the same page's next connection takes it over. A device
    gone for good sends no microphone, which ends the session as it does live mode's
    (gpt_live.IDLE_SECONDS)."""

    current: Line | None = None  # one Dive at a time: a browser each is a lot to run

    def __init__(self, ws, session: str):
        self.ws, self.session, self.dive = ws, session, None
        self.changed = asyncio.Event()
        self.over = False
        self.status = {"type": "status", "status": "connecting"}  # as last told
        self.work: asyncio.Task | None = None  # its session (run)
        self.heard: asyncio.Queue = asyncio.Queue()  # from the device, for the session
        self.begun = False  # the session reads it, so an End is its to act on
        self.telling = asyncio.Lock()  # one message at a time to this page, in order

    @classmethod
    async def rejoined(cls, ws, session: str) -> bool:
        """Whether `ws` was the open Dive's own page coming back, served here until it left."""
        line = cls.current
        if not line or line.over or line.session != session:
            return False
        line._to(ws)  # noqa: SLF001
        while not line.heard.empty():  # taps on a picture it no longer shows
            line.heard.get_nowait()
        async with line.telling:  # what is new meanwhile comes after what it missed
            for missed in (line.status, *(line.dive.showing() if line.dive else ())):
                await line._give(ws, missed)  # noqa: SLF001
        while line.ws is ws:
            await line.changed.wait()
        return True

    def _to(self, ws) -> None:
        self.ws, self.telling = ws, asyncio.Lock()
        self.changed.set()
        self.changed = asyncio.Event()

    async def end(self, why: str = "", last: dict | None = None) -> None:
        """No more of this Dive, starting or open, and its page is told so, or it would try to
        rejoin; with `why`, for a reason it shows. What was said before, and `last`, go first."""
        self.over, by = True, asyncio.get_running_loop().time() + CLOSE_SECONDS
        if why and self.work:
            self.work.cancel()
        with suppress(Exception):
            async with asyncio.timeout_at(by):
                if last:
                    await self.send_json(last)
                async with self.telling:
                    pass
        ws = self.ws
        self._to(None)
        with suppress(Exception):
            async with asyncio.timeout_at(by):
                await ws.close(1008 if why else 1000, why)

    async def send_json(self, message: dict) -> None:
        if message["type"] == "status":
            self.status = message
        while (ws := self.ws) and (telling := self.telling):
            async with telling:
                if telling is not self.telling:
                    continue  # to the page that took over since
                try:
                    if not await self._give(ws, message) and message["type"] != "audio":
                        continue  # for the page that has its place, but for stale speech
                except (WebSocketDisconnect, RuntimeError):
                    pass  # closed, or closing: listen hears the last of it, and then that
            return

    async def _give(self, ws, message: dict) -> bool:
        """Whether this page took it. A dead link can hold one for long, until the page is back."""
        if self.ws is not ws:
            return False
        sending, left = map(asyncio.ensure_future, (ws.send_json(message), self.changed.wait()))
        try:
            await asyncio.wait({sending, left}, return_when=asyncio.FIRST_COMPLETED)
            if self.ws is not ws and (not sending.done() or sending.exception()):
                return False
            sending.result()
            return True
        finally:
            sending.cancel()
            left.cancel()

    async def run(self, session) -> None:
        """`session`, a Dive from its browser's start, until it ends or `over` cancels it: the
        user's End counts from the first moment, before there is a paid call to end."""
        self.work, hearing = asyncio.ensure_future(session), asyncio.ensure_future(self.listen())
        if self.over:
            self.work.cancel()
        try:
            await self.work
        finally:
            hearing.cancel()

    async def receive_json(self) -> dict:
        self.begun = True
        if (message := await self.heard.get()) is None:
            raise WebSocketDisconnect(1001)
        return message

    async def listen(self) -> None:
        while not self.over:
            ws = self.ws
            if not ws:
                await self.changed.wait()
                continue
            # A new connection replaces one still half open, so wait on either.
            heard, changed = (asyncio.ensure_future(w) for w in (_read(ws),
                                                                 self.changed.wait()))
            try:
                await asyncio.wait({heard, changed}, return_when=asyncio.FIRST_COMPLETED)
                if heard.done() and self.ws is ws:  # not a page since replaced
                    if not isinstance(message := heard.result(), dict):
                        continue
                    self.heard.put_nowait(message)
                    if message.get("action") == "stop":
                        if self.dive:
                            self.dive.hung_up = True
                        if not self.begun:
                            self.over = True
                            self.work.cancel()
            except (KeyError, TypeError):  # a binary frame
                continue
            except (WebSocketDisconnect, RuntimeError, ValueError):
                if self.ws is ws:
                    self.ws = None
            finally:
                heard.cancel()
                changed.cancel()
        self.heard.put_nowait(None)


# --- The browser. ---

class StepError(RuntimeError):
    """Why a step can't be done, in words for the model."""


class RefusedError(StepError):
    """The page is there, and what the step names is not: another look can put that right."""


def _size(jpeg: str) -> bytes:
    """Its height and width, as the start of a JPEG (base64) says them."""
    head = base64.b64decode(jpeg[:2000])
    return head[(at := head.find(b"\xff\xc0") + 5):at + 4]


class _Cdp:
    """Chrome DevTools Protocol over the browser's own pipe: no port for anything else to find."""

    def __init__(self, reader, writer, heard):
        self.reader, self.writer, self.heard = reader, writer, heard
        self.count, self.waiting = 0, {}

    async def call(self, method: str, session: str | None = None, /, **params) -> dict:
        self.count = mine = self.count + 1
        answer = self.waiting[mine] = asyncio.get_running_loop().create_future()
        try:
            self.writer.write(json.dumps({"id": mine, "method": method, "params": params, **(
                {"sessionId": session} if session else {})}).encode() + b"\0")
            return await asyncio.wait_for(answer, ANSWER_SECONDS)
        except TimeoutError:  # one stuck page is a step to retry, not the end of the call
            raise StepError("the app did not answer in time") from None
        finally:
            self.waiting.pop(mine, None)

    async def listen(self) -> None:
        with suppress(asyncio.IncompleteReadError):
            while True:
                message = json.loads((await self.reader.readuntil(b"\0"))[:-1])
                if "id" not in message:
                    self.heard(message.get("sessionId"), message["method"], message["params"])
                elif (answer := self.waiting.pop(message["id"], None)) and not answer.done():
                    if "error" in message:
                        answer.set_exception(StepError(message["error"].get("message", "failed")))
                    else:
                        answer.set_result(message["result"])
        raise ConnectionError("Dive's browser closed")


def _quotes(words: str, said: str) -> bool:
    """Whether these words are among what the user said, whatever the punctuation."""
    quoted, heard = (f" {' '.join(_plain(text))} " for text in (words, said))
    return bool(quoted.strip()) and quoted in heard


def _plain(text: str) -> list[str]:
    return "".join(c if c.isalnum() else " " for c in text.casefold()).split()


def _names(name: str, said: str) -> bool:
    """Whether an agent's name was said: whole, or two words of it that say something together."""
    words = _plain(name.partition(" · ")[0])
    return any(_quotes(" ".join(part), said) for part in (words, *(
        pair for pair in itertools.pairwise(words) if len("".join(pair)) >= 8)))


def _carried(card: dict) -> str:
    return f"{card['to'] or card['request']}: {json.dumps(card['words'])}"


class Dive:
    """One open browser. `tell(frame)` reaches the user's device; `looked(screen)`, once there is
    a session to set it, gets the outline whenever it changed."""

    def __init__(self, tell, zone: str | None = None):
        self.base, self.tell, self.zone, self.looked = "", tell, zone, None
        self.rec = Recorder()  # nothing, until its session has one
        self.panes: dict[str, dict] = {}  # every pane as its page has it, from /api/state
        self.name = lambda pane: pane["pane_id"]  # to the user
        self.running: dict[asyncio.Future, str] = {}  # allowed, and not over yet
        # The last of what was said and done, by whom ("" for a request's end), for the model; all
        # the user said; how each request ended and how much they had said by then, none yet while
        # one waits; and those a step stopped waiting for.
        self.past: deque[list[str]] = deque(maxlen=200)
        self.spoken: list[list[str]] = []
        self.settled: dict[int, tuple[str, int] | None] = {}
        # Where on the call's clock the user's last word is, and when it came.
        self.said_at, self.spoke = 0, 0.0
        # The order now carried out: which handoff, and how far on that clock it goes (gpt_live);
        # how far a refusal has told its next choice to go; what was typed last, and how far that
        # went; and the order by which each agent was last messaged.
        self.order: tuple[str | None, int] = None, 0
        self.more, self.draft = 0, ("", 0)
        self.sent: dict[str, tuple[str | None, int]] = {}
        self.again = ""  # the user's words that ask for one of those again, as a step quotes them
        self.late: set[asyncio.Future] = set()
        self.say = None  # tells the voice what came late, and that a card waits
        self.announced: set[asyncio.Future] = set()  # those it was told of
        self.wanted = asyncio.Event()  # another order waits for its hands (gpt_live)
        self.hung_up = False  # the call is over: what has not begun does not
        self.by_hand = False  # the user's own tap, not a step, is what asks now
        self.typed, self.at = "", ""  # the last words it typed, on this page (verdict)
        self.clicked: dict = {}  # the control last clicked
        self.typed_for = ""  # the run of the agent whose page that was
        self.relayed = None  # the user's line those words start from, if they are theirs (relay)
        self.told_to = False  # and whether the step quotes them saying to tell this agent
        self.offered = "", 0  # the one it was to ask them about, and how much they had said
        self.stopped = None  # the order whose answer was held up to their words (Gate)
        # How much they had said when that was typed, and by the last message and the one before:
        # a length of speech().
        self.upto, self.passed = 0, (0, 0)
        # How each read and each write of the step under way ended (Gate).
        self.asked: list[asyncio.Future] = []
        self.held: list[asyncio.Future] = []
        self.worlds: dict[str, int] = {}  # frame -> the context divePage runs in
        self.used = 0  # the last number given: none is given twice
        self.loaded = 0.0  # when the page last listed was
        self.dated = None, 0.0  # the scratch page last listed, and when it had last changed
        self.moves = 0  # how often a page or a frame of it went elsewhere
        self.screen, self.doing = "", ""
        self.turn = 0  # moves on when the user takes over, which drops the steps left
        # Held for the user: how it was put to them, their answer, and how it ends (Gate).
        self.cards: dict[str, tuple[dict, asyncio.Future, asyncio.Future]] = {}
        self.size = b""  # of the live picture, as its frames have it
        self.shots: list[bytes] = []  # what the steps left to see, for the model alone (gpt_live)
        self.picture, self.seen = asyncio.Event(), asyncio.Event()
        self.jpeg = ""
        self.frames = deque(maxlen=8)  # the last sent to the user, by number: a tap names its own
        self.tasks: set[asyncio.Task] = set()
        self.lock = asyncio.Lock()  # one ui call at a time
        self.looking = asyncio.Lock()
        self.hands = asyncio.Lock()  # and one step, or one tap of the user's, within it

    # The requests it makes (Gate).

    def verdict(self, method: str, path: str, fields: list[tuple[str, str]]) -> str:
        """What happens to a request of this browser's: it runs ("read", or "typed": a message of
        its own), it is held until the user answers ("ask"), or it does not run and is answered
        as done ("pretend") or as not: "refuse"; "elsewhere", a step's, for another agent than the
        one whose page is open; "reworded", the model's own words for an agent. The one place
        that decides; anything it does not know is asked."""
        pane, what = _on_pane(path)
        if what in _VIEWS or path.startswith(_DEVICE):
            return "pretend"
        if method in ("GET", "HEAD"):  # a file has nowhere to go here, all of tmux-rc's least
            return "refuse" if path == "/api/export" or (
                ("download", "") in fields and path.startswith("/scratch/")) else "read"
        # The very words this Dive just typed (_do), sent from that box (click) to the agent on
        # screen, so the user sees who gets them. A button's message (Merge, an offer, a canned
        # reply) looks the same and is asked about, as are a password, a file and a key press.
        said, showing = _said(fields), self._showing()
        if what == "compose" and said and said == self.typed and showing == [pane] and (
                dict(fields).get("birth", "") == self.typed_for) and (
                self.draft[1] == self.order[1]) and _typed(fields):
            # Asked: a shell's command, an agent's own /command, an agent the user has not picked.
            shell = (self._pane(pane) or {}).get("tool") not in AGENTS  # or not known yet
            if not (self.by_hand or self.relayed or shell or said.startswith("/")):
                return "reworded"
            self.typed = ""
            return "typed" if self.by_hand or (self.told_to and not shell) else "ask"
        # A list beside the open agent holds other agents' answers, and two can read alike.
        return "elsewhere" if pane and showing and showing != [pane] and not self.by_hand else "ask"

    def _showing(self) -> list[str] | None:
        return parse_qs(urlsplit(self.at).fragment).get("pane")

    async def allowed(self, method: str, path: str, fields: list, receive, end) -> bool | None:
        """The user's answer to one held request; None if the page gave up on it."""
        ask, answer = secrets.token_hex(8), asyncio.get_running_loop().create_future()
        to, asks, _ = self.who(_on_pane(path)[0], fields)
        card = {"type": "dive_ask", "id": ask, "did": self.doing, "request": f"{method} {path}",
                "to": to, "asks": asks, "words": _words(fields),
                # Its words are all there is to it; anything else shows its request too.
                "plain": bool(to) and _on_pane(path)[1] in ("send", "compose"),
                # An answer's own words may leave out some of theirs.
                "said": self.lately() if _on_pane(path)[1] == "send" and not self.by_hand else ""}
        self.cards[ask] = card, answer, end
        gone, ok, began = asyncio.ensure_future(receive()), None, time.monotonic()
        self.rec.event("card", **{k: v for k, v in card.items()
                                  if k not in ("type", "words", "said")},
                       words=self.loggable(_on_pane(path)[0], card["words"]),
                       picture=self.rec.picture(self.jpeg))
        with suppress(Exception):  # a device that can't be asked has not allowed it
            try:
                await self.tell(card)
                if self.looked:
                    self._soon(self.looked(self.screen))
                await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
                ok = answer.result() if answer.done() else None
            finally:
                gone.cancel()
                del self.cards[ask]
                self.rec.event("card_end", id=ask, ok=ok, answered=answer.done(),
                               ms=round((time.monotonic() - began) * 1000))
                if ok:
                    self.running[end] = f"Allowed, not over yet, for {_carried(card)}"
                if self.looked:
                    self._soon(self.looked(self.screen))
                if end in self.announced and self.say:
                    self.announced.discard(end)
                    how = {True: "The user tapped Allow", False: "The user tapped Cancel"}
                    self._soon(self.say(f"{how.get(ok, 'The app gave up waiting')}, for "
                                        + _carried(card), quiet=True))
                await self.tell({"type": "dive_asked", "id": ask, "ok": bool(ok)})
        return ok

    def _pane(self, pane: str) -> dict | None:
        return self.panes.get(pane)

    def saw(self, state: bytes) -> None:
        """An answer of /api/state's: all panes, or `ids` for all and only those that changed."""
        state = json.loads(state)
        changed = {p["pane_id"]: p for p in state.get("panes", ())}
        known = self.panes | changed
        self.panes = {i: known[i] for i in state.get("ids", changed) if i in known}

    def loggable(self, pane: str, words: str) -> str:
        """A request's words for the recording: a pane at a password prompt may be sent one."""
        return "(not kept)" if (self._pane(pane) or {}).get("secret") else words

    def who(self, pane: str, fields: list) -> tuple[str, str | None, bool]:
        """A pane's name, what it asks, and whether these fields answer another question."""
        known = self._pane(pane)
        asks, to = (known or {}).get("question"), dict(fields).get("question")
        asks = asks if isinstance(asks, dict) else {}
        return (self.name(known or {"pane_id": pane}), asks.get("ask") or asks.get("prompt"),
                bool(known and to and to != asks.get("fp")))

    async def ended(self, end: asyncio.Future, news: str, same: int, how: str) -> None:
        """A request that changes something has ended: the model's prompt says so from now on,
        and the voice hears of one its step had stopped waiting for."""
        self.running.pop(end, None)
        self.past.append(["", news])
        if how:
            self.settled[same] = how, len(self.spoken)
        else:
            self.settled.pop(same, None)
        if self.looked:
            await self.looked(self.screen)
        if end in self.late and self.say:
            self.late.discard(end)
            await self.say(news)

    async def flag(self, words: str) -> bool:
        """The user says something is wrong: mark the moment in the recording, if there is one."""
        self.rec.event("flag", words=words[:500], page=self.at, screen=self.screen,
                       picture=self.rec.picture(self.jpeg))
        return self.rec.on()

    def heard(self, who: str, words: str, new: bool, at: int | None = None) -> None:
        """A caption, on the end of its speaker's line; both may be talking at once. What comes
        after a request's end is a line below it, and asks for it anew. So are the user's next words
        once a message is typed or asked for, but never the rest of a word."""
        if who == "User" and self.spoken and words[:1].isspace():
            began = len(self.speech()) - len(self.spoken[-1][1])
            new = new or began < max(self.upto, self.passed[1])
        if who == "User" and words.strip():
            self.said_at, self.spoke = at or self.said_at + 1, time.monotonic()
        since = itertools.takewhile(lambda line: line[0], reversed(self.past))
        line = None if new else next((line for line in since if line[0] == who), None)
        if line:
            line[1] += words
        else:
            self.past.append(line := [who, words])
            if who == "User":
                self.spoken.append(line)

    async def unsaid(self, order, asks: str, words: str, same: int, receive) -> str | None:
        """Why a step's request may not go, once the user has stopped talking: an order is handed
        over while they still speak it, in parts, and more than once. Empty if it may; None if
        they talk on."""
        again, by = self.again, time.monotonic() + TALK_SECONDS
        gone, wait = asyncio.ensure_future(receive()), 0
        try:
            while True:
                await asyncio.wait({gone}, timeout=max(wait, 0))
                if gone.done():
                    return "the page stopped waiting"
                wait = self.spoke + QUIET_SECONDS - time.monotonic()
                if wait <= 0 or time.monotonic() > by:
                    break
        finally:
            gone.cancel()
        if wait <= 0 and self.said_at > order[1]:
            self.more = self.said_at
            return ("the user said more after this order was handed over, and it goes only whole. "
                    "Do now what all of it asks for, typing it anew: "
                    f'"{self.lately()}"')
        if words and words == self.draft[0] and self.relayed and not words.startswith(self.relay(
                self.relayed)):  # captions come late
            return "more of the user's words have come in since that was typed: type it anew"
        if words and words == self.draft[0] and self.draft[1] != order[1]:
            return "that message was typed for an earlier order: type it anew first"
        last = self.sent.get(asks, order)
        if last[0] != order[0] and self.said_at <= last[1]:
            return "this agent has been sent a message for these same words, and that one stands"
        return self.already(same, again) or (None if wait > 0 else "")

    def speech(self) -> str:
        return "\n".join(words for _, words in self.spoken)

    def lately(self) -> str:
        """What the user said since the last message, or the end of it."""
        words = " ".join(self.speech()[self.passed[1]:].split())
        return words if len(words) <= 600 else f"… {words[-600:]}"

    def relay(self, said: object, sees: object = ()) -> str:
        """The user's lines from this one on, as a message to an agent (relay.py)."""
        names = [name for pane in self.panes.values() for name in (
            pane.get("label"), pane.get("title"), *(
                name for pr in pane.get("prs") or ()
                for name in (f"#{pr.get('number')}", pr.get("title"))))]
        try:
            return relay.message([words for _, words in self.spoken], said, sees or (),
                                 [name for name in names if name])
        except relay.RelayError as e:
            raise StepError(str(e)) from None

    def _pick(self, said: object, told: str) -> None:
        """Whether the user picked the agent on screen for their words from this line on: by its
        name, or in reply to being asked about it, as the step is stopped for if they did not. A
        card asks when that was not settled either."""
        pane = (self._showing() or [""])[0]
        known, spoken = self._pane(pane) or {"pane_id": pane}, self.speech()
        name, reply, asked = self.name(known), "", False
        for who, words in itertools.takewhile(lambda line: line[0], reversed(self.past)):
            if asked := who != "User" and "?" in words and _names(name, words):
                break
            reply = f"{words}\n{reply}" if who == "User" else reply
        # In this message, and since the last one: what picked an agent then does not now. Nor does
        # a quote alone: a guess comes with the words it was guessed from.
        since = spoken[self.passed[self.passed[1] < len(spoken)]:]
        offered = self.offered[0] == pane and self.offered[1] < len(spoken)
        self.told_to = all(_quotes(told, words) for words in (self.relay(said), since)) and (
            _names(name, since) or (asked and offered and _quotes(told, reply)))
        if self.told_to:
            self.offered = "", 0
        elif known.get("tool") in AGENTS and not (asked or offered):  # a shell's gets a card
            self.offered = pane, len(spoken)
            if _names(name, since):
                raise RefusedError(
                    f"nothing was typed yet: the user's words hold the name of {name}, but `told` "
                    "does not quote it. If they said to tell, ask or answer it, quote those words "
                    "as `told` and do this again now, without asking them. If they only spoke of "
                    "it, ask them whether to tell it")
            raise RefusedError(
                f"nothing was typed: the user has not said to tell {name}. Stop here and ask them "
                "whether to, by its name: their yes, quoted as `told`, sends it")

    def already(self, same: int, again: str) -> str:
        """Why not to make this very request again: it was made, or cancelled, and only the user's
        words since, which the step has to quote, ask for it anew. Empty if it may go."""
        if same not in self.settled:
            return ""
        if not (end := self.settled[same]):
            return "this still waits for the user's Allow"
        how, before = end
        said = " ".join(" ".join(words for _, words in self.spoken[before:]).split())
        if _quotes(again, said):
            return ""
        return f"this was {how} before, and " + (
            "goes again only if the user has since asked for it: then give this step their words "
            f'for that as `again`. They said: "{said[-300:]}"' if said else
            "the user has not spoken since")

    def standing(self) -> str:
        """What was said and done last, and what waits for the user's Allow."""
        waits = [f"Waiting for the user to tap Allow, for {_carried(card)}"
                 for card, *_ in self.cards.values()]
        marks = {id(line): f" {relay.mark(n)}" for n, line in enumerate(self.spoken, 1)}
        past = [f"{who}{marks.get(id(line), '')}: {' '.join(said.split())}" if who else said
                for line in self.past for who, said in [line]]
        return "\n".join([*past, *self.running.values(), *waits])

    def _frame(self) -> dict:
        n = self.frames[-1][0] + 1 if self.frames else 1
        self.frames.append((n, self.jpeg))
        return {"type": "dive_frame", "n": n, "jpeg": self.jpeg}

    def showing(self) -> list[dict]:
        """What a device that comes back has missed: the picture, and all that waits on it now."""
        return [{"type": "dive_back"}, self._frame(),
                *(card for card, *_ in self.cards.values())]

    async def told(self, action: str, data: dict) -> None:
        """What the user did on their device: answered a held request, or touched the picture."""
        if action == "dive_seen":
            self.seen.set()
        elif action == "dive_hand":
            await self.hand(data)
        elif action == "dive_shown":  # as its "card" event has it
            self.rec.event("card_shown", id=str(data.get("id"))[:16])
        elif (held := self.cards.get(str(data.get("id")))) and not held[1].done():
            held[1].set_result(data.get("ok") is True)

    # Its pages.

    def _heard(self, session, method, params):
        if session != getattr(self, "ui", None):
            return
        if method == "Runtime.executionContextCreated":
            context = params["context"]
            if context["name"] == "dive":
                self.worlds[context["auxData"]["frameId"]] = context["id"]
        elif method.startswith(("Page.navigatedWithin", "Page.frameNavigated")):
            self.moves += 1
        if method == "Page.navigatedWithinDocument":  # as the app does from page to page
            self.at, self.typed = params["url"], ""
        elif method == "Page.frameNavigated" and not params["frame"].get("parentId"):
            frame = params["frame"]
            self.at, self.typed = frame["url"] + frame.get("urlFragment", ""), ""
        elif method == "Page.screencastFrame":
            size = _size(params["data"])
            self.size = self.size or size
            if size == self.size:  # else a close-up (_zoom)
                self.jpeg = params["data"]
                self.picture.set()
            self._soon(self._again(params["sessionId"]))
        elif method == "Fetch.requestPaused":  # no page but this app's, whatever is clicked
            known = params["request"]["url"].startswith((f"{self.base}/", "about:"))
            self._soon(self.cdp.call(f"Fetch.{'continue' if known else 'fail'}Request", self.ui,
                                     requestId=params["requestId"],
                                     **({} if known else {"errorReason": "Aborted"})))
        elif method == "Page.javascriptDialogOpening":  # what it asks about is held by the Gate
            self._soon(self.cdp.call("Page.handleJavaScriptDialog", self.ui, accept=True))

    def _soon(self, work):
        task = asyncio.ensure_future(work)
        self.tasks.add(task)
        task.add_done_callback(lambda t: (self.tasks.discard(t), t.cancelled() or t.exception()))

    async def _again(self, frame):
        await asyncio.sleep(FRAME_SECONDS)
        await self.cdp.call("Page.screencastFrameAck", self.ui, sessionId=frame)

    async def _page(self, url: str) -> str:
        target = await self.cdp.call("Target.createTarget", url="about:blank", width=WIDTH,
                                     height=HEIGHT)
        session = (await self.cdp.call("Target.attachToTarget", targetId=target["targetId"],
                                       flatten=True))["sessionId"]
        if url == "about:blank":
            return session
        self.ui = session
        for ready in ("Page.enable", "Runtime.enable", "DOM.enable"):
            await self.cdp.call(ready, session)
        await self.cdp.call("Emulation.setDeviceMetricsOverride", session, width=WIDTH,
                            height=HEIGHT, deviceScaleFactor=1, mobile=False)
        if self.zone:  # "until 9" is the user's 9, not this machine's
            with suppress(StepError):  # a zone Chromium does not know
                await self.cdp.call("Emulation.setTimezoneOverride", session,
                                    timezoneId=self.zone)
        await self.cdp.call("Page.addScriptToEvaluateOnNewDocument", session,
                            source="globalThis.inDive = true")  # for the app, wherever it goes
        await self.cdp.call("Page.addScriptToEvaluateOnNewDocument", session, source=_PAGE,
                            worldName="dive")
        await self.cdp.call("Fetch.enable", session, patterns=[{"resourceType": "Document"}])
        await self.cdp.call("Page.navigate", session, url=url)
        return session

    async def _run(self, session: str, code: str, world: int | None = None):
        out = await self.cdp.call(
            "Runtime.evaluate", session, expression=code, awaitPromise=True, returnByValue=True,
            **({"contextId": world} if world else {}))
        if wrong := out.get("exceptionDetails"):
            text = wrong.get("exception", {}).get("description") or wrong["text"]
            raise RefusedError(text.partition("\n")[0].removeprefix("Error: "))
        return out["result"].get("value")

    async def _on(self, frame: str, code: str):
        if frame not in self.worlds:
            raise StepError("the page is still loading")
        return await self._run(self.ui, f"divePage.{code}", self.worlds[frame])

    async def _frames(self) -> tuple[str, dict | None]:
        """The app's own frame, and the scratch page showing in it: {id, x, y, url}."""
        tree = (await self.cdp.call("Page.getFrameTree", self.ui))["frameTree"]
        main = tree["frame"]["id"]
        for child in tree.get("childFrames", ()):
            frame = child["frame"]
            if not frame["url"].startswith(f"{self.base}/scratch/"):
                continue
            with suppress(StepError):  # not drawn
                owner = (await self.cdp.call("DOM.getFrameOwner", self.ui,
                                             frameId=frame["id"]))["backendNodeId"]
                quad = (await self.cdp.call("DOM.getBoxModel", self.ui,
                                            backendNodeId=owner))["model"]["content"]
                x, y, right, bottom = *quad[:2], *quad[4:6]
                hit = await self.cdp.call("DOM.getNodeForLocation", self.ui,
                                          x=int((x + right) / 2), y=int((y + bottom) / 2),
                                          includeUserAgentShadowDOM=False)
                if right > x and hit.get("frameId") in (frame["id"], main) and (
                        hit["frameId"] == frame["id"] or hit["backendNodeId"] == owner):
                    return main, {"id": frame["id"], "x": x, "y": y, "url": frame["url"]}
        return main, None

    async def _outline(self, frame: str) -> str:
        got = await self._on(frame, f"outline({self.used})")
        self.used, self.loaded = got["used"], got["loaded"]
        return got["text"]

    def day(self, at: float) -> str:
        """That moment on the user's clock."""
        zone = None
        with suppress(ValueError, KeyError, OSError):  # no such zone
            zone = ZoneInfo(self.zone or "")
        return f"{datetime.fromtimestamp(at, zone).astimezone(zone):%A, %B %-d, %Y, %-I:%M %p}"

    def _changed(self, path: str, loaded: float) -> str:
        """When a scratch folder's page last changed, as it stood when loaded: it reads as if of
        today, however old."""
        root, parts = scratch.configured(), unquote(urlsplit(path).path).split("/")[2:]
        cut = 2 if parts[0] == scratch_markdown.ARCHIVE else 1
        name, rest = "/".join(parts[:cut]), "/".join(parts[cut:])
        with suppress(OSError):  # going as we look
            if not (root and (card := scratch.viewed(Path(root), name))) or (
                    rest not in ("", card["page"].name)):
                return ""
            at = card["page"].stat().st_mtime
            if self.dated[0] != (path, loaded):
                self.dated = (path, loaded), at
            return f", last changed {self.day(self.dated[1])}" + (
                "; a newer one is there since" if at != self.dated[1] else "")
        return ""

    async def look(self) -> str:
        """The outline of all that shows, sent on when it is news."""
        async with self.looking:  # or two would give out the same numbers
            main, inner = await self._frames()
            screen = await self._outline(main)
            if inner:
                try:
                    page = await self._outline(inner["id"])
                except StepError as e:
                    page = f"({e})"
                at = inner["url"].removeprefix(self.base)
                changed = await asyncio.to_thread(self._changed, at, self.loaded)
                screen += f"\n\nInside the scratch page {at}{changed}:\n{page}"
        if screen != self.screen:
            self.screen = screen
            self.rec.event("screen", page=self.at, text=screen)
            if self.looked:
                await self.looked(screen)
        return screen

    # Its hands.

    async def run(self, steps: list[dict]) -> dict:
        """The steps in order, until one can't be done or the user takes over."""
        async with self.lock:
            mine, done, saved, why = self.turn, 0, 0, None
            for n, step in enumerate(steps[:STEPS], 1):
                page, moves = self.at, self.moves
                began, shot = time.monotonic(), self.rec.picture(self.jpeg)
                self.secret = True  # until it is known not to be
                did, sent, why = await self._step(step, mine)
                done, saved = done + did, saved + sent
                self.rec.event("step", step={**step, "text": "(not kept)"} if self.secret
                               and "text" in step else step, page=page, then=self.at,
                               result=str(why or "ok"), requests=sent,
                               ms=round((time.monotonic() - began) * 1000), picture=shot)
                if why:
                    break
                if self.moves != moves and n < len(steps[:STEPS]):
                    with suppress(StepError):  # the next step may leave it
                        await self._shoot()
            with suppress(StepError):
                await self.look()
            if any(step.get("do") != "zoom" for step in steps):
                with suppress(StepError):  # the call's own video reaches the model once an order
                    await self._shoot()
            return {"status": "stopped" if why else "ok", "steps_done": done,
                    # Let through and done by tmux-rc: 0 after a send means it did not go.
                    "requests_done": saved,
                    **({"reason": str(why)[:1200]} if why else {}),
                    **({"next": "Choose from the screen as it is now, or take another way there",
                        "screen": self.screen} if isinstance(why, RefusedError) else {})}

    async def _step(self, step: dict, mine: int) -> tuple[bool, int, object]:
        """Whether it was done, how many requests it had tmux-rc do, and why to go no further."""
        self.asked, self.held = asked, held = [], []
        did = False
        try:
            async with self.hands:
                if mine != self.turn:
                    raise StepError("the user took over")  # noqa: TRY301 - one way out
                self.by_hand = False
                self.again = str(step.get("again") or "")
                self.doing = str(step.get("name") or step.get("key") or step.get("do"))[:90]
                await self._do(step)
            did = True
            await self._settle()
            slow = set()
            if asked:  # a send may look something up first
                _, slow = await asyncio.wait(asked, timeout=READ_SECONDS)
                await self._settle()
            if slow and not held:
                raise StepError("the app is still loading")  # noqa: TRY301
        except StepError as e:
            return did, 0, e
        if not held:
            return True, 0, None
        # What the step asked of the daemon, before anything that builds on it.
        ended, waiting = await asyncio.wait(held, timeout=TAP_SECONDS)
        if self.say and any(end in waiting for *_, end in self.cards.values()):
            # Said here, not from the step's result: that is spoken seconds later, when the user
            # may have tapped. The step waits on for what became of it.
            self._soon(self._announce(waiting))
            either = [asyncio.ensure_future(asyncio.wait(held)),
                      asyncio.ensure_future(self.wanted.wait())]
            try:
                await asyncio.wait(either, timeout=HOLD_SECONDS,
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for one in either:
                    one.cancel()
            ended, waiting = ({e for e in held if e.done() is done} for done in (True, False))
        sent = sum(e.result() is None for e in ended)
        if not waiting:
            await self._settle()
            return True, sent, next(filter(None, (e.result() for e in held)), None)
        self.late |= waiting
        carded = any(end in waiting for *_, end in self.cards.values())
        return True, sent, ("waiting for the user to tap Allow or Cancel; what is on the card "
                            "is not done yet" if carded else "tmux-rc is still doing it")

    async def _announce(self, ends: set[asyncio.Future]) -> None:
        up = {end: card for card, answer, end in self.cards.values()
              if end in ends and not answer.done()}
        if up:
            self.announced |= up.keys()
            await self.say("Waiting for the user to tap Allow, for "
                           + "; ".join(map(_carried, up.values())))

    async def _settle(self) -> None:
        await asyncio.sleep(0.03)  # a click's navigation starts
        with suppress(StepError):
            main, inner = await self._frames()
            await self._on(main, "settled()")
            if inner:
                await self._on(inner["id"], "settled()")

    async def drawn(self) -> None:
        """Once the app has started and held still, so the first request needs no look, or has
        been read a few times all the same: a busy fleet never does."""
        reads = []
        while len(reads) < 8 and (len(reads) < 2 or reads[-1] != reads[-2]):
            await asyncio.sleep(0.25)
            with suppress(StepError):
                now = await self.look()  # checked after, as it may be reloading
                reads = [*reads, now] if await self._run(
                    self.ui, "document.documentElement.matches('.booted:not(.unstyled)')") else []

    async def _meant(self, step: dict, frames: list[str]) -> tuple[tuple[int, str], str]:
        """The control a step is for, what it is called, and its frame: the one with its number,
        or else the only one on screen with its name. The backend rereads its own old steps, so
        late in a call it sends numbers of rows since redrawn. One that now holds something else,
        or a name two controls have, is refused rather than guessed at."""
        ref, name = 0 if step.get("ref") is None else step["ref"], step.get("name")
        if type(ref) is not int or not isinstance(name, str | None):
            raise RefusedError("ref is a control's number on the screen, and name its name")
        got = []
        for frame in frames:
            got.append((one := await self._on(frame, f"meant({ref}, {json.dumps(name)})"), frame))
            if one.get("sure"):
                return (ref, one["now"]), frame
        same, like = ([(tuple(n), f) for one, f in got for n in one[k]] for k in ("same", "like"))
        if len(found := same or like) == 1:
            return found[0]
        now = next((one["now"] for one, _ in got if one["now"]), None)
        raise RefusedError(
            f"{len(found)} controls here are called {json.dumps(name)}: give the number of one"
            if found else f"{ref} is now {json.dumps(now)}, not what the step is for" if now
            else f"there is no control {json.dumps(name or ref)} on this page now")

    async def _do(self, step: dict) -> None:
        what, said = step.get("do"), step.get("said")
        if said is not None and step.get("text"):  # it would take the lines for a spoiled draft
            raise StepError("give `said` alone, without `text`: tmux-rc writes the user's lines "
                            "from there to now, their orders to you included, which is fine")
        main, inner = await self._frames()
        self.secret = what == "type"
        it, frame = "0", inner["id"] if inner else main  # what a scroll of no named area scrolls
        if what == "type" and step.get("ref") is None and step.get("name") is None:
            step = {**step, **self.clicked}  # as people do: click the box, then type
        if what in ("click", "type") or step.get("ref") is not None:
            (ref, called), frame = await self._meant(
                step, [main, *([inner["id"]] if inner else ())])
            it = f"{ref}, {json.dumps(called)}"

        async def find(what: str) -> dict:
            at, (main, inner) = await self._on(frame, what), await self._frames()
            if frame != main:
                if inner and frame == inner["id"]:
                    at |= {"x": inner["x"] + at["x"], "y": inner["y"] + at["y"]}
                    if await self._on(main, f"inReport({at['x']}, {at['y']})"):
                        return at
                raise RefusedError("that part of the scratch page is covered or gone")
            return at
        if what in ("click", "type"):
            typing = json.dumps({"type": what == "type", "said": bool(said)})
            place = f"place({it}, {typing})"
            at = await find(place)
            if at["type"]:  # their words, given with the click on a field, go in it
                what = "type"
            self.secret = at["secret"]
            if at["select"] and what == "type":
                text = json.dumps(str(step.get("text") or ""))
                await self._on(frame, f"choose({it}, {text})")
                return
            self.doing = called or self.doing
            if what == "type":
                self.told_to = False
            if what == "type" and said is not None:
                self._pick(said, str(step.get("told") or ""))
            self.clicked = {"ref": ref, "name": called}
            await self.click(at["x"], at["y"], lambda: find(place))
            if what == "type":
                await self._key("a", 65, commands=["selectAll"])
                self.typed = str(step.get("text") or "") if said is None else self.relay(
                    said, step.get("sees"))
                # To the newest line, it is to whatever that is once it goes.
                self.relayed, self.upto = said, len(self.speech())
                self.draft = self.typed, self.order[1]
                pane = self._pane((self._showing() or [""])[0]) or {}
                self.typed_for = str(pane.get("birth") or "")
                await self.cdp.call("Input.insertText", self.ui, text=self.typed)
                if step.get("enter") is True:
                    await self._key("Enter", 13)
        elif what == "scroll":
            if (to := "down" if step.get("to") is None else str(step["to"])) not in SCROLLS:
                raise StepError(f"scroll to one of {', '.join(SCROLLS)}")
            at = await find(f"area({it})")
            await self.scroll(at["x"], at["y"], SCROLLS[to])
        elif what == "key":
            if str(step.get("key")) not in KEYS:
                raise StepError(f"keys are {', '.join(KEYS)}")
            if step["key"] != "Enter":  # which may move to a button
                self.typed = ""
            await self._key(step["key"], KEYS[step["key"]])
        elif what == "back":
            past = await self.cdp.call("Page.getNavigationHistory", self.ui)
            before = past["entries"][:past["currentIndex"]]
            if not before or not before[-1]["url"].startswith(self.base):  # out of the app
                raise RefusedError("there is nothing to go back to: this is the first page")
            await self._run(self.ui, "history.back()")
        elif what == "zoom":
            await self._zoom(step.get("area"))
        else:
            raise StepError("unknown step")

    async def _zoom(self, area) -> None:
        """A sharp picture of one area, given in pixels as the model saw it, and a little round
        it. Chromium draws the live picture that way too for a frame or two, fitted to the page's
        size and labelled as it. _heard drops those by their shape, so it is never the page's."""
        left, top, right, bottom = area if isinstance(area, list) and len(area) == 4 and all(
            type(edge) in (int, float) for edge in area) else (0, 0, 0, 0)
        if not (0 <= left < right <= WIDTH and 0 <= top < bottom <= HEIGHT):
            raise StepError("area is four numbers: left, top, right and bottom, in pixels of the "
                            f"{WIDTH} by {HEIGHT} picture")
        x, y = max(left - 40, 0), max(top - 40, 0)
        wide, high = min(right + 40, WIDTH) - x, min(bottom + 40, HEIGHT) - y
        if abs(wide / high - WIDTH / HEIGHT) < 0.02:
            high *= 1.05  # blank, past the page's end
        near = await self._shoot(clip={
            "x": x, "y": y, "width": wide, "height": high,
            "scale": min(ZOOM, WIDTH / wide, HEIGHT / high)})
        self.rec.event("zoom", picture=self.rec.picture(near))

    async def _shoot(self, **what) -> str:
        shot = (await self.cdp.call("Page.captureScreenshot", self.ui, format="jpeg", quality=80,
                                    **what))["data"]
        self.shots.append(base64.b64decode(shot))
        return shot

    async def _mouse(self, kind: str, x: float, y: float, **more) -> None:
        await self.cdp.call("Input.dispatchMouseEvent", self.ui, type=kind, x=x, y=y, **more)

    async def click(self, x: float, y: float, again=None) -> str:
        """Press there; `again` looks a step's control up once more, right before.
        Gives the control that was under it."""
        main, _ = await self._frames()
        at = await self._on(main, f"steady({x}, {y})")
        x, y, on = at["x"], at["y"], at["on"]
        if self.by_hand and on:
            self.doing = on
        if not at["own"]:  # not the box it typed in, nor that box's Send
            self.typed = ""
        await self.tell({"type": "dive_at", "x": x, "y": y, "press": True})
        await self._mouse("mouseMoved", x, y)
        if again:
            at = await again()
            x, y = at["x"], at["y"]
        for kind in ("mousePressed", "mouseReleased"):
            await self._mouse(kind, x, y, button="left", clickCount=1)
        return on

    async def scroll(self, x: float, y: float, by: float) -> None:
        await self.tell({"type": "dive_at", "x": x, "y": y})
        await self._mouse("mouseWheel", x, y, deltaX=0, deltaY=by)

    async def _key(self, key: str, code: int, commands=()) -> None:
        text = {"text": "\r"} if key == "Enter" else {}
        for kind in ("rawKeyDown" if not text else "keyDown", "keyUp"):
            await self.cdp.call("Input.dispatchKeyEvent", self.ui, type=kind, key=key, code=key,
                                windowsVirtualKeyCode=code, **(text if kind == "keyDown" else {}),
                                **({"commands": list(commands)} if kind == "rawKeyDown" else {}))

    async def hand(self, data: dict) -> None:
        """The user's own tap or scroll on the picture: it wins, and drops the steps left."""
        self.turn += 1
        x, y, by = (float(data.get(k) or 0) for k in ("x", "y", "by"))
        if not (0 <= x <= WIDTH and 0 <= y <= HEIGHT):
            return
        page, shot, on = self.at, None if by else self.rec.picture(
            next((jpeg for n, jpeg in self.frames if n == data.get("n")), "")), None
        # Between two steps, never inside one: a tap while a message is typed would move it.
        with suppress(StepError):  # a page still loading misses a tap; the call goes on
            async with self.hands:
                self.by_hand, self.doing = True, "your own tap"
                self.asked, self.held = [], []  # what it asks for is not the last step's
                on = await (self.scroll(x, y, by) if "by" in data else self.click(x, y))
        self.rec.event("tap", x=round(x), y=round(y), **({"by": by} if by else {"on": on}),
                       page=page, picture=shot)

    # Its call (gpt_live).

    async def offer(self) -> str:
        return await self._run(self.peer, "divePeer.offer()")

    async def accept(self, sdp: str) -> None:
        try:
            await self._run(self.peer, f"divePeer.answer({json.dumps(sdp)})")
        except StepError as e:
            raise live_providers.Unreachable(str(e)) from None

    async def hear(self, pcm16k: bytes) -> None:
        self._soon(self._run(self.peer, f'divePeer.hear("{base64.b64encode(pcm16k).decode()}")'))

    async def _show(self) -> None:
        """The newest picture to the call at once, and to the user as soon as their device has
        drawn the last: on a slow link pictures would otherwise queue ahead of the sound."""
        async def user():
            shown = ""
            while True:
                if shown == self.jpeg:
                    await asyncio.sleep(0.05)
                    continue
                shown = self.jpeg
                self.seen.clear()
                await self.tell(self._frame())
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.seen.wait(), UNSEEN_SECONDS)
        self._soon(user())
        while True:
            with suppress(TimeoutError):  # a still screen says nothing of a call cut off
                await asyncio.wait_for(self.picture.wait(), VIEW_SECONDS)
            self.picture.clear()
            with suppress(StepError):  # one picture lost, not the call
                if await self._run(self.peer, f'divePeer.see("{self.jpeg}")') == "failed":
                    raise live_providers.Unreachable("The call's sound and picture were cut off")

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(VIEW_SECONDS)
            if not self.lock.locked():
                with suppress(StepError):
                    await self.look()


@asynccontextmanager
async def _door(app, dive: Dive):
    """The Gate, on a loopback port only this Dive's browser is told of, and the only place that
    browser can reach (_isolated). Its address."""
    server = uvicorn.Server(uvicorn.Config(Gate(app, dive), lifespan="off", log_config=None,
                                           access_log=False, timeout_graceful_shutdown=1))
    server.capture_signals = nullcontext  # stopping the daemon is the daemon's own server's
    with socket.create_server(("127.0.0.1", 0)) as door:
        serving = asyncio.ensure_future(server.serve(sockets=[door]))
        try:
            yield f"http://127.0.0.1:{door.getsockname()[1]}"
        finally:
            server.should_exit = True
            await serving


@asynccontextmanager
async def surface(app, tell, zone: str | None = None):
    """An open Dive on `app`, this daemon's own, killed with all it started on the way out, or
    with the daemon."""
    if not (exe := browser()):
        raise live_providers.Unreachable(unavailable())
    dive, began = Dive(tell, zone), time.monotonic()
    async with _door(app, dive) as dive.base, _browser(exe, dive):
        logger.info("[dive] browser %s up in %.1fs", dive.pid, time.monotonic() - began)
        yield dive


@asynccontextmanager
async def _browser(exe: str, dive: Dive):
    """Its browser, on the pipe `dive.cdp` speaks, with the app and the call's page open."""
    # Files, not bare descriptors: closed whenever its start is cut short.
    (to_read, to_write), (from_read, from_write) = (
        (os.fdopen(r, "rb", 0), os.fdopen(w, "wb", 0)) for r, w in (os.pipe(), os.pipe()))
    with (to_read, to_write, from_read, from_write,
          tempfile.TemporaryDirectory(prefix="tmux-rc-dive-",
                                      ignore_cleanup_errors=True) as profile,
          ExitStack() as open_ends):
        its = to_read.fileno(), from_write.fileno()
        argv = [*_isolated(exe, profile, dive.base), "--remote-debugging-pipe",
                "--autoplay-policy=no-user-gesture-required", "--disable-smooth-scrolling",
                "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                # A sandboxed scratch page in the app's own process, so one connection reaches it.
                "--disable-features=IsolateSandboxedIframes", "--block-new-web-contents",
                "about:blank"]
        with _shell(["sh", "-c", f'exec "$@" 3<&{its[0]} 4>&{its[1]}', "sh", *argv],
                    pass_fds=its, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL) as proc:
            to_read.close()
            from_write.close()
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader(limit=2**26)
            hears, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), from_read)
            open_ends.callback(hears.close)
            writer, _ = await loop.connect_write_pipe(asyncio.BaseProtocol, to_write)
            open_ends.callback(writer.abort)  # what is unsent goes with it
            dive.cdp = _Cdp(reader, writer, dive._heard)  # noqa: SLF001
            dive.pid = proc.pid
            listen = asyncio.ensure_future(dive.cdp.listen())
            work = [listen]
            try:
                try:
                    async with asyncio.timeout(LOAD_SECONDS):
                        await dive._page(f"{dive.base}/m/")  # noqa: SLF001
                        dive.peer = await dive._page("about:blank")  # noqa: SLF001
                        await dive._run(dive.peer, _PEER.replace(  # noqa: SLF001
                            "WIDTH", str(WIDTH), 1).replace("HEIGHT", str(HEIGHT), 1))
                        await dive.cdp.call("Page.startScreencast", dive.ui, format="jpeg",
                                            quality=60, maxWidth=WIDTH, maxHeight=HEIGHT)
                        work += [asyncio.ensure_future(dive._show()),  # noqa: SLF001
                                 asyncio.ensure_future(dive._watch())]  # noqa: SLF001
                        dive.work = work
                        await dive.drawn()
                except TimeoutError:
                    raise live_providers.Unreachable(
                        "Dive's browser could not load tmux-rc. Try again.") from None
                yield
            finally:
                for _, answer, _ in dive.cards.values():
                    if not answer.done():
                        answer.set_result(False)
                for task in (*work, *dive.tasks):
                    task.cancel()
                await asyncio.gather(*work, *dive.tasks, return_exceptions=True)
