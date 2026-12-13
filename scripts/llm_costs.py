"""What each LLM feature costs a month at this machine's own usage, from the daemon's
metrics log (openbus/llm.py, one line per call, tagged with its `kind`).

    make llm-costs                                  # every kind, last 14 days
    make llm-costs ARGS="--like summary --calls-per-day 300"   # a new feature, priced
                                                    # at a similar one's cost per call

A PR that adds or changes an LLM call quotes this in its body (AGENTS.md). The figures
are the user's own spend, so they never go in a committed file.
"""
from __future__ import annotations

import argparse
import json
import time
from collections import defaultdict
from pathlib import Path

from openbus.llm import METRICS_LOG

DAYS_PER_MONTH = 30


def costs(lines, days: float, now: float) -> tuple[float, dict[str, tuple[int, float]]]:
    """(days the window really covers, {kind: (calls, cost)}) over the last `days`. A log
    younger than the window covers only its own age, so its rates are not diluted."""
    since, first, per = now - days * 86400, now, defaultdict(lambda: [0, 0.0])
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or "ts" not in r:
            continue
        first = min(first, r["ts"])  # the log's age, from every line: a quiet one isn't young
        if r["ts"] < since or "cost" not in r:
            continue
        k = per[r.get("kind") or "unlabelled"]  # lines from before calls carried a kind
        k[0] += 1
        k[1] += r["cost"]
    return max(now - max(first, since), 3600) / 86400, {k: (n, c) for k, (n, c) in per.items()}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--log", default=METRICS_LOG)
    ap.add_argument("--days", type=float, default=14)
    ap.add_argument("--like", help="price a new feature at this kind's cost per call")
    ap.add_argument("--calls-per-day", type=float, help="the new feature's expected rate")
    a = ap.parse_args(argv)
    if bool(a.like) != (a.calls_per_day is not None):
        ap.error("--like and --calls-per-day go together")
    path = Path(a.log)
    lines = path.read_text(errors="replace").splitlines() if path.exists() else []
    span, per = costs(lines, a.days, time.time())
    print(f"{path}: last {span:.1f} days\n")
    print(f"{'kind':<14}{'calls/day':>11}{'$/1k calls':>12}{'$/month':>10}")
    total = 0.0
    for kind, (n, c) in sorted(per.items(), key=lambda kv: -kv[1][1]):
        month = c / span * DAYS_PER_MONTH
        total += month
        print(f"{kind:<14}{n / span:>11.0f}{c / n * 1000:>12.3f}{month:>10.2f}")
    print(f"{'total':<14}{'':>23}{total:>10.2f}")
    if a.like:
        if a.like not in per:
            ap.error(f"no {a.like!r} calls in the window; kinds: {', '.join(sorted(per))}")
        n, c = per[a.like]
        print(f"\nnew feature at {a.calls_per_day:g} calls/day, priced like {a.like}: "
              f"${c / n * a.calls_per_day * DAYS_PER_MONTH:.2f}/month")


if __name__ == "__main__":
    main()
