"""CLI for the prompt-eval harness. Runs the corpus through the production classifier
prompt + model, scores each sample, prints a PASS/FAIL table, exits non-zero if any
sample fails (so it's CI-usable and A/B-usable).

    python -m research.eval                         # whole corpus, production prompt+model
    python -m research.eval --sample <name>         # one sample
    python -m research.eval --model gemini-3.5-flash-lite   # A/B a different model
    python -m research.eval --prompt path/to/candidate_prompt.txt  # A/B a prompt edit
    python -m research.eval --repeat 3              # each sample 3 times, scored by majority

Runs on the daemon's own Google project or key unless the environment names another, and
its calls are in the daemon's metrics log as `eval` — see research/eval/README.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import use_daemon_google

if __name__ == "__main__":  # before openbus.llm reads the daemon's model and price, once
    use_daemon_google()

from openbus import llm
from openbus.classify import PARSER_SUMMARY_FIELDS, compose_prompt, parser_prompt
from openbus.config import summary_language_prompt

from . import use_daemon_google
from .harness import evaluate, format_table, load_corpus, majority


def candidate_parser_prompt(composed: str):
    """A stand-in for `parser_prompt` that appends the summary-language suffix on call.

    `--prompt` composes its fragments once, before any sample runs. The suffix reads
    `TMUXRC_SUMMARY_LANGUAGE`, which the harness sets inside each sample, so applying
    it here — not at compose time — is what makes an A/B run use production's prompt.
    """
    def prompt() -> str:
        return composed + summary_language_prompt(PARSER_SUMMARY_FIELDS)
    return prompt


def _vertex_caller(model: str):
    """A `llm_fn(system, text) -> dict|None` bound to `model`, using the daemon's real
    Vertex client with production call settings (temperature 0, JSON mime) — the SAME
    path openbus.llm.classify_text uses, so results match production. Kept here (not in
    harness.py) so the harness core stays import-light and stub-testable."""
    from google.genai import types

    def call(system: str, text: str) -> dict | None:
        resp = llm._client().models.generate_content(
            model=model,
            contents=[text],
            config=types.GenerateContentConfig(
                system_instruction=system,
                response_mime_type="application/json",
                temperature=0.0,
                thinking_config=llm._thinking_config(None, types),
            ),
        )
        # The daemon's own model at its pinned price, if it has one; an A/B model at its list.
        priced = None if model == llm._MODEL else model
        llm._record(llm._tokens_cost(resp, priced), llm.provider(), model, "eval")
        try:
            # Reuse production's tolerant parser (salvages the first object when the
            # model emits trailing garbage after valid JSON — happens even with
            # response_mime_type=application/json), so the harness sees exactly what
            # openbus.llm.classify_text would parse, not a stricter subset.
            return llm._parse_json(resp.text or "")
        except (json.JSONDecodeError, ValueError):
            return None

    return call


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m research.eval")
    ap.add_argument("--model", default=llm._MODEL, help="model id to classify with (A/B)")
    ap.add_argument(
        "--prompt",
        type=Path,
        help="candidate parser prompt file (default: the production parser_prompt.txt)",
    )
    ap.add_argument("--sample", help="run only this sample (by name, no extension)")
    ap.add_argument(
        "--judge-model",
        default=llm._MODEL,
        help="model id for the free-text judge (default: same as --model's family)",
    )
    ap.add_argument("--repeat", type=int, default=1,
                    help="run each sample N times and score it by majority (see README)")
    args = ap.parse_args()
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")

    samples = load_corpus(args.sample)

    # The classifier call uses the candidate prompt if given, else the production one.
    # We monkeypatch the loader the classify() path reads, so the whole production
    # pipeline (payload assembly, overrides) runs against the candidate prompt with no
    # duplicated call logic — this is HOW a prompt edit gets regression-tested.
    if args.prompt:
        # Read the candidate verbatim, matching the production loader. Boundary
        # whitespace changes tokenization and must not differ between A/B and live.
        prompt_text = compose_prompt(lambda name: (
            args.prompt if name == "parser_prompt.txt" else args.prompt.with_name(name)
        ).read_text(encoding="utf-8"))
        import openbus.classify as C

        # Call-time suffix: a sample's summary_language is not set until it runs.
        C.parser_prompt = candidate_parser_prompt(prompt_text)  # type: ignore[assignment]
        print(f"prompt:  {args.prompt} (candidate)")
    else:
        print(f"prompt:  openbus/parser_prompt.txt (production, {len(parser_prompt())} chars)")
    print(f"model:   {args.model}")
    print(f"judge:   {args.judge_model}")
    print(f"samples: {len(samples)}\n")

    classify_llm = _vertex_caller(args.model)
    judge_llm = _vertex_caller(args.judge_model)
    results = [majority([evaluate(s, classify_llm, judge_llm) for _ in range(args.repeat)])
               for s in samples]

    print(format_table(results))
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
