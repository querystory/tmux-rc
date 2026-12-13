"""Rerun captured LLM calls through a candidate prompt or model: cost and output differences.

    make llm-replay ARGS="--kind parse -n 50 [--prompt FILE [--base FILE]] [--model M]"

Reads the capture TMUXRC_LLM_CAPTURE names (README, "Replaying calls"). `--prompt` is an
edited copy of one openbus/*.txt prompt or fragment: its text replaces that file's (`--base`,
by default the file of the same name in this checkout) inside each captured system prompt.
New costs are priced at TMUXRC_IN_PER_M / TMUXRC_OUT_PER_M, so set them for another model.
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import json
import os
import sys
from contextlib import suppress
from pathlib import Path

from dotenv import load_dotenv

from openbus.config import dotenv_path


def load(path: str, kind: str) -> tuple[list[dict], float | None]:
    """Every captured call of `kind`, oldest first, with its system prompt, and how many
    such calls the capture holds per day (None over too short a span to say)."""
    prompts, calls = {}, []
    for part in (path + ".1", path):  # the log kept aside is the older one
        with suppress(FileNotFoundError), open(part, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a line cut off by a crash mid-write
                if "system" in rec:
                    prompts[rec["prompt"]] = rec["system"]
                elif rec.get("kind") == kind:
                    calls.append({**rec, "system": prompts.get(rec["prompt"])})
    span = calls[-1]["ts"] - calls[0]["ts"] if calls else 0
    return calls, len(calls) / (span / 86400) if span > 0 else None


def lines(output) -> list[str]:
    if isinstance(output, str):
        return output.splitlines()
    return json.dumps(output, indent=1, sort_keys=True, ensure_ascii=False).splitlines()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kind", default="parse")
    ap.add_argument("-n", type=int, default=50, help="replay the last N calls")
    ap.add_argument("--prompt", type=Path, help="candidate prompt file")
    ap.add_argument("--base", type=Path, help="the prompt file it replaces")
    ap.add_argument("--model", help="candidate model")
    ap.add_argument("--capture", help="capture file (default: TMUXRC_LLM_CAPTURE)")
    a = ap.parse_args(argv)
    load_dotenv(dotenv_path())  # the daemon's configuration and credentials, before llm reads them
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")
    from openbus import llm, llm_compatible  # it reads its environment at import

    path = a.capture or os.environ.get("TMUXRC_LLM_CAPTURE")
    if not path:
        sys.exit("No capture: set TMUXRC_LLM_CAPTURE (README, Replaying calls) or pass --capture")
    calls, per_day = load(path, a.kind)
    llm._CAPTURE = llm._TRACE_LOG = ""  # the replay is not traffic  # noqa: SLF001
    endpoint = llm_compatible.classifier_endpoint()
    if a.model and endpoint:
        endpoint = dataclasses.replace(endpoint, model=a.model)
    elif a.model:
        llm._MODEL = a.model  # noqa: SLF001
    base = a.prompt and (a.base or Path(llm.__file__).with_name(a.prompt.name)).read_text()
    old = new = 0.0
    done = changed = skipped = 0
    for c in calls[-a.n:]:
        system = c["system"]
        if base is not None and (system is None or base not in system):
            skipped += 1  # captured under another prompt, or a kind without one
            continue
        if base is not None:
            system = system.replace(base, a.prompt.read_text())
        try:
            out, usage = llm._ask(endpoint, system, c["text"], thinking=c["thinking"])  # noqa: SLF001
        except Exception as e:  # noqa: BLE001 - one failed call is a result, not the end
            print(f"{c['ts']:.0f}  error: {e}")
            continue
        done += 1
        old += c["usage"][3]
        new += usage[3]
        diff = list(difflib.unified_diff(lines(c["output"]), lines(out), "old", "new", lineterm=""))
        changed += bool(diff)
        verdict = "changed" if diff else "same"
        print(f"{c['ts']:.0f}  ${c['usage'][3]:.6f} -> ${usage[3]:.6f}  {verdict}")
        if diff:
            print("\n".join(diff[2:]))  # without the ---/+++ header
    print(f"\n{done} replayed, {changed} changed, {skipped} skipped (prompt not in them)")
    if done:
        print(f"total ${old:.4f} -> ${new:.4f}, per call ${old / done:.6f} -> ${new / done:.6f}")
    if done and per_day:
        print(f"a month at {per_day:.3g} {a.kind} calls/day: "
              f"${old / done * per_day * 30:.2f} -> ${new / done * per_day * 30:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
