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
from collections import Counter
from contextlib import suppress
from pathlib import Path

from dotenv import load_dotenv

from openbus.config import dotenv_path


def load(path: str, kind: str) -> tuple[list[dict], float | None, int]:
    """Every captured call of `kind`, oldest first, with its system prompt; how many such
    calls a day the longest unbroken file holds (None under an hour); and how many calls
    lost their prompt to a write cut off mid-line."""
    from openbus.llm import _owner_only  # private, never followed through a symlink

    prompts, calls, rates, lost = {}, [], [(0, None)], 0
    for part in (path + ".1", path):  # the log kept aside is the older one
        mine, seen = [], []  # this kind's calls; every call's time
        with suppress(FileNotFoundError), open(part, encoding="utf-8", opener=_owner_only) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    if "system" in rec:
                        prompts[rec["prompt"]] = rec["system"]
                        continue
                    seen.append(float(rec["ts"]))
                    if rec["kind"] != kind:
                        continue
                    if rec["prompt"] is not None and rec["prompt"] not in prompts:
                        lost += 1
                        continue
                    mine.append({**rec, "system": prompts.get(rec["prompt"])})
                except (ValueError, TypeError, KeyError):
                    continue  # cut off by a crash mid-write, or not a capture line
        span = max(seen) - min(seen) if seen else 0  # the gap between files is unknown
        rates.append((span, len(mine) / (span / 86400) if span >= 3600 else None))
        calls += mine
    return calls, max(rates)[1], lost


def lines(output) -> list[str]:
    """For the diff, with control characters escaped: an answer can echo a terminal's."""
    return json.dumps(output, indent=1, sort_keys=True, ensure_ascii=False).splitlines()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kind", default="parse")
    ap.add_argument("-n", type=int, default=50, help="replay the last N calls")
    ap.add_argument("--prompt", type=Path, help="candidate prompt file")
    ap.add_argument("--base", type=Path, help="the prompt file it replaces")
    ap.add_argument("--model", help="candidate model, on the provider the calls were captured on")
    ap.add_argument("--capture", help="capture file (default: TMUXRC_LLM_CAPTURE)")
    a = ap.parse_args(argv)
    if a.n < 1:
        ap.error("-n must be at least 1")
    load_dotenv(dotenv_path())  # the daemon's configuration and credentials, before llm reads them
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")
    from openbus import classify, llm, llm_compatible  # they read their environment at import

    path = a.capture or os.environ.get("TMUXRC_LLM_CAPTURE")
    if not path:
        sys.exit("No capture: set TMUXRC_LLM_CAPTURE (README, Replaying calls) or pass --capture")
    calls, per_day, lost = load(path, a.kind)
    if not calls:
        sys.exit(f"No {a.kind} calls in {path}")
    llm._TRACE_LOG = ""  # the replay is not traffic  # noqa: SLF001
    endpoint = llm_compatible.classifier_endpoint()
    dest, model = llm.destination(endpoint), endpoint.model if endpoint else llm._MODEL  # noqa: SLF001
    if a.model and endpoint:
        endpoint = dataclasses.replace(endpoint, model=a.model)
    elif a.model:
        llm._MODEL = a.model  # noqa: SLF001

    def composed(text: str) -> str:  # a parser template with its fragments filled in
        return classify.compose_prompt(lambda name: text if name == "parser_prompt.txt" else
                                       Path(classify.__file__).with_name(name).read_text())

    base = cand = None
    if a.prompt:
        base = composed((a.base or Path(llm.__file__).with_name(a.prompt.name)).read_text())
        cand = composed(a.prompt.read_text())
        if not base.strip():
            sys.exit(f"{a.base or a.prompt.name}: nothing to replace")
    old = new = 0.0
    done = changed = failed = 0
    skipped = Counter()
    for c in calls[-a.n:]:
        system = c["system"]
        if (c.get("dest"), c["model"] if not a.model else model) != (dest, model):
            skipped["captured at another destination or model"] += 1  # never send it elsewhere
            continue
        if base is not None and (system is None or base not in system):
            skipped["captured under another prompt"] += 1
            continue
        if base is not None:
            system = system.replace(base, cand)
        try:
            out, usage = llm._ask(endpoint, system, c["text"], thinking=c["thinking"])  # noqa: SLF001
        except Exception as e:  # noqa: BLE001 - one failed call is a result, not the end
            failed += 1
            print(f"{c['ts']:.0f}  error: {e!r}")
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
    if lost:
        skipped["prompt lost to a cut-off write"] = lost
    print(f"\n{done} replayed, {changed} changed, {failed} failed")
    for why, n in skipped.items():
        print(f"{n} skipped: {why}")
    if done:
        print(f"total ${old:.4f} -> ${new:.4f}, per call ${old / done:.6f} -> ${new / done:.6f}")
    if done and per_day:
        print(f"a month at {per_day:.3g} {a.kind} calls/day: "
              f"${old / done * per_day * 30:.2f} -> ${new / done * per_day * 30:.2f}")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
