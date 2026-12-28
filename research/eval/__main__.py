"""CLI for the prompt-eval harness. Runs the corpus through the production classifier
prompt + model, scores each sample, prints a PASS/FAIL table, exits non-zero if any
sample fails (so it's CI-usable and A/B-usable).

    python -m research.eval                         # whole corpus, production prompt+model
    python -m research.eval --sample <name>         # one sample
    python -m research.eval --model gemini-3.5-flash-lite   # A/B a different model
    python -m research.eval --prompt path/to/candidate_prompt.txt  # A/B a prompt edit
    python -m research.eval --repeat 3              # each sample 3 times, scored by majority
    python -m research.eval --jobs 1                # one sample at a time

Needs the three Vertex vars in the environment (GOOGLE_CLOUD_PROJECT,
VERTEX_AI_REGION_GEMINI, GOOGLE_APPLICATION_CREDENTIALS) — see research/eval/README.md.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import sys
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from itertools import islice
from pathlib import Path

from openbus import llm
from openbus.classify import (
    PARSER_SUMMARY_FIELDS,
    bootstrap_prompt,
    compose_prompt,
    parser_prompt,
)
from openbus.config import summary_language_prompt

from .harness import Result, Sample, evaluate, format_table, load_corpus, majority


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
        try:
            # Reuse production's tolerant parser (salvages the first object when the
            # model emits trailing garbage after valid JSON — happens even with
            # response_mime_type=application/json), so the harness sees exactly what
            # openbus.llm.classify_text would parse, not a stricter subset.
            return llm._parse_json(resp.text)
        except (json.JSONDecodeError, ValueError, TypeError):  # TypeError: no text (blocked)
            return None

    return call


_forked = {}  # what each worker of `run_corpus` runs, inherited through the fork


def _run_forked(sample: Sample) -> Result:
    return _forked["run"](sample)


def run_corpus(run, samples: list[Sample], jobs: int) -> list[Result]:
    """`run` over every sample, `jobs` at a time, results in the corpus's order.

    Almost all of a run is waiting on the model. Processes, not threads: a sample patches
    the environment and the classifier's module for its own run. Forked, so a candidate
    prompt and the callers carry over; no client exists yet to be shared.
    """
    jobs = min(jobs, len(samples))
    if jobs <= 1:
        return [run(s) for s in samples]
    _forked["run"] = run
    todo, results = iter(enumerate(samples)), {}
    with ProcessPoolExecutor(jobs, mp_context=multiprocessing.get_context("fork")) as pool:
        running = {}
        # Never more than `jobs` submitted, so an error or Ctrl-C starts no more billed samples.
        while batch := {pool.submit(_run_forked, sample): number
                        for number, sample in islice(todo, jobs - len(running))} | running:
            done, _ = wait(batch, return_when=FIRST_COMPLETED)
            results |= {batch[future]: future.result() for future in done}
            running = {future: number for future, number in batch.items() if future not in done}
    return [results[number] for number in range(len(samples))]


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
    ap.add_argument("--jobs", type=int, default=1 if sys.platform == "darwin" else 12,
                    help="samples in flight at once (macOS defaults to 1: its proxy lookup can "
                         "crash a forked process)")
    args = ap.parse_args()
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")
    if args.jobs < 1:
        ap.error("--jobs must be at least 1")

    samples = load_corpus(args.sample)

    # The classifier call uses the candidate prompt if given, else the production one.
    # We monkeypatch the loader the classify() path reads, so the whole production
    # pipeline (payload assembly, overrides) runs against the candidate prompt with no
    # duplicated call logic — this is HOW a prompt edit gets regression-tested.
    if args.prompt:
        # --prompt swaps the parser prompt only; a summary sample would grade production's.
        if args.sample and samples[0].bootstrap:
            ap.error("--prompt swaps the parser prompt; to A/B a summary sample, run it in "
                     "a worktree holding the candidate bootstrap_prompt.txt")
        samples = [s for s in samples if not s.bootstrap]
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
    if any(s.bootstrap for s in samples):
        print(f"summary: openbus/bootstrap_prompt.txt ({len(bootstrap_prompt())} chars)")
    print(f"model:   {args.model}")
    print(f"judge:   {args.judge_model}")
    print(f"samples: {len(samples)}\n")

    classify_llm = _vertex_caller(args.model)
    judge_llm = _vertex_caller(args.judge_model)
    results = run_corpus(
        lambda s: majority([evaluate(s, classify_llm, judge_llm) for _ in range(args.repeat)]),
        samples, args.jobs)

    print(format_table(results))
    return 0 if all(r.passed for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
