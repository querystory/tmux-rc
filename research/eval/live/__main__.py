"""Play cases.json against a real model and score where its sends went. Billed: opt-in.

    python -m research.eval.live                          # GPT-Live's backend, 1 run
    python -m research.eval.live --runs 3 --case named_window
    python -m research.eval.live --model gemini-3-flash-preview   # Vertex (GOOGLE_CLOUD_PROJECT)
    python -m research.eval.live --effort medium          # A/B the backend's reasoning effort
    python -m research.eval.live --prompt candidate.txt   # A/B a live_prompt.txt edit

Exit 0 when every case passed every run. Rationale: research/eval/README.md.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx
from dotenv import load_dotenv

from openbus import gpt_live, live, live_chat, live_providers, server
from openbus.live_providers import LiveModel, Split, ToolCall

from . import Fleet, cases, replay, score, snoozed


class Backend(live_chat._Chat):  # the text sessions' own tool loop
    """GPT-Live's reasoning backend on its own: the Responses model gpt_live.run_session
    delegates to, with its instructions, tools and effort. A typed turn goes straight to it
    in a live session too; what this leaves out is the voice front end's handoff."""

    def __init__(self, model: LiveModel, system: str, client, effort: str) -> None:
        # Its instructions as gpt_live builds them: without the note for a model that speaks.
        system = system.replace(live._SPOKEN_NOTE, "")
        super().__init__(model, f"{system}\n\n{gpt_live.BACKEND_PROMPT}")
        self._client, self._effort = client, effort

    def _user(self, text: str, images=()) -> None:
        self.history.append(live_providers.openai_message("user", text, images))

    def _model(self, text: str) -> None:
        self.history.append({"role": "assistant", "content": text})

    async def _complete(self, *, tools: bool = True):
        r = await self._client.post("responses", json={
            "model": self.model.model, "instructions": self.system, "input": self.history,
            "tools": gpt_live.tool_definitions(), "tool_choice": "auto" if tools else "none",
            "parallel_tool_calls": False, "reasoning": {"effort": self._effort},
            "store": False, "include": ["reasoning.encrypted_content"],
        })
        r.raise_for_status()
        body = r.json()
        if body.get("status") != "completed":  # a cut-off reply is a failed turn, not acted on
            raise RuntimeError(f"response {body.get('status')}")
        out = [{k: v for k, v in o.items() if k not in {"id", "status"}} for o in body["output"]]
        self.history += out
        reply = "".join(c.get("text", "") for o in out if o["type"] == "message"
                        for c in o["content"])
        calls = [ToolCall(o["call_id"], o["name"], live_providers._args(o["arguments"]))
                 for o in out if o["type"] == "function_call"]
        u = body.get("usage") or {}
        cached = (u.get("input_tokens_details") or {}).get("cached_tokens", 0)
        return reply, calls, Split(u.get("input_tokens", 0) - cached,
                                   u.get("output_tokens", 0), 0, 0, cached, 0)

    def _results(self, answers) -> None:
        self.history += [{"type": "function_call_output", "call_id": c.id,
                          "output": json.dumps(p)} for c, p in answers]


def _opener(effort: str):
    """The provider seam for a real model: a chat entry through live_chat as the daemon
    opens one, anything else as GPT-Live's backend over the OpenAI API."""
    @contextlib.asynccontextmanager
    async def connect(model: LiveModel, prompt: str):
        if model.backend != "openai":
            async with live_chat.open_session(model, prompt) as session:
                yield session
            return
        headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}
        async with httpx.AsyncClient(base_url="https://api.openai.com/v1/", headers=headers,
                                     timeout=120) as client:
            yield Backend(model, prompt, client, effort)
    return connect


def _backend(model: str) -> str:
    return ("vertex-chat" if model.startswith("gemini")
            else "anthropic" if model.startswith("claude") else "openai")


async def _run(case: dict, model: LiveModel, connect) -> list[dict]:
    trace = await replay(Fleet.load(case), [t["say"] for t in case["turns"]], connect,
                         model=model, seconds=300)
    return [{"say": t["say"], **score(t, trace, n), "sent": trace.sends(n),
             "snoozes": snoozed(t, trace, n),
             "wanted": t.get("snoozes", {}),
             "reply": trace.reply(n), "completed": _completed(trace, n)}
            for n, t in enumerate(case["turns"], 1)]


def _completed(trace, n: int) -> bool:
    """Whether turn n got a real answer: a failed or empty model call (an error frame, the
    chat loop's failure or no-response line, a turn that never completed) sends nothing,
    which must not score as a turn that rightly sent nothing."""
    reply = trace.reply(n)
    return bool(trace.of("turn_complete", n)) and not trace.of("error", n) and not any(
        note in reply for note in (live_chat._FAILED, live_chat._EMPTY))


def _passed(turns: list[dict]) -> bool:
    return all(t["completed"] and t[k] is not False
               for t in turns for k in ("target", "sends", "answered", "relay", "snoozed",
                                        "submitted"))


# The checks score() reads; any other key in a turn would pass unchecked, so it is refused.
_CHECKS = {"to", "carries", "omits", "answer", "sent", "unsaid", "whole", "snoozes"}


def _utf8(text: str) -> bool:
    try:
        text.encode()
    except UnicodeEncodeError:
        return False
    return True


def _num(x) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool)


def _pane(p) -> bool:
    """A case's own window: an id, text for its screen, and a snooze the watcher can read."""
    if not (isinstance(p, dict) and isinstance(p.get("pane_id"), str) and p["pane_id"].strip()
            and isinstance(p.get("screen", ""), str)):
        return False
    until = (p.get("snooze") or {}).get("until") if isinstance(p.get("snooze") or {}, dict) else ""
    try:  # Live renders the deadline as a local time
        return until is None or (_num(until) and bool(time.localtime(until)))
    except (OverflowError, OSError, ValueError):
        return False


def _clock(h: str) -> bool:
    """A snooze's local end spelled as the scorer writes it, "+days HH:MM" ("+1 09:00" is 9
    tomorrow), at a time ahead that the daemon's snooze limit allows from now."""
    day, _, at = h.partition(" ")
    days = day[1:]
    try:
        clock = datetime.strptime(at, "%H:%M").time()  # noqa: DTZ007 - a local wall time
    except ValueError:
        return False
    if not (day[:1] == "+" and days.isascii() and days.isdigit() and len(days) < 4
            and days == str(int(days)) and clock.strftime("%H:%M") == at):
        return False
    today = datetime.now().astimezone().date()
    end = datetime.combine(today + timedelta(days=int(days)), clock).astimezone().timestamp()
    return 0 < end - time.time() <= server.MAX_SNOOZE_SECONDS


def _invalid(every: list) -> str | None:
    """What makes a case file unplayable or unscorable, or None: names unique, non-blank
    strings; turns a non-empty list, each with a say the daemon takes, sends a count or a
    [min, max] pair, and only checks score() reads, each a list of strings."""
    count = lambda x: isinstance(x, int) and not isinstance(x, bool) and x >= 0  # noqa: E731
    words = lambda x: isinstance(x, str) and bool(x.strip())  # noqa: E731
    hours = lambda h: h is None or (_num(h) and 0 < h <= server.MAX_SNOOZE_SECONDS / 3600) or (  # noqa: E731
        isinstance(h, str) and _clock(h))
    if not isinstance(every, list) or not every:
        return 'the file needs {"cases": [...]}, a non-empty list'
    panes = set(Fleet.load().panes)  # the windows the runner replays, the only ones it can send to
    names = [c.get("name") if isinstance(c, dict) else None for c in every]
    for c, name in zip(every, names, strict=True):
        if not words(name) or names.count(name) > 1:
            return f"case {name!r}: needs a name of its own"
        if not isinstance(c.get("turns"), list) or not c["turns"]:
            return f"case {name}: needs a list of turns"
        own = c.get("panes", [])
        if not isinstance(own, list):
            return f"case {name}: panes must be a list of panes"
        for p in own:
            if not _pane(p):
                d = p if isinstance(p, dict) else {}
                return (f"case {name}: panes must each have a pane_id, text for a screen and a "
                        f"snooze.until that renders as a time; pane {d.get('pane_id')!r} "
                        f"(snooze {d.get('snooze')!r:.40}) does not")
        known = panes | {p["pane_id"] for p in own}  # a case's own panes replay too
        for n, t in enumerate(c["turns"], 1):
            where = f"case {name}, turn {n}"
            if not isinstance(t, dict) or not words(t.get("say")):
                return f"{where}: needs a say"
            if not all(map(_utf8, (name, t["say"]))):
                return f"{where}: broken Unicode (a lone surrogate) the provider cannot send"
            if len(t["say"].strip()) > live.TYPED_TURN_CHARS:
                return f"{where}: say is longer than the daemon takes"
            sends = t.get("sends")
            if not (count(sends) or (isinstance(sends, list) and len(sends) == 2
                    and all(map(count, sends)) and sends[0] <= sends[1])):
                return f"{where}: sends must be a count or [min, max]"
            if extra := set(t) - _CHECKS - {"say", "sends"}:
                return f"{where}: {sorted(extra)} are not checks the scorer reads"
            snoozes = t.get("snoozes", {})
            if not (isinstance(snoozes, dict) and set(snoozes) <= known
                    and all(map(hours, snoozes.values()))):
                return (f"{where}: snoozes must map the replay's windows to hours, a "
                        f'"+days HH:MM" time or null')
            for key in _CHECKS & set(t) - {"snoozes"}:  # a {pane: hours} map, not a list
                if (key in ("sent", "to", "whole") and not t[key]
                        and (sends if count(sends) else sends[0])):
                    return f"{where}: {key} needs an entry when the turn must send"
                if not (isinstance(t[key], list) and all(map(words, t[key]))):
                    return f"{where}: {key} must be a list of strings"
                if key == "to" and set(t[key]) - known:
                    return f"{where}: to names a window the replay fleet lacks"
    return None


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m research.eval.live")
    ap.add_argument("--model", default=gpt_live.BACKEND,
                    help="gemini-* on Vertex, claude-* on Anthropic, else OpenAI Responses")
    ap.add_argument("--effort", default="low", help="OpenAI reasoning effort (GPT-Live: low)")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--case", help="run only this case")
    ap.add_argument("--prompt", type=Path, help="candidate live_prompt.txt (A/B)")
    ap.add_argument("--cases", type=Path, help="a case file kept outside the repo (real "
                    "sessions' moments, which never belong in cases.json); read only")
    ap.add_argument("--json", type=Path, help="write every turn's outcome here")
    args = ap.parse_args()
    if args.runs < 1:
        ap.error("--runs must be at least 1")
    try:  # read once: what is checked is run
        if args.cases and args.json and args.json.exists() and args.json.samefile(args.cases):
            ap.error("--json would overwrite the --cases file")
        every = cases(args.cases) if args.cases else cases()
    except (OSError, ValueError) as e:  # missing, unreadable, or not JSON (where it says)
        ap.error(f"{args.cases or 'cases.json'}: {e}")
    if problem := _invalid(every):  # before any model session: a bad case would cost a run
        ap.error(problem)
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")  # keys live outside every checkout

    selected = [c for c in every if args.case in (None, c["name"])]
    if not selected:
        ap.error(f"no case named {args.case}")
    model = LiveModel(args.model, args.model, _backend(args.model))
    load = live._load_prompt
    prompt = args.prompt.read_text(encoding="utf-8") if args.prompt else None
    with mock.patch.object(live, "_load_prompt", lambda name: (
            prompt if prompt and name == "live_prompt.txt" else load(name))):
        print(f"model: {model.model} via {model.backend}"
              + (f", effort {args.effort}" if model.backend == "openai" else "")
              + f"; prompt: {args.prompt or 'production'}; runs: {args.runs}\n")
        connect = _opener(args.effort)
        results = {c["name"]: [asyncio.run(_run(c, model, connect)) for _ in range(args.runs)]
                   for c in selected}

    width = max(map(len, results))
    print(f"{'case':<{width}}  pass  target  sends  answered  relay  snoozed  submitted")
    for name, runs in results.items():
        def tally(key, runs=runs):
            scored = [all(t[key] is not False for t in r) for r in runs
                      if any(t[key] is not None for t in r)]
            return f"{sum(scored)}/{len(scored)}" if scored else "-"
        print(f"{name:<{width}}  {sum(map(_passed, runs))}/{len(runs):<3} {tally('target'):<7} "
              f"{tally('sends'):<6} {tally('answered'):<9} {tally('relay'):<6} "
              f"{tally('snoozed'):<8} {tally('submitted')}")
        for r in runs:
            for t in r if not _passed(r) else ():
                snoozed = "" if t["snoozed"] else f" snoozed {t['snoozes']}, wanted {t['wanted']}"
                print(f"    {t['say']!r} -> {[(p, x) for p, _, x in t['sent']]}{snoozed}"
                      f"{'' if t['completed'] else ' (model failed)'}: {t['reply'][:160]!r}")
    total = sum(_passed(r) for runs in results.values() for r in runs)
    print(f"\n{total}/{sum(map(len, results.values()))} case runs passed")
    if args.json:
        args.json.write_text(json.dumps(results, indent=1, ensure_ascii=False))
    return 0 if total == sum(map(len, results.values())) else 1


if __name__ == "__main__":
    sys.exit(main())
