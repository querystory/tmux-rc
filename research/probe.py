"""Research harness: how well does Flash Lite "see" a terminal pane?

Captures the current (or a target) tmux pane three ways — plain text, rendered PNG,
and text+image — sends each to Flash Lite with the same parser prompt, and prints the
JSON each returns plus token counts. Lets us compare input modes empirically before
committing the architecture.

Usage (from repo root, venv active; it reads no .env, see research/eval/README.md):
    export GOOGLE_CLOUD_PROJECT=<project> TMUXRC_METRICS_LOG=<file>
    python -m research.probe [pane_target]     # e.g. %0  or  session:win
    python -m research.probe --save NAME        # also save the capture+png to research/samples/

Model head-to-head (text-only, matching the daemon hot path) over a saved sample's
already-assembled pane text — the same `_parse` call, just parameterized on model id and
repeated for a median. Used by docs/benchmarks/. `SAMPLE` is either a research/samples
`.txt` or a JSON with a top-level "pane_text" (an OTel-captured payload):
    python -m research.probe --sample SAMPLE \
        --models gemini-3.1-flash-lite,gemini-3.5-flash-lite --repeat 3
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
from pathlib import Path

from openbus import tmux

# Prices AND the tokens→cost arithmetic come from the daemon (not a copy here): this file
# used to hardcode 2.5-flash-lite's $0.10/$0.40 long after the move to 3.1, quoting costs
# ~2.5x low. `_tokens_cost` is the daemon's single source of truth for both.
from openbus.llm import _MODEL, _client, _parse_json, _record, _tokens_cost, provider
from openbus.render import render_png

from .eval import require_eval_env

SAMPLES = Path(__file__).parent / "samples"

# The parser prompt under test IS the production one — import it (single source of
# truth) rather than keeping a copy here that silently drifts from what ships.
from openbus.classify import parser_prompt  # noqa: E402

PROMPT = parser_prompt()


def _capture_ansi(pane_id: str) -> str:
    return subprocess.run(
        ["tmux", "capture-pane", "-p", "-e", "-J", "-t", pane_id, "-S", "-50"],
        capture_output=True, text=True,
    ).stdout


def _parse(parts, model: str | None = None) -> dict:
    """Run one parse and return quality + tokens + latency + cost estimate.

    `model` defaults to this environment's TMUXRC_GEMINI_MODEL (else the built-in one) at
    its TMUXRC_IN_PER_M/OUT_PER_M (else list): export the daemon's to match it. The
    head-to-head mode passes each id under test. Everything else (prompt, temp 0, JSON
    mime, out-token cost) matches the daemon's classify_text call so results are
    apples-to-apples with production."""
    import time

    from google.genai import types

    client = _client()
    t0 = time.time()
    resp = client.models.generate_content(
        model=model or _MODEL, contents=parts,
        config=types.GenerateContentConfig(
            system_instruction=PROMPT, response_mime_type="application/json", temperature=0.0
        ),
    )
    latency = time.time() - t0
    # Tokens/cost off the response's own usage_metadata via the daemon's `_tokens_cost` —
    # i.e. billed exactly as production bills. A `count_tokens(contents=parts)` call here
    # would count ONLY the pane text and silently omit PROMPT, which rides along as
    # `system_instruction` and is comparable in size to the pane itself — that undercounted
    # input (and cost) roughly 2x on every call.
    # `cached` is broken out because prompt_token_count INCLUDES it and it bills at 10% of
    # list — _tokens_cost already discounts it, so cost here is cache-aware like production's.
    usage = in_tokens, cached, out_tokens, cost, unpriced = _tokens_cost(resp, model)
    _record(usage, provider(), model or _MODEL, "eval")
    # The daemon's own salvage, not a private one: llm._parse_json tolerates the trailing
    # garbage flash-lite sometimes emits. Re-implementing "did it parse?" here would score
    # a model as failing on output production accepts.
    try:
        result = _parse_json(resp.text)
    except Exception:  # noqa: BLE001 - a probe records unparseable output, it does not raise
        result = {"_raw": resp.text}
    return {"json": result, "in": in_tokens, "cached": cached, "out": out_tokens,
            "latency": latency, "cost": cost, "unpriced": unpriced}


def _price(cost: float, unpriced: bool) -> str:
    """Per 1k calls; a model with no known price shows as such, never as a cheap $0."""
    return "unpriced" if unpriced else f"${cost * 1000:.3f}"


def _load_sample_text(path: Path) -> str:
    """Pull the pane text from a saved sample: a plain `.txt` capture, or a JSON with a
    top-level "pane_text" (an OTel-captured, already-assembled payload). Exits with a
    one-line message on the common CLI mistakes (missing file, bad JSON, no pane_text)
    instead of dumping a traceback."""
    try:
        raw = path.read_text(encoding="utf-8")  # pane captures carry non-ASCII (❯, box chars, ⟪…⟫)
    except OSError as e:
        sys.exit(f"can't read sample {path}: {e}")
    if path.suffix != ".json":
        return raw
    try:
        return json.loads(raw)["pane_text"]
    except json.JSONDecodeError as e:
        sys.exit(f"sample {path} is not valid JSON: {e}")
    except KeyError:
        sys.exit(f'sample {path} has no top-level "pane_text"')


def _bench_models(sample: Path, models: list[str | None], repeat: int) -> None:
    """Text-only head-to-head: run one sample through each model `repeat` times, print the
    JSON once per model plus median latency / tokens / cost. Matches the daemon hot path
    (text-only, production prompt) so it's directly comparable to what ships."""
    text = _load_sample_text(sample)
    print(f"sample {sample.name}  —  {len(text)} chars text-only, {repeat}x each\n")
    summary = []
    for model in models:
        runs = [_parse([text], model=model) for _ in range(repeat)]
        name = model or _MODEL  # None: the daemon's, at the daemon's price
        # Median every metric over the repeats — the point of --repeat is to smooth
        # run-to-run variance, so tokens/cost are aggregated like latency (not the last
        # run, which would skew the summary if responses vary even at temp=0).
        def med(k, runs=runs):
            return statistics.median(r[k] for r in runs)

        med_lat, cost = med("latency"), med("cost")
        itok, otok = round(med("in")), round(med("out"))
        price = _price(cost, any(r["unpriced"] for r in runs))
        summary.append((name, itok, otok, med_lat, price))
        print(f"===== {name}  ({itok} in / {otok} out tok · "
              f"median {med_lat:.2f}s over {repeat} · {price}/1k) =====")
        print(json.dumps(runs[-1]["json"], indent=2, ensure_ascii=False))
        print()
    print("===== SUMMARY =====")
    print(f"{'model':28} {'in':>6} {'out':>5} {'med lat':>8} {'$/1k':>8}")
    for model, itok, otok, lat, price in summary:
        print(f"{model:28} {itok:>6} {otok:>5} {lat:>7.2f}s {price:>8}")


def main() -> None:
    from google.genai import types

    require_eval_env()
    argv = sys.argv[1:]

    def _take(flag):  # pull "--flag VALUE" out of argv, returning VALUE or None
        nonlocal argv
        if flag in argv:
            i = argv.index(flag)
            if i + 1 >= len(argv):
                sys.exit(f"{flag} needs a value")
            val = argv[i + 1]
            argv = argv[:i] + argv[i + 2:]
            return val
        return None

    sample = _take("--sample")
    models = _take("--models")
    raw_repeat = _take("--repeat")
    try:
        repeat = int(raw_repeat) if raw_repeat else 3
    except ValueError:
        sys.exit(f"--repeat must be an integer, got {raw_repeat!r}")
    if sample:  # model head-to-head over a saved sample — no tmux/live capture
        if repeat < 1:
            sys.exit("--repeat must be >= 1")
        # Tolerate "a, b" / trailing commas; reject an all-empty list rather than send a
        # blank model id downstream to a confusing Vertex error.
        model_ids = [m.strip() for m in models.split(",") if m.strip()] if models else [None]
        if not model_ids:
            sys.exit("--models is empty")
        require_eval_env(files=(sample,))  # its sample must not be the log
        _bench_models(Path(sample), model_ids, repeat)
        return

    # Live capture mode ignores these, and _take already removed them from argv — so
    # without this they'd vanish silently and the run would look like it honored them.
    for flag, val in (("--models", models), ("--repeat", raw_repeat)):
        if val is not None:
            sys.exit(f"{flag} only applies with --sample (live capture mode ignores it)")

    save_name = _take("--save")
    target = argv[0] if argv else None
    if save_name:  # the capture it saves must not land on the log
        require_eval_env(files=[SAMPLES / f"{save_name}.{ext}" for ext in ("txt", "png")])

    pane = tmux.find_pane(target)
    if pane is None:
        print("no pane found")
        return
    plain = tmux.capture_pane(pane.id)
    ansi = _capture_ansi(pane.id)
    png = render_png(ansi)

    if save_name:
        SAMPLES.mkdir(parents=True, exist_ok=True)
        (SAMPLES / f"{save_name}.txt").write_text(plain)
        (SAMPLES / f"{save_name}.png").write_bytes(png)
        print(f"saved sample '{save_name}' to {SAMPLES}\n")

    img = types.Part.from_bytes(data=png, mime_type="image/png")
    modes = {
        "TEXT      ": [plain],
        "IMAGE     ": [img],
        "TEXT+IMAGE": [plain, img],
    }
    print(f"pane {pane.id} ({pane.label})  —  PNG {len(png) // 1024}KB\n")
    rows = []
    for name, parts in modes.items():
        m = _parse(parts)
        rows.append((name, m))
        print(f"===== {name}  ({m['in']} in / {m['out']} out tok · "
              f"{m['latency']:.1f}s · {_price(m['cost'], m['unpriced'])}/1k calls) =====")
        print(json.dumps(m["json"], indent=2, ensure_ascii=False))
        print()
    print("===== SUMMARY =====")
    print(f"{'mode':12} {'in':>6} {'out':>5} {'latency':>8} {'$/1k calls':>11}")
    for name, m in rows:
        print(
            f"{name:12} {m['in']:>6} {m['out']:>5} "
            f"{m['latency']:>7.1f}s {_price(m['cost'], m['unpriced']):>10}"
        )


if __name__ == "__main__":
    main()
