"""Dive's own browser: tmux-rc's desktop UI in a headless Chromium on this machine, which a live
voice session (gpt_live) watches as video and works with a real mouse and keyboard, while the
user watches it from a phone. Why it is built this way: docs/design/dive-mode.md."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketDisconnect

from . import live_providers
from .scratch_sidecars import _isolated, _shell, browser

logger = logging.getLogger(__name__)
WIDTH, HEIGHT = 1120, 700  # just past the desktop breakpoint: its text stays legible on a phone
FRAME_SECONDS = 0.15  # between pictures, at the fastest
START_SECONDS = 20
STEPS = 8  # one call's, at most: then the model looks again
VIEW_SECONDS = 1.0  # between looks for a change the user or the app made
AGENT = "tmux-rc-dive/"  # and this browser's own token: how the daemon knows its requests
_PAGE, _PEER = (Path(__file__).with_name(n).read_text() for n in ("dive_page.js", "dive_peer.js"))
KEYS = {"Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8, "Delete": 46, "PageUp": 33,
        "PageDown": 34, "End": 35, "Home": 36, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39,
        "ArrowDown": 40}


def unavailable() -> str | None:
    """Why this host can't Dive, or None."""
    return None if browser() else (
        "Dive needs a browser on this machine: npx playwright install chromium-headless-shell")


# --- What its requests may do. The daemon decides, whatever the page or the model says. ---

_open: dict[str, Dive] = {}  # token -> the browser it belongs to
driving: ContextVar[bool] = ContextVar("driving", default=False)  # this request is a Dive's
# Answered without running, as each would change the user's own view of a pane (its tmux focus,
# its window's size, its app's scroll) or speak for a real device.
_PRETEND = re.compile(r"/api/(panes/[^/]+/(select|fit|wheel|click)|client-error|push/.*)")
_READS = {"/api/launchers/models", "/api/side-by-side/source"}  # POSTs that only ask


class Gate:
    """Every request a Dive's browser makes that could change something waits for the user's own
    Allow, on their device. Known by its User-Agent, which covers all it can send (workers and
    sockets included). Reads go through, marked `driving`, so none counts as the user looking."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        agent = Headers(scope=scope).get("user-agent", "") if scope["type"] != "lifespan" else ""
        if AGENT not in agent:
            return await self.app(scope, receive, send)
        driving.set(True)
        dive = _open.get(agent.rpartition(AGENT)[2])
        path = scope["path"]
        if scope["type"] == "websocket":  # a Dive starts no Live or Chat of its own
            return await send({"type": "websocket.close", "code": 1008, "reason": "Not in a Dive"})
        if scope["method"] in ("GET", "HEAD") or (path in _READS and dive):
            return await self.app(scope, receive, send)
        if _PRETEND.fullmatch(path):
            return await JSONResponse({"ok": True, "sent": False, "attached": False})(
                scope, receive, send)
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return None
            body, more = body + message.get("body", b""), message.get("more_body", False)
        if not dive or not await dive.allowed(scope["method"], path, body, receive):
            return await JSONResponse({"detail": "Not allowed: you tapped Cancel, or the Dive "
                                                 "ended"}, 403)(scope, receive, send)
        whole = iter([{"type": "http.request", "body": body, "more_body": False}])

        async def replay():
            return next(whole, None) or await receive()
        return await self.app(scope, replay, send)


def _fields(body: bytes) -> list[tuple[str, str]]:
    """What a request carries, a form's or JSON's; a file by its name."""
    try:
        return [(k, str(v)) for k, v in json.loads(body).items()]
    except (ValueError, AttributeError):
        part = (rb'name="(\w+)"(?:; filename="([^"]*)")?[^\r]*\r\n(?:[\w-]+:[^\r]*\r\n)*\r\n'
                rb"(.*?)\r\n--")
        return [(k.decode(), (name or value).decode(errors="replace"))
                for k, name, value in re.findall(part, body, re.DOTALL)]


def _message(path: str, body: bytes) -> bool:
    """A message written in an agent's own message box, which the user asked for by voice and
    watches go: no tap. Not a password, a file, or one the app held to be confirmed; and never a
    key press, which can break off work or pick an option (/send)."""
    kinds = {k for k, _ in _fields(body)}
    return (bool(re.fullmatch(r"/api/panes/[^/]+/compose", path)) and "text" in kinds
            and kinds <= {"text", "birth", "scratch", "view", "shot"})


# --- The user's device. ---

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

    @classmethod
    async def rejoined(cls, ws, session: str) -> bool:
        """Whether `ws` was the open Dive's own page coming back, served here until it left."""
        line = cls.current
        if not line or line.over or line.session != session:
            return False
        await ws.send_json({"type": "status", "status": "listening", "frame_ms": 40})
        for again in line.dive.showing() if line.dive else ():
            await ws.send_json(again)
        line._to(ws)  # noqa: SLF001
        while line.ws is ws and not line.over:
            await line.changed.wait()
        return True

    def _to(self, ws) -> None:
        self.ws = ws
        self.changed.set()
        self.changed = asyncio.Event()

    def end(self) -> None:
        self.over = True
        self._to(None)

    async def send_json(self, message: dict) -> None:
        ws = self.ws
        try:
            if ws:
                await ws.send_json(message)
        except (WebSocketDisconnect, RuntimeError):  # closed, or closing
            if self.ws is ws:
                self.ws = None

    async def receive_json(self) -> dict:
        while not self.over:
            ws = self.ws
            if not ws:
                await self.changed.wait()
                continue
            # A new connection replaces one still half open, so wait on either.
            heard, changed = (asyncio.ensure_future(w) for w in (ws.receive_json(),
                                                                 self.changed.wait()))
            try:
                await asyncio.wait({heard, changed}, return_when=asyncio.FIRST_COMPLETED)
                if heard.done():
                    return heard.result()
            except (WebSocketDisconnect, RuntimeError, ValueError):
                if self.ws is ws:
                    self.ws = None
            finally:
                heard.cancel()
                changed.cancel()
        raise WebSocketDisconnect(1001)


# --- The browser. ---

class StepError(RuntimeError):
    """Why a step can't be done, in words for the model."""


class _Cdp:
    """Chrome DevTools Protocol over the browser's own pipe: no port for anything else to find."""

    def __init__(self, reader, writer, heard):
        self.reader, self.writer, self.heard = reader, writer, heard
        self.count, self.waiting = 0, {}

    async def call(self, method: str, session: str | None = None, /, **params) -> dict:
        self.count += 1
        answer = self.waiting[self.count] = asyncio.get_running_loop().create_future()
        self.writer.write(json.dumps({"id": self.count, "method": method, "params": params, **(
            {"sessionId": session} if session else {})}).encode() + b"\0")
        return await asyncio.wait_for(answer, START_SECONDS)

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


class Dive:
    """One open browser. `tell(frame)` reaches the user's device; `looked(screen)`, once there is
    a session to set it, gets the outline whenever it changed."""

    def __init__(self, base: str, tell, zone: str | None = None):
        self.base, self.tell, self.zone, self.looked = base, tell, zone, None
        self.token = secrets.token_urlsafe(16)
        self.worlds: dict[str, int] = {}  # frame -> the context divePage runs in
        self.screen, self.doing = "", ""
        self.turn = 0  # moves on when the user takes over: what is left of a call's steps is dropped
        self.asking: dict[str, asyncio.Future] = {}  # requests held for the user
        self.cards: dict[str, dict] = {}  # and how each was put to them
        self.picture = asyncio.Event()
        self.jpeg = ""
        self.lock = asyncio.Lock()  # one hand on the mouse at a time

    # The requests it makes (Gate).

    async def allowed(self, method: str, path: str, body: bytes, receive) -> bool:
        """The user's answer to one held request; False if the page gave up on it."""
        ask = secrets.token_hex(8)
        answer = self.asking[ask] = asyncio.get_running_loop().create_future()
        gone = asyncio.ensure_future(receive())
        try:
            if _message(path, body):
                return True
            card = self.cards[ask] = {
                "type": "dive_ask", "id": ask, "did": self.doing, "request": f"{method} {path}",
                "words": ", ".join(f"{k}: {v}" for k, v in _fields(body)
                                   if v not in ("", "None"))[:500]}
            await self.tell(card)
            await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
            return answer.done() and answer.result() is True
        except Exception:  # noqa: BLE001 - a device that can't be asked has not allowed it
            return False
        finally:
            gone.cancel()
            del self.asking[ask]
            self.cards.pop(ask, None)
            with suppress(Exception):
                await self.tell({"type": "dive_asked", "id": ask,
                                 "ok": answer.done() and answer.result() is True})

    def showing(self) -> list[dict]:
        """What a device that comes back has missed: the picture, and what waits on it."""
        return [{"type": "dive_frame", "jpeg": self.jpeg}, *self.cards.values()]

    async def told(self, action: str, data: dict) -> None:
        """What the user did on their device: answered a held request, or touched the picture."""
        if action == "dive_hand":
            await self.hand(data)
        elif (held := self.asking.get(str(data.get("id")))) and not held.done():
            held.set_result(data.get("ok") is True)

    # Its pages.

    def _heard(self, session, method, params):
        if session != getattr(self, "ui", None):
            return
        if method == "Runtime.executionContextCreated":
            context = params["context"]
            if context["name"] == "dive":
                self.worlds[context["auxData"]["frameId"]] = context["id"]
        elif method == "Page.screencastFrame":
            self.jpeg = params["data"]
            self.picture.set()
            self._soon(self._again(params["sessionId"]))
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
        await self.cdp.call("Page.addScriptToEvaluateOnNewDocument", session, source=_PAGE,
                            worldName="dive")
        await self.cdp.call("Page.navigate", session, url=url)
        return session

    async def _run(self, session: str, code: str, world: int | None = None):
        out = await self.cdp.call(
            "Runtime.evaluate", session, expression=code, awaitPromise=True, returnByValue=True,
            **({"contextId": world} if world else {}))
        if wrong := out.get("exceptionDetails"):
            text = wrong.get("exception", {}).get("description") or wrong["text"]
            raise StepError(text.partition("\n")[0].removeprefix("Error: "))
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

    async def look(self) -> str:
        """The outline of all that shows, sent on when it is news."""
        main, inner = await self._frames()
        screen = await self._on(main, "outline()")
        if inner:
            try:
                page = await self._on(inner["id"], "outline()")
            except StepError as e:
                page = f"({e})"
            screen += (f"\n\nInside the scratch page {inner['url'].removeprefix(self.base)} "
                       f"(refs s.*):\n" + re.sub(r"^e(?=\d+ )", "s.e", page, flags=re.MULTILINE))
        if screen != self.screen:
            self.screen = screen
            if self.looked:
                await self.looked(screen)
        return screen

    # Its hands.

    async def run(self, steps: list[dict]) -> dict:
        """The steps in order, until one can't be done or the user takes over."""
        async with self.lock:
            mine, done, why = self.turn, 0, None
            for step in steps[:STEPS]:
                try:
                    if mine != self.turn:
                        raise StepError("the user took over")  # noqa: TRY301 - one way out
                    self.doing = str(step.get("name") or step.get("key") or step.get("do"))[:90]
                    await self._do(step)
                    done += 1
                    await self._settle()
                except StepError as e:
                    why = str(e)[:300]
                    break
                if self.asking:
                    why = "waiting for the user to tap Allow or Cancel; nothing has changed yet"
                    break
            with suppress(StepError):
                await self.look()
            return {"status": "stopped" if why else "ok", "steps_done": done,
                    **({"reason": why} if why else {})}

    async def _settle(self) -> None:
        await asyncio.sleep(0.03)  # a click's navigation starts
        with suppress(StepError):
            main, inner = await self._frames()
            await self._on(main, "settled()")
            if inner:
                await self._on(inner["id"], "settled()")

    async def drawn(self) -> None:
        """Once the app has loaded and held still, so the first request needs no look."""
        for _ in range(20):
            before = self.screen
            await asyncio.sleep(0.25)
            with suppress(StepError):
                if len(await self.look()) == len(before) > 0 and "\n" in before:
                    return

    async def _do(self, step: dict) -> None:
        what, ref = step.get("do"), str(step.get("ref") or "")
        main, inner = await self._frames()
        in_page = ref.startswith("s.") or (not ref and what == "scroll" and inner)
        if in_page and not inner:
            raise StepError("no scratch page is open")
        frame, x0, y0 = (inner["id"], inner["x"], inner["y"]) if in_page else (main, 0, 0)
        ref = json.dumps(ref.removeprefix("s."))
        if what in ("click", "type"):
            name = json.dumps(step["name"]) if isinstance(step.get("name"), str) else "undefined"
            at = await self._on(frame, f"place({ref}, {name}, {{ type: {json.dumps(what == 'type')} }})")
            if at["select"] and what == "type":
                await self._on(frame, f"choose({ref}, {json.dumps(str(step.get('text') or ''))})")
                return
            await self.click(x0 + at["x"], y0 + at["y"])
            if what == "type":
                await self._key("a", 65, commands=["selectAll"])
                await self.cdp.call("Input.insertText", self.ui, text=str(step.get("text") or ""))
                if step.get("enter"):
                    await self._key("Enter", 13)
        elif what == "scroll":
            at = await self._on(frame, f"place({ref})" if step.get("ref") else "area()")
            by = {"up": -0.8 * HEIGHT, "top": -1e6, "bottom": 1e6}.get(step.get("to"), 0.8 * HEIGHT)
            await self.scroll(x0 + at["x"], y0 + at["y"], by)
        elif what == "key":
            if step.get("key") not in KEYS:
                raise StepError(f"keys are {', '.join(KEYS)}")
            await self._key(step["key"], KEYS[step["key"]])
        elif what == "back":
            await self._run(self.ui, "history.back()")
        else:
            raise StepError("unknown step")

    async def _mouse(self, kind: str, x: float, y: float, **more) -> None:
        await self.cdp.call("Input.dispatchMouseEvent", self.ui, type=kind, x=x, y=y, **more)

    async def click(self, x: float, y: float) -> None:
        await self.tell({"type": "dive_at", "x": x, "y": y, "press": True})
        await self._mouse("mouseMoved", x, y)
        for kind in ("mousePressed", "mouseReleased"):
            await self._mouse(kind, x, y, button="left", clickCount=1)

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
        self.doing = "your own tap"
        await (self.scroll(x, y, by) if data.get("by") else self.click(x, y))

    # Its call (gpt_live).

    async def offer(self) -> str:
        return await self._run(self.peer, "divePeer.offer()")

    async def accept(self, sdp: str) -> None:
        await self._run(self.peer, f"divePeer.answer({json.dumps(sdp)})")

    async def hear(self, pcm16k: bytes) -> None:
        self._soon(self._run(self.peer, f'divePeer.hear("{base64.b64encode(pcm16k).decode()}")'))

    async def _show(self) -> None:
        """The newest picture to the call and to the user, whichever of them it waits on."""
        while True:
            await self.picture.wait()
            self.picture.clear()
            await self._run(self.peer, f'divePeer.see("{self.jpeg}")')
            await self.tell({"type": "dive_frame", "jpeg": self.jpeg})

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(VIEW_SECONDS)
            if not self.lock.locked():
                with suppress(StepError):
                    await self.look()


@asynccontextmanager
async def surface(tell, zone: str | None = None):
    """An open Dive on this daemon's own app, killed with all it started on the way out, or with
    the daemon."""
    if not (exe := browser()):
        raise live_providers.Unreachable(unavailable())
    host, port = os.environ.get("TMUXRC_HOST", "127.0.0.1"), os.environ.get("TMUXRC_PORT", "18030")
    base = f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}"
    dive, began = Dive(base, tell, zone), time.monotonic()
    (to_read, to_write), (from_read, from_write) = os.pipe(), os.pipe()
    with tempfile.TemporaryDirectory(prefix="tmux-rc-dive-", ignore_cleanup_errors=True) as profile:
        argv = [*_isolated(exe, profile, base), "--remote-debugging-pipe",
                "--autoplay-policy=no-user-gesture-required", "--disable-smooth-scrolling",
                "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                # A sandboxed scratch page in the app's own process, so one connection reaches it.
                "--disable-features=IsolateSandboxedIframes",
                f"--user-agent={AGENT}{dive.token}", "about:blank"]
        with _shell(["sh", "-c", f'exec "$@" 3<&{to_read} 4>&{from_write}', "sh", *argv],
                    pass_fds=(to_read, from_write), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            os.close(to_read)
            os.close(from_write)
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader(limit=2**26)
            await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader),
                                         os.fdopen(from_read, "rb", 0))
            writer, _ = await loop.connect_write_pipe(asyncio.BaseProtocol,
                                                      os.fdopen(to_write, "wb", 0))
            dive.cdp, dive.tasks = _Cdp(reader, writer, dive._heard), set()  # noqa: SLF001
            dive.pid = proc.pid
            listen = asyncio.ensure_future(dive.cdp.listen())
            work = [listen]
            _open[dive.token] = dive
            try:
                await dive._page(f"{base}/m/")  # noqa: SLF001
                dive.peer = await dive._page("about:blank")  # noqa: SLF001
                await dive._run(dive.peer, _PEER.replace(  # noqa: SLF001
                    "WIDTH", str(WIDTH), 1).replace("HEIGHT", str(HEIGHT), 1))
                await dive.cdp.call("Page.startScreencast", dive.ui, format="jpeg", quality=60,
                                    maxWidth=WIDTH, maxHeight=HEIGHT)
                work += [asyncio.ensure_future(dive._show()),  # noqa: SLF001
                         asyncio.ensure_future(dive._watch())]  # noqa: SLF001
                dive.work = work
                await dive.drawn()
                logger.info("[dive] browser %s up in %.1fs", proc.pid, time.monotonic() - began)
                yield dive
            finally:
                del _open[dive.token]
                for answer in dive.asking.values():
                    if not answer.done():
                        answer.set_result(False)
                for task in (*work, *dive.tasks):
                    task.cancel()
                await asyncio.gather(*work, *dive.tasks, return_exceptions=True)
                writer.close()
