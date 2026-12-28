"""What each LLM feature costs a month at this machine's own usage, from the daemon's
metrics log (openbus/llm.py, one line per call, tagged with its `kind`).

    make llm-costs                                  # every kind, last 14 days
    make llm-costs ARGS="--like summary --calls-per-day 300"   # a new feature, priced
                                                    # at a similar one's cost per call

Run it in the live checkout, whose .env names the ledger, or pass --log: a worktree has no
.env. A PR that adds or changes an LLM call comes with this estimate (AGENTS.md). The figures
are the user's own spend: they go on the user's scratch page, never in the public repo.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv

from openbus.config import dotenv_path, metrics_log

DAYS_PER_MONTH = 30
# Kinds that began to log after others were tagged: Live sessions wrote no line, and page
# descriptions counted as summaries. They are observed from the first line of any of them,
# when that logging began, so a kind first used lately still counts its quiet days.
LATER = ("live", "describe")


def costs(lines, days: float, now: float) -> tuple[float, dict[str, tuple[int, float, float]],
                                                   set[str]]:
    """(days the whole log is observed, {kind: (calls, cost, days observed)}, the kinds with
    a $0 call other than an empty Live session, as an unpriced endpoint or one reporting no
    usage logs) over the last `days`.
    Unlabelled lines are observed from the log's first line, tagged kinds from its first
    tagged one, LATER ones from the first of any of them (all read from every line, old ones
    too), so neither a young log nor one tagged only lately dilutes a rate."""
    since, start, tagged, per = now - days * 86400, now, now, defaultdict(lambda: [0, 0.0])
    later = now
    unpriced = set()
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or "ts" not in r:
            continue
        start = min(start, r["ts"])
        if r.get("kind"):
            tagged = min(tagged, r["ts"])
        if r.get("kind") in LATER:
            later = min(later, r["ts"])
        if r["ts"] < since or "cost" not in r:
            continue
        kind = r.get("kind") or "unlabelled"  # lines from before calls carried a kind
        per[kind][0] += 1
        per[kind][1] += r["cost"]
        # Tokens spent and none charged, or no token count at all (an endpoint that reports
        # no usage): only a Live session that never spoke really costs nothing.
        if not r["cost"] and (kind != "live" or r.get("in") or r.get("out")):
            unpriced.add(kind)

    def observed(kind):
        first = {"unlabelled": start, **dict.fromkeys(LATER, later)}.get(kind, tagged)
        return max(now - max(first, since), 3600) / 86400
    return (observed("unlabelled"), {k: (n, c, observed(k)) for k, (n, c) in per.items()},
            unpriced)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    load_dotenv(dotenv_path())  # the daemon's own configuration, so its log path
    ap.add_argument("--log", default=metrics_log())
    ap.add_argument("--days", type=float, default=14)
    ap.add_argument("--like", help="price a new feature at this kind's cost per call")
    ap.add_argument("--calls-per-day", type=float, help="the new feature's expected rate")
    a = ap.parse_args(argv)
    if bool(a.like) != (a.calls_per_day is not None):
        ap.error("--like and --calls-per-day go together")
    path = Path(a.log)
    if not path.exists():
        ap.error(f"no metrics log at {path}")
    with path.open(errors="replace") as lines:  # streamed: the ledger only grows
        days, per, unpriced = costs(lines, a.days, time.time())
    print(f"{path}, last {a.days:g} days\n")
    print(f"{'kind':<14}{'days':>6}{'calls/day':>11}{'$/1k calls':>12}{'$/month':>10}")
    for kind, (n, c, seen) in sorted(per.items(), key=lambda kv: -kv[1][1] / kv[1][2]):
        print(f"{kind:<14}{seen:>6.1f}{n / seen:>11.0f}{c / n * 1000:>12.3f}"
              f"{c / seen * DAYS_PER_MONTH:>10.2f}")
    # Over the whole window, not a sum of rows: while tagging is new, the unlabelled and
    # tagged rows each project the same workload over their own era. Live is the exception:
    # nothing logged its spend before its first line, so it adds its own row's rate.
    total = sum(c / (seen if kind == "live" else days)
                for kind, (_, c, seen) in per.items()) * DAYS_PER_MONTH
    print(f"{'total':<14}{days:>6.1f}{'':>23}{total:>10.2f}")
    if unpriced:
        print(f"\nsome calls unpriced, so short of the total: {', '.join(sorted(unpriced))} (a "
              "compatible endpoint logs $0 unless TMUXRC_IN_PER_M and TMUXRC_OUT_PER_M are set, or "
              "when it reports no usage)")
    if a.like:
        if a.like not in per:
            ap.error(f"no {a.like!r} calls in the window; kinds: {', '.join(sorted(per))}")
        if a.like in unpriced:
            ap.error(f"{a.like!r} has unpriced calls in the window: its cost per call is short")
        n, c, _ = per[a.like]
        print(f"\nnew feature at {a.calls_per_day:g} calls/day, priced like {a.like}: "
              f"${c / n * a.calls_per_day * DAYS_PER_MONTH:.2f}/month")


if __name__ == "__main__":
    main()
