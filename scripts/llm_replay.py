"""Rerun captured LLM calls through a candidate prompt or model: cost and output differences.

    make llm-replay ARGS="--kind parse -n 50 [--prompt FILE [--base FILE]] [--model M]"

Reads the capture TMUXRC_LLM_CAPTURE names (README, "Replaying calls"). `--prompt` is an
edited copy of one openbus/*.txt prompt or fragment: its text replaces that file's (`--base`,
by default the file of the same name in this checkout) inside each captured system prompt.
Old and new costs are both today's list price of the tokens, each at its own model's rates
(no cache discount on either side, since a replay starts cold):
TMUXRC_IN_PER_M / TMUXRC_OUT_PER_M are the configured model's, and `--rates IN OUT` gives
`--model`'s. A call on a model of unknown rates, or with no usage reported, shows no cost.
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


def _amount(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e15  # not NaN, not infinite


def is_call(rec) -> bool:
    """Whole and well typed: a bad field found later would be found after paying for a call."""
    return (
        isinstance(rec, dict) and "output" in rec and _amount(rec.get("ts"))
        and all(isinstance(rec.get(k), str) for k in ("kind", "dest", "model", "text"))
        and all(k in rec and isinstance(rec[k], str | None) for k in ("prompt", "thinking"))
        and isinstance(usage := rec.get("usage"), list) and len(usage) == 4
        and all(map(_amount, usage)) and usage[1] <= usage[0]  # cached input is part of input
        and isinstance(rec["output"], str if rec["prompt"] is None else dict)  # a line, an object
    )


def load(path: str, kind: str) -> tuple[list[dict], float | None, int]:
    """Every captured call of `kind`, oldest first, with its system prompt; how many such
    calls a day the longest unbroken file holds (None under an hour); and how many calls
    lost their prompt to a write cut off mid-line."""
    from openbus.llm import _owner_only  # private, never followed through a symlink

    prompts, calls, rates, lost = {}, [], [(0, None)], 0
    for part in (path + ".1", path):  # the log kept aside is the older one
        mine, seen, made = [], [], 0  # this kind's replayable calls; every call's time
        # Bytes: json.loads skips a line of damaged UTF-8 (a ValueError) like any other.
        with suppress(FileNotFoundError), open(part, "rb", opener=_owner_only) as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except (ValueError, RecursionError):
                    continue  # cut off by a crash mid-write, or damaged
                if isinstance(rec, dict) and "system" in rec:
                    if isinstance(rec["system"], str) and isinstance(rec.get("prompt"), str):
                        prompts[rec["prompt"]] = rec["system"]
                    continue
                if not is_call(rec):
                    continue
                seen.append(rec["ts"])
                if rec["kind"] != kind:
                    continue
                made += 1  # one that lost its prompt still happened
                if rec["prompt"] is not None and rec["prompt"] not in prompts:
                    lost += 1
                    continue
                mine.append({**rec, "system": prompts.get(rec["prompt"])})
        span = max(seen) - min(seen) if seen else 0  # the gap between files is unknown
        rates.append((span, made / (span / 86400) if span >= 3600 else None))
        calls += mine
    return calls, max(rates)[1], lost


def lines(output) -> list[str]:
    """For the diff, with every nonprinting character escaped: an answer can echo a terminal's,
    and an invisible difference is still one. The only raw newlines are json.dumps's own."""
    text = json.dumps(output, indent=1, sort_keys=True, ensure_ascii=False)
    return "".join(c if c == "\n" or c.isprintable() else json.dumps(c)[1:-1]
                   for c in text).split("\n")


def home(model: str, dest: str) -> str:
    """The Vertex project and region a call on `model` goes to, from `dest`'s
    ("vertex:P:R:...") unless the name carries its own ("projects/P/locations/R/...")."""
    if model.startswith("projects/"):  # a publisher model or a tuned endpoint alike
        return "/".join(model.split("/")[:4])
    project, region = dest.split(":")[1:3]
    return f"projects/{project}/locations/{region}"


def pricer(llm, endpoint, named: str | None, given: list[float] | None):
    """cost(model, usage) in USD, or None where the model's rates aren't known."""
    def name(model: str) -> str:  # Google's "models/m", "publishers/google/models/m": m
        return model if endpoint else model.rpartition("/")[2]

    configured = name(endpoint.model if endpoint else llm._MODEL)  # noqa: SLF001
    # The configured model's own prices, each side on its own; unset, its public one.
    overrides = [os.environ.get(f"TMUXRC_{way}_PER_M") for way in ("IN", "OUT")]

    def public(model: str):  # a compatible endpoint's models have none
        if endpoint:
            return None
        if model in llm._RATES:  # noqa: SLF001
            return llm.rates(model)
        return llm.DEFAULT_RATES if model == llm.DEFAULT_MODEL else None

    def rates(model: str):
        model = name(model)
        if given and model == name(named or ""):
            return given
        if model != configured:
            return public(model)
        known = public(model) or (None, None)
        merged = [float(o) if o else p for o, p in zip(overrides, known, strict=True)]
        return None if None in merged else merged

    def cost(model: str, usage) -> float | None:
        in_tok, _, out_tok, _ = usage or (0, 0, 0, 0)
        if not in_tok or (per_m := rates(model)) is None:  # every real call sends some input
            return None
        return llm.gemini_cost(in_tok, 0, out_tok, per_m)
    return cost


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kind", default="parse")
    ap.add_argument("-n", type=int, default=50, help="replay the last N calls")
    ap.add_argument("--prompt", type=Path, help="candidate prompt file")
    ap.add_argument("--base", type=Path, help="the prompt file it replaces")
    ap.add_argument("--model", help="candidate model (default: each call's own), same endpoint")
    ap.add_argument("--rates", type=float, nargs=2, metavar=("IN", "OUT"),
                    help="--model's USD per 1M tokens")
    ap.add_argument("--capture", help="capture file (default: TMUXRC_LLM_CAPTURE)")
    a = ap.parse_args(argv)
    if a.n < 1:
        ap.error("-n must be at least 1")
    if a.rates and not (a.model and all(map(_amount, a.rates))):
        ap.error("--rates needs --model, and two prices")
    load_dotenv(dotenv_path())  # the daemon's configuration and credentials, before llm reads them
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")
    from openbus import classify, llm, llm_compatible  # they read their environment at import

    path = a.capture or os.environ.get("TMUXRC_LLM_CAPTURE")
    if not path:
        sys.exit("No capture: set TMUXRC_LLM_CAPTURE (README, Replaying calls) or pass --capture")
    try:
        calls, per_day, lost = load(path, a.kind)
    except OSError as e:
        sys.exit(f"Capture not read: {e}")
    if not calls:
        if not any(map(os.path.lexists, (path, path + ".1"))):
            sys.exit(f"No capture at {path}")
        sys.exit(f"No {a.kind} calls in {path}" + (f", {lost} lost their prompt to a cut-off write"
                                                    if lost else ""))
    llm._TRACE_LOG = ""  # the replay is not traffic  # noqa: SLF001
    os.environ["TMUXRC_LLM_CACHE"] = "0"  # a cache bills its storage, which no cost here shows
    endpoint = llm_compatible.classifier_endpoint()
    dest = llm.destination(endpoint)
    cost = pricer(llm, endpoint, a.model, a.rates)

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
    done = billed = priced = changed = failed = 0
    skipped = Counter()

    def charge(call: dict, usage) -> str:
        nonlocal old, new, billed, priced
        billed += 1
        was, now = cost(call["model"], call["usage"]), cost(llm._MODEL, usage)  # noqa: SLF001
        if was is None or now is None:
            return "cost unknown"
        priced += 1
        old += was
        new += now
        return f"${was:.6f} -> ${now:.6f}"

    for c in calls[-a.n:]:
        system = c["system"]
        # On Vertex, a model named by its full resource path carries its own project and region.
        moved = (dest.startswith("vertex:") and a.model
                 and home(a.model, dest) != home(c["model"], dest))
        if c.get("dest") != dest or moved:
            skipped["captured at another destination"] += 1  # never send it elsewhere
            continue
        if base is not None and (system is None or base not in system):
            skipped["captured under another prompt"] += 1
            continue
        if base is not None:
            system = system.replace(base, cand)
        try:
            llm._MODEL = a.model or c["model"]  # noqa: SLF001
            to = endpoint and dataclasses.replace(endpoint, model=llm._MODEL)  # noqa: SLF001
            out, usage = llm._ask(to, system, c["text"], thinking=c["thinking"])  # noqa: SLF001
        except Exception as e:  # noqa: BLE001 - one failed call is a result, not the end
            failed += 1
            usage = getattr(e, "usage", None)  # an answer that didn't parse is billed all the same
            price = charge(c, usage) if usage else "no usage reported"
            print(f"{c['ts']:.0f}  {price}  error: {e!r}")
            continue
        done += 1
        price = charge(c, usage)
        diff = list(difflib.unified_diff(lines(c["output"]), lines(out), "old", "new", lineterm=""))
        changed += bool(diff)
        verdict = "changed" if diff else "same"
        print(f"{c['ts']:.0f}  {price}  {verdict}")
        if diff:
            print("\n".join(diff[2:]))  # without the ---/+++ header
    if lost:
        skipped["prompt lost to a cut-off write"] = lost
    print(f"\n{done} replayed, {changed} changed, {failed} failed")
    for why, n in skipped.items():
        print(f"{n} skipped: {why}")
    if priced < billed:
        print(f"{billed - priced} left out of the costs: no usage reported, or a model's rates "
              "aren't known (--rates, TMUXRC_IN_PER_M / TMUXRC_OUT_PER_M)")
    if priced:
        print(f"total ${old:.4f} -> ${new:.4f}, "
              f"per call ${old / priced:.6f} -> ${new / priced:.6f}")
    if priced and per_day:
        print(f"a month at {per_day:.3g} {a.kind} calls/day: "
              f"${old / priced * per_day * 30:.2f} -> ${new / priced * per_day * 30:.2f}")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
