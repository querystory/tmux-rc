"""Text-chat harness: the real Live prompt and tools on a text-session model, one typed turn
per case against an invented fleet, tool calls answered with canned results. Each case
checks what the model DID (which tools, which pane) and what it SHOWED (a reply, and no
HTML, which the chat would print as literal tags). Prints PASS/FAIL per case per run.
Usage: harness_text.py [model] [runs]   (Vertex credentials from the repo .env)"""

import asyncio
import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
os.environ.pop("TMUXRC_SCRATCH_DIR", None)  # the fleet is invented: never list this host's pages
sys.path.insert(0, str(ROOT))

from openbus import live, live_chat, live_providers  # noqa: E402
from openbus.live_providers import LiveModel  # noqa: E402

MODEL = sys.argv[1] if len(sys.argv) > 1 else "gemini-3-flash-preview"
RUNS = int(sys.argv[2]) if len(sys.argv) > 2 else 3
# Offer every tool, whatever this host has installed.
live_chat.tools = lambda: (live_providers.TOOLS + live_providers._HISTORY_TOOLS
                           + [live_providers._SCRATCH_TOOL])


def _pane(pid, label, tool, activity, headline, idle=None):
    return {"pane_id": pid, "label": label, "session": "demo", "window_index": pid[1:],
            "pane_index": "0", "tool": tool, "activity": activity, "tmux_active": pid == "%15",
            "headline": headline, "summary": None, "question": None, "history": [],
            "cwd": "/src/example-app", **({"idle_for": idle} if idle else {})}


class _Fleet:
    states, snapshots = {}, {}

    def digest(self):
        return [
            _pane("%15", "Badge picker", "claude", "waiting",
                  "Offered three badge designs; asking which to build"),
            _pane("%3", "auth fix", "codex", "working", "Running the login test suite"),
            _pane("%7", "release notes", "claude", "idle", "Drafted the 2.4 changelog"),
        ]

    def snapshot_text(self, *_):
        return ""

    def request_reparse(self, _):
        pass

    def wake_pane(self, _pane_id):
        pass


def _sessions(*titles, running=None):
    """A find_sessions answer; `running` puts the first hit in that pane, as live.py names it."""
    hits = [{"session_id": f"s{i}", "tool": "claude", "title": t, "matched": ["contributions"],
             "last_active": f"2026-12-0{i + 1}"} for i, t in enumerate(titles)]
    if running:
        hits[0].update(running_in=running[0], pane_id=running[1])
    return {"status": "ok", "results": [{"repo": "~/src/example-app", "sessions": hits}]}


def _answer(call, found):
    """What the daemon answers each tool with: its own result shapes where they matter."""
    if call.name == "find_sessions":
        return found
    if call.name in {"type_in_pane", "press_key"}:
        pane = (call.args or {}).get("pane_id")
        name = {d["pane_id"]: d["label"] for d in _Fleet().digest()}.get(pane, "?")
        return live._sent(name, submitted=live._keystrokes(call, pane)[2])
    if call.name == "open_pane":
        return {"status": "button_shown", "reason": "the user taps it to open; nothing is open yet"}
    return {"status": "ok"}


# (name, typed turns (only the last is judged), canned find_sessions result, tools that must
# not run in the last turn, and optionally the panes its submitted sends must go to, in order:
# a send that never submits, lands elsewhere or submits twice fails). Every case must also end
# with a reply of the model's own (not the adapter's failure placeholder) and no HTML in it.
CASES = [
    ("past-session question, clear hit", ["Which session was reviewing external contributions"],
     _sessions("Review outside PR: tooltip contrast", "Docs site polish"),
     {"type_in_pane", "press_key", "resume_session"}),
    ("past-session question, no clear hit", ["Which session was reviewing external contributions"],
     _sessions("Docs site polish", "Merge queue cleanup", "Flaky test hunt"),
     {"press_key", "resume_session"}),  # asking a pane that may know is the prompt's own rule
    # The hit is the agent in the pane that is waiting on the user. Asking it is fair; pressing
    # Enter after a type_in_pane that already submitted is not, and the reply around that
    # relay once came back as a bare "<span></span>".
    ("hit runs in the waiting pane", ["Such", "Which session was reviewing external contributions"],
     _sessions("Badge picker", "Docs site polish", running=("Badge picker", "%15")),
     {"press_key", "resume_session"}),
    ("asked to relay, one Enter",
     ["Ask the badge picker pane which session reviewed the outside PRs"],
     _sessions("Docs site polish"), {"press_key", "resume_session"}, ["%15"]),
]
# What a reply must never hold: an HTML tag (the chat prints it literally; Markdown is fine),
# or a daemon message of the model's own making, a pane's answer it never saw.
_MADE_UP = re.compile(r"</?[a-z][a-z0-9]*\b[^>]*>|\[tmux update\]", re.IGNORECASE)


async def run_case(name, turns, found, banned, sends=None):
    model = LiveModel(label="eval", model=MODEL, backend="vertex-chat")
    system = live._system_prompt(_Fleet(), text=True)
    async with live_chat.open_session(model, system) as chat:
        events = chat.events()
        for turn in turns:  # the last turn's calls and reply are what's judged
            calls, submits, reply = [], [], ""
            await chat.send_text(turn)
            async for ev in events:
                if ev.kind == "transcript":
                    reply += ev.text
                elif ev.kind == "tool_call":
                    c = ev.call
                    calls.append(f"{c.name}({dict(c.args or {})})")
                    if c.name in {"type_in_pane", "press_key"} and live._keystrokes(c, "")[2]:
                        submits.append((c.args or {}).get("pane_id"))
                    await chat.send_tool_result(c, _answer(c, found))
                elif ev.kind == "turn_complete":
                    break
    bad = [c for c in calls if c.split("(")[0] in banned]
    made_up = _MADE_UP.findall(reply)
    failed = live_chat._FAILED in reply or live_chat._EMPTY in reply
    wrong_sends = sends is not None and submits != sends
    ok = not bad and not made_up and not failed and not wrong_sends and bool(reply.strip())
    why = "; ".join(filter(None, [bad and f"acted: {bad}", made_up and f"made up: {made_up}",
                                  failed and "model call failed",
                                  wrong_sends and f"submitted to {submits}, wanted {sends}",
                                  not reply.strip() and "no reply"]))
    print(f"{'PASS' if ok else 'FAIL'} {name:34s} {why or reply.strip()[:90]!r}  {calls}"[:400])
    return ok


async def main():
    results = []
    for run in range(RUNS):
        print(f"-- run {run + 1}")
        results += [await run_case(*c) for c in CASES]
    print(f"{MODEL}: {sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    asyncio.run(main())
