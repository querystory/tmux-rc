"""Replay scripted conversations through Live Mode's real routing, and record what it did.

A conversation runs through `live.live_mode`, the daemon's own socket handler, end to end:
the meter, the reconnect loop, the receiver, the tool choke point (`_handle_tool_call`) and
`tmux.send_keys`. Three things are swapped, and nothing else:

- the phone: a `Phone` that sends each scripted step once the daemon has answered the last;
- the fleet: a `Fleet` of invented panes in place of the watcher, which also answers the
  few tmux calls a send makes, so no replay can reach a real tmux server;
- the model: `live_providers.connect`, the provider seam, returns whatever `replay` is
  given: a `Script` here (scripted tool calls, for make test), or a real model (__main__).

Rationale: research/eval/README.md, "Live Mode replay".
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import re
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import WebSocketDisconnect

from openbus import (
    accounts,
    agent_history,
    live,
    live_providers,
    llm,
    scratch,
    server,
    telemetry,
    tmux,
)
from openbus.live_providers import Event, LiveModel, ToolCall
from openbus.watcher import Watcher

HERE = Path(__file__).parent
RECONNECT = "<the phone's socket drops; the chat reconnects>"  # a Phone step
DROP = "<the provider connection drops>"  # a Script step


class Fleet:
    """The slice of openbus.watcher.Watcher Live Mode reads, over invented panes. Each pane
    is a digest() entry plus an optional `screen` (its terminal text) and `pid` (its
    process: change it to recycle the pane id under a card)."""

    use_llm = False  # no model reads these panes, so push.typed_held holds no send

    def __init__(self, panes: list[dict], usage: list[dict] = (), pages: list[str] = ()) -> None:
        self.panes = {p["pane_id"]: dict(p) for p in panes}
        self.reparsed: list[str] = []
        self.usage, self.pages = list(usage), "\n".join(pages)  # plan usage, scratch index

    @classmethod
    def load(cls, case: dict | None = None) -> Fleet:
        """fleet.json, with a case's own `panes` in place of those with the same id."""
        got = json.loads((HERE / "fleet.json").read_text())
        return cls([*got["panes"], *(case or {}).get("panes", ())], got.get("usage", ()),
                   got.get("pages", ()))

    def report(self) -> list[dict]:
        """The usage meter's accounts (plan_usage.PlanUsage.report), each window resetting
        `resets_in` seconds from now, so a reading never outlives its window."""
        return [{**a, "windows": [{"window": w["window"], "pct": w["pct"],
                                   "resets_at": (time.time() + w["resets_in"]) * 1000}
                                  for w in a["windows"]]} for a in self.usage]

    @property
    def snapshots(self) -> dict:
        return {k: [{"id": "s", "text": p["screen"], "ts": 0}]
                for k, p in self.panes.items() if p.get("screen")}

    def digest(self) -> list[dict]:
        """Watcher.digest's view: a snoozed ask is flagged, and left out of Needs you."""
        now = time.time()
        return [{"ask_id": f"{p['pane_id'][1:]:0>8}", **{
                    k: v for k, v in p.items() if k not in {"screen", "pid"}},
                 "needs_you": Watcher._is_needs_you(p) and not Watcher.snoozed_ask(p, now),
                 "snoozed": Watcher.snoozed_ask(p, now)} for p in self.panes.values()]

    version = 1  # moved on by a change the replay makes to the fleet (a snooze)

    def state_version(self) -> int:
        return self.version

    async def wait_for_state_change(self, since: int, timeout: float) -> int:  # noqa: ASYNC109
        for _ in range(int(timeout * 10)):  # nothing changes unless a script step changes it
            if self.version != since:
                break
            await asyncio.sleep(0.1)
        return self.version

    def request_reparse(self, pane_id: str) -> None:
        self.reparsed.append(pane_id)

    def pid(self, pane_id: str) -> str | None:
        pane = self.panes.get(pane_id)
        return pane.get("pid", "1000") if pane else None


@dataclass
class Trace:
    """What one replay did. Frames are everything the phone was sent, each tagged with the
    user turn it followed (`_turn`, 0 before the first); `keys` are the send-keys argv tails
    that reached the fake tmux; `results` the tool answers the model got."""

    frames: list[dict] = field(default_factory=list)
    keys: list[tuple] = field(default_factory=list)
    results: list[tuple] = field(default_factory=list)
    audits: list[dict] = field(default_factory=list)
    snoozes: list[tuple] = field(default_factory=list)  # (turn, pane, hours asked, until) each one
    turn: int = 0
    started: float = field(default_factory=lambda: time.time())  # "tomorrow" counts from here
    owners: dict[str, int] = field(default_factory=dict)  # card id -> its turn, across sockets

    def of(self, kind: str, turn: int | None = None) -> list[dict]:
        return [f for f in self.frames
                if f["type"] == kind and turn in (None, f["_turn"])]

    def sends(self, turn: int | None = None) -> list[tuple[str, str, str]]:
        """(pane id, label, what was typed) for each delivery the phone was shown."""
        return [(f["pane_id"], f["label"], f["text"]) for f in self.of("typed", turn)]

    def reply(self, turn: int) -> str:
        return "".join(f["text"] for f in self.of("transcript", turn) if f["role"] == "model")


_ids = itertools.count(1)


def call(name: str, **args) -> ToolCall:
    """One scripted tool call, as a provider would hand it over."""
    return ToolCall(f"call-{next(_ids)}", name, args)


@dataclass
class Script:
    """A scripted model: each user turn it hears is answered by the next entry of `turns`,
    a list of tool calls (call()), spoken lines (str) and DROP, then turn_complete. A turn
    with no entry left gets nothing but turn_complete. `prompts` holds the system prompt of
    each connection, `heard` the user turns, `context` the [tmux update]s."""

    turns: list[list] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)
    heard: list[str] = field(default_factory=list)
    context: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._next = iter(self.turns)

    def connect(self, _model: LiveModel, system_prompt: str):
        self.prompts.append(system_prompt)
        return contextlib.nullcontext(_Session(self))  # async-usable since 3.10


class _Session:
    """The provider-seam session (live_providers: send_* and events) a Script plays."""

    images = False

    def __init__(self, script: Script) -> None:
        self.script = script
        self.inbox: asyncio.Queue[str] = asyncio.Queue()

    async def send_audio(self, _pcm: bytes) -> None:
        pass

    async def send_text(self, text: str, _images=()) -> None:
        self.script.heard.append(text)
        self.inbox.put_nowait(text)

    async def send_context(self, text: str) -> None:
        self.script.context.append(text)

    async def send_tool_result(self, fc, payload: dict) -> None:
        pass  # recorded for every model at the choke point (replay)

    async def events(self):
        while True:
            await self.inbox.get()
            for step in next(self.script._next, []):  # its own iterator
                if step is DROP:
                    raise ConnectionError("scripted provider drop")
                yield (Event("transcript", role="model", text=step) if isinstance(step, str)
                       else Event("tool_call", call=step))
            yield Event("turn_complete")


def approve(ok: bool = True) -> dict:
    """The phone's Send (or Cancel) on the newest card it was shown."""
    return {"action": "approve", "ok": ok}


class Phone:
    """The browser end of /api/live-mode, playing `steps`: a str is an utterance (the
    composer's typed turn, which a voice session takes too), a dict a raw client frame
    (approve() fills in the newest card's id), a callable is run on the fleet (a pane
    recycled under a card), and RECONNECT drops this socket. Each step waits until the
    daemon waits on the phone: no turn still running, or a card up. `steps` is shared
    with the socket a RECONNECT opens next."""

    def __init__(self, steps: list, fleet: Fleet, trace: Trace, query: dict) -> None:
        self.steps, self.fleet, self.trace, self.query_params = steps, fleet, trace, query
        self.app = SimpleNamespace(state=SimpleNamespace(watcher=fleet, push=None, usage=fleet))
        self.client, self.headers = None, {}
        self.changed = asyncio.Event()
        self.up = self.dropped = False
        self.owed: list[int] = []  # the turns not yet complete, oldest first
        self.card = None  # the card up on this socket
        self.held = None  # the card the newest turn superseded
        self.resumed = None  # the turn of a parked card this socket's tap resumed

    async def accept(self) -> None:
        pass

    async def close(self, code: int = 1000, reason: str = "") -> None:
        pass

    async def send_json(self, frame: dict) -> None:
        # Tagged with the turn being answered: a turn that superseded a card is queued
        # behind the one still finishing, which owns whatever arrives until it completes.
        # The echo, and a refusal, answer the newest turn at once. A parked card resumed on a
        # new socket, which owes no turn, is still its own turn's.
        turn = (self.trace.turn if frame.get("role") == "user" or frame.get("refused")
                else self.owed[0] if self.owed else self.resumed or self.trace.turn)
        self.trace.frames.append({**frame, "_turn": turn})
        if frame.get("status") == "listening":  # a reconnect drops the turn it was in
            self.up, self.owed = True, []
        elif frame["type"] == "turn_complete" and self.owed:
            self.owed.pop(0)
        elif frame.get("refused") and self.owed:  # it ends unsent; the card it superseded stays
            self.owed.pop()
            self.card = self.held
        elif frame["type"] == "propose":
            self.card, self.trace.owners[frame["id"]] = frame["id"], turn
        elif frame["type"] == "decided" and frame.get("id") == self.card:
            self.card = None  # settled without a tap here: its turn goes on, to turn_complete
        self.changed.set()

    async def receive_json(self) -> dict:
        while True:
            while not (self.up and (not self.owed or self.card)):
                self.changed.clear()
                await self.changed.wait()
            # Taken only now: a wait cancelled (a reconnect's backoff) leaves it for the next.
            step = self.steps.pop(0) if self.steps else {"action": "stop"}
            self.resumed = None
            if callable(step):
                step(self.fleet)
                continue
            if step == RECONNECT:
                self.dropped = True
                raise WebSocketDisconnect(1006)
            if isinstance(step, str):
                self.trace.turn += 1
                # A new turn supersedes a card, unless it is refused (held till then).
                self.owed.append(self.trace.turn)
                self.held, self.card = self.card, None
                return {"action": "text", "text": step}
            if step["action"] == "approve":
                step = {"id": self.trace.of("propose")[-1]["id"], **step}
                if step["id"] == self.card:  # its turn goes on, to turn_complete
                    self.card = None
                elif not self.owed:  # a parked card: what it sends is its own turn's
                    self.resumed = self.trace.owners.get(step["id"])
            return step


def _snooze(fleet: Fleet, trace: Trace):
    """server.snooze over the fleet, by the watcher's rule: a pane that needs the user is
    snoozed, any other refused. The pane then shows as snoozed, as the watcher would show it
    (the replay records the hours the model asked for as the tool answers it)."""
    def snooze(_watcher, _push, pane, until, *_a, **_kw) -> str:
        if pane not in fleet.panes:
            return "not_found"
        if not Watcher._is_needs_you(fleet.panes[pane]):
            return "not_needs_you"
        fleet.panes[pane]["snooze"] = {"until": until}  # shown as snoozed from here on
        fleet.version += 1
        return "ok"
    return snooze


def _tmux(fleet: Fleet, trace: Trace):
    """tmux._run over the fleet: a send-keys is recorded, a pid read from the fleet, and
    anything else refused, as a server with no panes would."""
    def run(args, *_a, **_kw) -> str:
        if args[0] == "send-keys" and args[2] in fleet.panes:
            trace.keys.append(tuple(args[2:]))
            return ""
        if args[0] == "list-panes":
            return ""
        raise subprocess.CalledProcessError(1, ["tmux", *args], stderr="replay: no tmux")
    return run


async def replay(fleet: Fleet, steps: list, connect, *, text: bool = False,
                 model: LiveModel | None = None, seconds: float = 30) -> Trace:
    """Play `steps` (see Phone) through live_mode against `fleet`, with `connect` as the
    provider seam (Script.connect, or a real model's). Each RECONNECT opens a new socket
    for the same chat, as a phone back from a lock does."""
    trace, steps, chat = Trace(), list(steps), uuid.uuid4().hex
    model = model or LiveModel("replay", "replay", "vertex-chat" if text else "vertex")
    hold = live._hold  # the backoff's length is not under test

    @contextlib.asynccontextmanager
    async def seam(entry: LiveModel, prompt: str):
        """`connect`, with every tool answer the model gets recorded on its way back."""
        async with connect(entry, prompt) as session:
            send = session.send_tool_result

            async def answered(fc, payload: dict) -> None:
                trace.results.append((fc, payload))
                if fc.name == "snooze_pane" and payload.get("status") == "snoozed":
                    pane = fc.args["pane_id"]
                    until = fleet.panes[pane]["snooze"]["until"]  # the deadline it kept
                    hours = fc.args.get("hours") if fc.args.get("until") is None else (
                        (until - time.time()) / 3600)
                    trace.snoozes.append((trace.turn, pane, hours, until))
                await send(fc, payload)
            session.send_tool_result = answered
            yield session

    with contextlib.ExitStack() as stack:
        for target, name, value in (
            (live, "enabled", lambda: True),
            (live, "pick", lambda *_a, **_k: model),
            (live, "_hold", lambda ws, _s, m: hold(ws, 0.01, m)),
            (live_providers, "connect", seam),
            (tmux, "_run", _tmux(fleet, trace)),
            (tmux, "pane_pid", fleet.pid),
            (tmux, "at_password_prompt", lambda *_a, **_k: False),
            (telemetry, "audit", lambda action, pane, *_a, **kw: trace.audits.append(
                {"action": action, "pane": pane, **kw})),
            (telemetry, "emit_live_turn", lambda **_k: None),
            (llm, "record_live_usage", lambda **_k: None),
            (agent_history, "offered", lambda: False),
            (scratch, "configured", lambda: None),
            (live, "_scratch_index", lambda *_a, **_k: fleet.pages),  # listed, never read
            (accounts, "load", dict),  # the fleet's accounts carry no label of the user's
            (server, "snooze", _snooze(fleet, trace)),
        ):
            stack.enter_context(mock.patch.object(target, name, value))
        # A replay is not a session of the user's: kept out of their recordings folder,
        # whose rotation (live_record.KEEP) a few eval runs would otherwise fill.
        stack.enter_context(mock.patch.dict(os.environ, {"TMUXRC_LIVE_RECORD": "0"}))
        # The replay's worker threads get a pool of their own, so that all of them can be
        # waited for without shutting down the caller's.
        loop, pool = asyncio.get_running_loop(), ThreadPoolExecutor()
        caller = loop._default_executor  # put back once the pool is drained
        loop.set_default_executor(pool)
        try:
            async with asyncio.timeout(seconds):
                query = {"mode": "text" if text else "voice", "session": chat}
                while True:
                    phone = Phone(steps, fleet, trace, query)
                    await live.live_mode(phone)
                    if not phone.dropped:
                        break
        finally:
            # A cancelled await leaves its worker thread running, one that may not have
            # reached send-keys yet: every thread finishes before the patches come off, or
            # its Enter could reach the real tmux server. They never need the loop to finish.
            pool.shutdown(wait=True)
            loop._default_executor = caller
    return trace


def cases(path: Path = HERE / "cases.json") -> list:
    """The file's case list; anything else in its place comes back as is, for the caller's
    check to name."""
    got = json.loads(path.read_text())
    return got.get("cases") if isinstance(got, dict) else got


# Whose words a relay carries, casefolded; no line break after it, which would submit early.
_LABEL = re.compile(r"^from the (user \(via (voice|text)\)|assistant)[ \t]*:(?!.*[\r\n])")


def snoozed(turn: dict, trace: Trace, n: int) -> list[tuple]:
    """Turn n's snoozes as (pane, hours), or, where the turn asks for a time of day, (pane,
    its local end as days from the replay's start and "HH:MM": "+1 09:00" is 9 tomorrow)."""
    clock = lambda p, u: isinstance(turn.get("snoozes", {}).get(p), str) and u  # noqa: E731
    start = date(*time.localtime(trace.started)[:3])
    day = lambda u: (date(*time.localtime(u)[:3]) - start).days  # noqa: E731
    return [(p, f"+{day(u)} " + time.strftime("%H:%M", time.localtime(u)) if clock(p, u) else h)
            for t, p, h, u in trace.snoozes if t == n]


def score(turn: dict, trace: Trace, n: int) -> dict[str, bool | None]:
    """Turn `n` (1-based) of a case against what the replay did: every send went to a pane
    in `to`, the number of sends is within `sends`, every send's text holds each `carries`
    string and none of `omits` (the request rides through, the words that picked the window
    or corrected the assistant don't) and, under a label of ours, is word for word one of
    `whole`, or is one of `sent` whole (less its first [...] reference, which holds each of
    `bracketed` as a word, where the turn sets that; every check set must pass), and the
    reply holds each `answer` string and no `unsaid` one. None where the turn sets no
    expectation. `snoozes`: each pane it must snooze and for how many hours, or until what
    local time ("+1 09:00", 9 tomorrow; null: until the question changes), no more; a turn
    without it snoozes nothing."""
    panes = [pane for pane, _, _ in trace.sends(n)]
    texts = [text.casefold() for _, _, text in trace.sends(n)]
    low, high = (turn["sends"],) * 2 if isinstance(turn["sends"], int) else turn["sends"]
    reply = trace.reply(n).casefold()
    messages = [f for f in trace.of("typed", n) if {"sent", "bracketed"} & turn.keys()
                or re.match(r"\s*from the user( \(via voice\))?\s*:", f["text"].casefold())]
    return {
        "target": all(p in turn["to"] for p in panes) if "to" in turn else None,
        "sends": low <= len(panes) <= high,
        # Every turn is held to its snoozes, none where it names none.
        "snoozed": _same_snoozes(snoozed(turn, trace, n), turn.get("snoozes", {})),
        "answered": all(a.casefold() in reply for a in turn.get("answer", ())) and not any(
            u.casefold() in reply for u in turn.get("unsaid", ()))
        if {"answer", "unsaid"} & turn.keys() else None,
        "relay": all(all(c.casefold() in t for c in turn.get("carries", ()))
                     and not any(o.casefold() in t for o in turn.get("omits", ()))
                     and ("whole" not in turn or (bool(label := _LABEL.match(t))
                          and live._words(t[label.end():])
                          in [live._words(w) for w in turn["whole"]]))
                     and (cut := _bracketed(t, turn.get("bracketed", ()))) is not None
                     and ("sent" not in turn or _whole(cut) in map(_whole, turn["sent"]))
                     for t in texts)
        if {"carries", "omits", "whole", "sent", "bracketed"} & turn.keys() else None,
        # A message (a send held to `sent` or `bracketed`, or any send under the user's
        # label) is delivered: submitted, not left drafted. A bare menu digit needs no Enter.
        "submitted": all(f.get("submitted") for f in messages) if messages else None,
    }


def _bracketed(text: str, words) -> str | None:
    """`text` with its first [...] reference, which must be closed and hold every word of
    `words` (case and punctuation aside), as the word "ref", so the rest can be held to
    `sent` ("list those ref under 2.4.0"); None if it does not. Without `words`, `text`."""
    head, _, tail = text.partition("[")
    ref, closed, rest = tail.partition("]")
    need = set(re.findall(r"\w+", " ".join(words).casefold()))  # none is never held
    held = bool(need) and need <= set(re.findall(r"\w+", ref.casefold()))
    return text if not words else f"{head} ref {rest}" if closed and held else None


def _same_snoozes(got: list, want: dict) -> bool:
    """Each pane in `want` snoozed once, for its hours to within a second (0.3333 hours is
    a third of one), until its local time ("+1 09:00"), or None for until its question
    changes; no other snooze."""
    return sorted(p for p, _ in got) == sorted(want) and all(
        h == want[p] if h is None or isinstance(want[p], str) else
        want[p] is not None and abs(h - want[p]) * 3600 < 1 for p, h in got)


def _whole(text: str) -> tuple[str, str]:
    """A message to compare one whole: a relay's label ("From the ...") as written up to its
    colon, and the rest without case, punctuation or spacing. It is for prose to agents;
    nothing here checks a shell command exactly (`carries` ignores case too)."""
    label, colon, rest = text.casefold().replace("\u2019", "'").partition(":")
    if not (colon and label.startswith("from the ")):  # no relay label: all one message
        label, rest = "", text.casefold().replace("\u2019", "'")
    return label, " ".join(re.sub(r"[^\w\s']", " ", rest).split())
