"""How long an agent worked on the first prompt it was given, and the tokens that took, from
the records its own session keeps (docs/design/side-by-side.md, "Time and tokens").

The same measure for every agent read here: from that prompt to the agent's last closing
message before another one, as later requests are not the task. Nothing where a record does
not say: a turn cut short, a format not known, an agent that keeps none."""
from __future__ import annotations

import contextlib
import json
from datetime import datetime
from pathlib import Path


def _at(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


# Each reader says what a record means: ("prompt", when), ("call", id, tokens), ("end", when),
# ("more",) for a turn that goes on, ("over",) for one nothing can follow or ("helper",), whose
# tokens are recorded elsewhere. Tokens are what the model read anew and what it wrote: input
# read again from the cache is most of any session's total and says how many calls were made.
def _claude(e: dict):
    if e.get("isSidechain"):
        yield ("helper",)
    elif e.get("type") == "user" and (e.get("promptSource") == "sdk"
                                      or (e.get("origin") or {}).get("kind") == "human"):
        yield "prompt", _at(e["timestamp"])
    elif e.get("type") == "assistant":
        m = e["message"]
        u = m["usage"]  # on every record of a message: the last is whole
        yield "call", m["id"], (u["input_tokens"] + u.get("cache_creation_input_tokens", 0)
                                + u["output_tokens"])
        yield ("end", _at(e["timestamp"])) if m.get("stop_reason") == "end_turn" else ("more",)


def _codex(e: dict):
    p = e.get("payload") or {}
    kind = p.get("type")
    if kind == "task_started":
        yield "prompt", _at(e["timestamp"])
    elif kind == "token_count" and p.get("info"):
        u = p["info"]["total_token_usage"]
        yield "call", "all", u["input_tokens"] - u["cached_input_tokens"] + u["output_tokens"]
    elif kind == "function_call" and p.get("name") == "spawn_agent":
        yield ("helper",)
    elif kind == "task_complete":
        yield "end", _at(e["timestamp"])
        yield ("over",)
    elif kind == "turn_aborted":
        yield ("over",)


def _freehand(e: dict):
    kind = e.get("kind")
    if kind == "user":
        yield "prompt", e["ts"]
    elif kind == "model_call":
        yield "call", e["request"], e["input_tokens"] - e["cached_tokens"] + e["output_tokens"]
    elif kind in ("assistant", "tool_call"):
        yield ("end", e["ts"]) if kind == "assistant" else ("more",)


def _antigravity(e: dict):
    if e.get("type") == "USER_INPUT":
        yield "prompt", _at(e["created_at"])
    elif e.get("type") == "PLANNER_RESPONSE":
        yield "call", e["step_index"], e["input_tokens"] + e["output_tokens"]
        yield ("more",) if e.get("tool_calls") else ("end", _at(e["created_at"]))


READERS = {"claude": _claude, "codex": _codex, "freehand": _freehand, "antigravity": _antigravity}


def record(icon: str, session: str, source: str | None) -> Path | None:
    """The file an agent's session is recorded in, as it was started."""
    if icon == "antigravity":
        return (Path.home() / ".gemini/antigravity-cli/brain" / session
                / ".system_generated/logs/transcript.jsonl")
    if icon not in READERS or not source:
        return None
    path = Path(source)
    if icon == "codex":  # a resumed thread goes on in another rollout: names sort by start
        return min(path.parents[3].glob(f"*/*/*/rollout-*-{session}*.jsonl"), default=None)
    return path.parent / "log/journal.jsonl" if icon == "freehand" else path


def _begun(helper: Path) -> float:
    """When a Claude subagent started, by its own transcript: at once if that can't be read."""
    with contextlib.suppress(OSError, ValueError, TypeError, AttributeError), helper.open() as f:
        for line in f:
            if when := json.loads(line).get("timestamp"):
                return _at(when)
    return 0


def read(icon: str, path: Path) -> dict:
    """{seconds, tokens} as far as they are known, and `done` once nothing can change them."""
    start = end = None
    calls: dict = {}
    helped = done = False
    try:
        with path.open(errors="replace") as f:  # a line at a time: some hold 100 MB of images
            for line in f:
                for what, *more in READERS[icon](json.loads(line)):
                    if what == "over" or (what == "prompt" and start is not None):
                        done = True
                    elif what == "prompt":
                        start = more[0]
                    elif what == "call":
                        calls[more[0]] = more[1]
                    elif what == "helper":
                        helped = True
                    else:
                        end = more[0] if more else None
                if done:
                    break
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}  # half written, or not as known: read again once it changes
    helped = helped or (icon == "claude" and end is not None and any(
        _begun(f) <= end for f in path.with_suffix("").glob("subagents/**/*.jsonl")))
    known = {"seconds": round(end - start), "tokens": None if helped else sum(calls.values())
             } if None not in (start, end) else {}
    return {k: v for k, v in known.items() if v} | ({"done": True} if done else {})
