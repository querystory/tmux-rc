"""A fictional tmux fleet for screenshots: README images, docs, and before/after diffs.

Everything here is invented — example-org, its sessions, every summary and URL — so a
screenshot taken against it can be published as-is. tests/test_demo_fleet.py keeps it that
way by failing on anything that looks like a real path, account, or credential.

Time is frozen at NOW: every timestamp is an offset from it, and the screenshot browser's
clock is pinned to the same instant, so "3m ago" and the chart's x-axis never drift.
History is generated from a seed, not stored, so it costs a few lines instead of megabytes.
"""
from __future__ import annotations

import io
import json
import math
import os
import random
import sqlite3
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace

from PIL import Image, ImageDraw

from openbus.history import COVERAGE, History

NOW = datetime(2026, 6, 16, 15, 30, tzinfo=UTC).timestamp()  # a Tuesday afternoon
HISTORY_DAYS = 37
GOAL = 12  # the shared "running agents" goal line
ORG = "github.com/example-org"
SESSIONS = ["shop-api", "ci", "research", "docs", "ops", "infra", "marketing", "misc"]

# session index | tool | run / need / idle | title | age | u = finished recently, or the
# question when need | the activity line, or the reply options when need.
ROWS = """\
0|claude|idle|release notes agent|2m||Waiting for the preview build after updating review docs.
0|codex|run|migration planner|now||Mapping table dependencies before proposing an order.
0|opencode|run|schema reviewer|now||Checking the new column constraints against live data.
0|claude|run|api contract diff|now||Drafting the v3 migration note for the two changed endpoints.
0|claude|need|preview deploy|6m|Preview is up. Open it, then check it before I merge: ! make test|
0|shell|idle|zsh ~/src/shop-api|41m||git status: clean, on main.
0|codex|idle|seed data refresh|5h||Refreshed 12 fixtures. Tests green.
1|claude|idle|flaky test hunter|4m|u|Quarantined 2 flaky e2e specs. Issue filed for each.
1|claude|run|e2e triage|now||Re-running checkout.spec with tracing on.
1|codex|idle|lint autofix|12m|u|Fixed 38 warnings across 9 files. Ready to commit.
1|shell|idle|build cache warmer|1h||Cache warm: 214 layers, 3.1 GB.
1|shell|idle|zsh ~/src/ci|3h||make test passed in 2m 41s.
2|claude|run|eval harness|now||Scoring 120 samples against the candidate prompt.
2|codex|run|prompt A/B sweep|now||Variant C leads by 4 points after 60 of 200 runs.
2|opencode|idle|dataset dedupe|25m|u|Removed 1,204 near-duplicates. Report written.
2|shell|idle|notebook scratch|6h||Kernel idle.
2|claude|idle|paper notes|1d||Summarised sections 3 and 4.
2|codex|idle|tokenizer bench|8d||Bench done: 1.8x faster on long inputs.
3|omp|run|release notes drafter|now||Grouping merged PRs since v0.14 by area.
3|claude|idle|screenshot refresher|8m|u|Regenerated 22 screenshots for the light theme.
3|omp|idle|changelog bot|1h||Opened a draft entry for 0.15.
3|opencode|idle|api reference regen|3h||Reference rebuilt, no broken links.
3|shell|idle|zsh ~/src/docs|1d||Idle at the prompt.
4|antigravity|idle|alert tuning|11m||Raised the build-02 disk alert to 90%. Paging is quiet.
4|codex|run|cost report|now||Pulling last month's billing export.
4|opencode|idle|log triage|3h||No new errors since the last check.
4|claude|idle|pager rota sync|4h||Rota synced through next Friday.
4|shell|idle|zsh ~/ops|2h||Idle at the prompt.
4|shell|idle|backup verify|9d||All 6 snapshots restored and checked.
5|claude|run|terraform plan review|now||Reading a 41-resource plan; 2 replacements so far.
5|codex|idle|node pool resize|34m||Resized pool-b to 6 nodes.
5|shell|idle|zsh ~/infra|52m||Idle at the prompt.
5|claude|idle|dns cleanup|6h||Removed 9 stale records.
5|claude|idle|k8s upgrade notes|1d||Drafted the 1.31 upgrade checklist.
5|opencode|idle|cert rotation|5d||Certificates valid until March.
6|claude|idle|pricing page copy|7m|u|Draft saved with three headline options.
6|claude|idle|launch email|3h||Final copy sent for review.
6|gemini|idle|competitor scan|6d||Compared five pricing pages.
6|shell|idle|zsh ~/marketing|11d||Idle at the prompt.
7|codex|run|dependency audit|now||Checking 3 major upgrades against the changelogs.
7|claude|run|sidebar toggle|now||Wiring the group-by toggle into the sidebar.
7|shell|idle|zsh ~/src|41m||Idle at the prompt.
7|claude|idle|rss digest|5h||Summarised 12 new posts.
7|opencode|idle|invoice parser|4d||Parsed 31 invoices, 2 flagged.
7|shell|idle|dotfiles sync|16d||Synced with origin.
7|claude|idle|disk cleanup|6m||Pruned images older than 14 days. Freed 38 GB.
7|claude|run|webhook timeouts|now||Moving stock reservation into a background job.
0|claude|need|refunds|1m|PRs #413 and #414 are green and reviewed. Merge?|Merge both,Just #413
5|claude|idle|prod deploy|2m||Production is on v0.15.2. Health checks green.
"""

# Where each pane works, one per ROWS line: repository/directory@worktree (the main
# checkout when no @), or a plain folder outside any repository. The Fleet graph's Repo and
# Worktree lenses group by these; the worktree scan finds them (worktrees()).
WHERE = """shop-api/docs shop-api/db shop-api/db shop-api@money-v3 shop-api@preview shop-api
shop-api/fixtures shop-web/e2e shop-web/e2e@checkout-flake shop-web/src ci-runner ci-runner
evals/harness evals/prompts@ab-sweep evals/data evals/notebooks /work/papers tokenizer docs-site
docs-site/static/img docs-site/changelog docs-site/reference docs-site ops-scripts/alerts
ops-scripts/billing ops-scripts/logs ops-scripts ops-scripts ops-scripts/backup
infra/terraform@plan-review infra/k8s infra infra/dns infra/k8s infra/certs site-copy/pricing
site-copy/email /work/marketing /work/marketing shop-web@deps-audit dashboard-ui/src@sidebar-toggle
/work /work/notes invoice-tools dotfiles /work shop-api@webhooks shop-api@refunds infra""".split()  # noqa: SIM905 - a table reads better than 49 quoted strings

# The website's Fleet graph shot (TMUXRC_DEMO_GRAPH=1, scripts/screenshots.mjs): one more
# session, tmux-rc at work on itself, which that shot zooms into. Its own demo server, so
# every other shot keeps the fleet above. Invented work, like the rest.
if os.environ.get("TMUXRC_DEMO_GRAPH") == "1":
    SESSIONS.append("tmux-rc")
    ROWS += """\
8|claude|need|graph zoom controls|9m|Zoom now eases toward the cursor. Merge it?|Merge,Keep testing
8|claude|run|docs screenshot refresh|now||Re-shooting the website set against the demo fleet.
8|codex|run|parser eval sweep|now||Scoring 40 synthetic captures against the new prompt.
8|claude|run|push retry backoff|now||Adding jittered retries when a push endpoint times out.
8|opencode|idle|restore smoke test|14m|u|Restored 3 sessions on a scratch tmux server. All resumed.
8|omp|idle|changelog draft|38m||Drafted the changelog from this week's merged work.
"""
    WHERE += ["tmux-rc/web@graph-zoom", "tmux-rc/docs-site@shots", "tmux-rc/evals@parser-eval",
              "tmux-rc/openbus@push-retry", "tmux-rc@restore-smoke", "tmux-rc"]


def _where(i: int) -> tuple[str, str | None, str | None]:
    """(cwd, the worktree's path, its branch) of pane %i; no worktree outside a repository.
    A pane past ROWS (the sign-in window) sits in /work."""
    spot = WHERE[i - 1] if i <= len(WHERE) else "/work"
    if spot.startswith("/"):
        return spot, None, None
    spot, _, branch = spot.partition("@")
    repo, _, sub = spot.partition("/")
    root = f"/work/{repo}" + (f"/.worktrees/{branch}" if branch else "")
    return "/".join(filter(None, [root, sub])), root, branch or "main"


def worktrees() -> list[dict]:
    """The worktrees the panes sit in, as the scan lists them (openbus/worktrees.py)."""
    rows = {}
    for i in range(1, len(WHERE) + 1):
        _, root, branch = _where(i)
        if root:
            repo = root.split("/")[2]
            rows[root] = {"key": f"/work/{repo}/.git", "repo": repo, "path": root,
                          "branch": branch}
    return list(rows.values())


MODELS = {"claude": ("Opus 5", "Sonnet 5"), "codex": ("GPT-6.1",), "gemini": ("Gemini 3.5 Pro",),
          "opencode": ("Claude Sonnet 5", "GPT-6.1"), "omp": ("GPT-6.1", "Claude Opus 5")}


# Plan limits, one Claude and one weekly-only Codex account, as a typical day reads: a
# light 5h window behind its even pace, a 7d window on pace to end in the 90s (amber), a
# per-model weekly limit, and Codex on pace to run out before its reset (red), with no 5h
# window at all. provider | config dir | the sessions whose panes draw on it | per window:
# name, seconds, share of it gone at NOW, % used at NOW.
PLANS = [
    ("claude", "~/.claude", SESSIONS, [("5h", 5 * 3600, 1 - 160 / 300, 16),
                                       ("7d", 7 * 86400, 1 - 7.5 / 168, 89),
                                       ("7d Fable", 7 * 86400, 1 - 7.5 / 168, 52)]),
    ("codex", "~/.codex", SESSIONS, [("7d", 7 * 86400, 1 - 127 / 168, 40)]),
]
# The Antigravity login the "alert tuning" pane runs on, keyed by its settings dir (no email):
# two model families, each its own quota, as google_quota stores them.
AGY = ("antigravity", "~/.gemini/antigravity-cli", ["ops"],
       [("5h Gemini", 5 * 3600, 1 - 70 / 300, 100), ("7d Gemini", 7 * 86400, 1 - 50 / 168, 46),
        ("5h Claude & GPT", 5 * 3600, 1 - 140 / 300, 31),
        ("7d Claude & GPT", 7 * 86400, 1 - 50 / 168, 18)])
# The two-account state (TMUXRC_DEMO_ACCOUNTS=2): a personal Claude plan beside the work
# one, its default in two sessions. Named by label, as accounts.profiles() names them.
PERSONAL = ("claude", "~/.claude-personal", ["research", "docs"],
            [("5h", 5 * 3600, 1 - 185 / 300, 34), ("7d", 7 * 86400, 1 - 74 / 168, 22),
             ("7d Fable", 7 * 86400, 1 - 74 / 168, 9)])
# Where past windows ended, cycled per meter; past 100 is a window that hit its limit before
# the reset (the curve stops at 100%). USAGE_DAYS of them, so the usage view's 30d range is
# full: weekly windows back to back, 5h ones through the working day (a 5h window opens at
# the first prompt after a reset), one a weekend day, and lighter.
PAST_PEAKS = (74, 118, 61, 92, 38, 104, 55, 83, 27, 66, 47)
USAGE_DAYS = 45
FIVE_HOUR_STARTS = (7.5, 13, 18.5)  # o'clock, UTC
PROFILES = {"~/.claude": ("Work", "Example Org", "Team", 0),
            "~/.claude-personal": ("Personal", "Sam Rivera", "Max", 1),
            "~/.codex": ("Codex", "", "", 2), AGY[1]: ("Antigravity", "", "", 3)}

ANIMATED = {"~/.claude-personal", "~/.codex"}  # until the demo's Turn off is tapped


# The add-account flow's new account (its sign-in window is sign_in_pane()).
SIGNED_IN_AFTER = 6  # seconds from opening the sign-in window to the stub "signing in"
DEMO_ACCOUNT = {"dir": "~/.claude-demo", "tilde": "~/.claude-demo", "provider": "claude",
                "name": "Demo", "label": "Demo", "who": "Demo Studio", "plan": "Pro", "color": 3,
                "default": False, "panes": ["%90"]}


def plans(two: bool = False) -> list[tuple]:
    if not two:
        return PLANS
    work = [s for s in SESSIONS if s not in PERSONAL[2]]
    return [PERSONAL, (*PLANS[0][:2], work, PLANS[0][3]), PLANS[1]]


def accounts(two: bool = False, signing_in: float | None = None) -> dict:
    """GET /api/accounts as accounts.report() answers it for this fleet; with
    `signing_in` (seconds since the add flow opened its sign-in window), Demo too, signed in
    after SIGNED_IN_AFTER."""
    panes = fleet()
    profiles = [{"dir": d, "tilde": d, "provider": tool, "name": PROFILES[d][0],
                 "label": PROFILES[d][0] if two else None, "who": PROFILES[d][1],
                 "plan": PROFILES[d][2], "color": PROFILES[d][3], "signed_in": True,
                 "default": d != PERSONAL[1], **({"credits_off": True} if tool == AGY[0] else {}),
                 **({"animated": True} if d in ANIMATED else {}),
                 "panes": [p["pane_id"] for p in panes if p["tool"] == tool and p["session"] in ss]}
                for tool, d, ss, _ in [*plans(two), AGY]]
    # Personal's sessions set it in their tmux environment; the rest set nothing.
    sessions = {s: {"claude": PERSONAL[1] if s in PERSONAL[2] else None, "codex": None}
                for s in SESSIONS} if two else {}
    if signing_in is not None:
        profiles.append({**DEMO_ACCOUNT, "signed_in": signing_in >= SIGNED_IN_AFTER})
    return {"profiles": profiles, "sessions": sessions}


STALE = {"claude": 360}  # a failed last read: the meter shows the reading from 6m before


# SGR helpers for the captures: the live view renders these as colored spans.
def sgr(code: str, text: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m"


def b(t): return sgr("1", t)
def dim(t): return sgr("2", t)
def red(t): return sgr("31", t)
def grn(t): return sgr("32", t)
def yel(t): return sgr("33", t)
def blu(t): return sgr("34", t)
def mag(t): return sgr("35", t)
def cyn(t): return sgr("36", t)


RULE = dim("─" * 78)

# Hand-made terminal screens for the panes the screenshots open; the rest get a plain one.
CAPTURES = {
    # The add-account shots' sign-in window: a stub of the provider's own sign-in, never a
    # real login screen (scripts/screenshots.mjs, demo_server's sign-in state).
    "sign in: Demo": "\n".join([
        dim("$ CLAUDE_CONFIG_DIR=~/.claude-demo claude"), "",
        f"{mag('*')} {b('Welcome to Claude Code')} {dim('(demo stub)')}", "",
        "Not signed in on ~/.claude-demo.", "", "> /login", "  Select login method:",
        grn("  > 1. Claude account with subscription"), "    2. Anthropic Console account", "",
        dim("  Opening the browser to sign in...")]),
    # Tall enough to fill a wide screen's terminal: the run that found the flake, then the fix.
    "e2e triage": "\n".join([
        f"{grn('●')} {b('Read')}(tests/e2e/checkout.spec.ts)",
        f"  ⎿  Read {b('142')} lines",
        "",
        f'{grn('●')} {b('Search')}(pattern: "networkidle", path: "tests/e2e")',
        f"  ⎿  Found {b('6')} matches across {b('4')} files",
        "",
        f"{grn('●')} {b('Bash')}(npx playwright test checkout.spec.ts --repeat-each 20)",
        "  ⎿  Running 40 tests using 4 workers",
        f"     {grn('✓')} checkout › pays with a saved card {dim('(3.6s)')}",
        f"     {red('✘')} checkout › applies a coupon before payment {dim('(30.0s)')}",
        f'       {red('TimeoutError')}: frame "payment" not attached after 30000ms',
        f"     {grn('✓')} checkout › applies a coupon before payment {dim('(4.3s)')}",
        f"     {yel('… +34 lines')} {dim('(ctrl+o to expand)')}",
        f"     {grn('37 passed')}, {red('3 failed')} {dim('(2m 41s)')}",
        "",
        f"{b('●')} Three of 40 runs failed, all on the coupon test, each time the iframe attached",
        "  after the network went idle. Capturing a trace of a failing run.",
        "",
        f"{grn('●')} {b('Update')}(tests/e2e/checkout.spec.ts)",
        f"  ⎿  {dim('41')} {red('-   await page.waitForLoadState("networkidle");')}",
        f"     {dim('41')} {grn('+   const payment = page.frameLocator("#payment-frame");')}",
        f"     {dim('42')} {grn('+   await payment.locator("[name=card]").waitFor();')}",
        f'     {dim('43')}     await page.getByRole("button", {{ name: "Pay" }}).click();',
        "",
        f"{b('●')} The checkout flake reproduces only when the payment iframe loads after the",
        "  coupon request, so I added tracing and am re-running the spec 20 times.",
        "",
        f"{grn('●')} {b('Bash')}(npx playwright test checkout.spec.ts --repeat-each 20 --trace on)",
        f"  ⎿  {grn('✓')} checkout › applies a coupon before payment {dim('(4.1s)')}",
        f"     {grn('✓')} checkout › pays with a saved card {dim('(3.8s)')}",
        f"     {red('✘')} checkout › applies a coupon before payment {dim('(retry #1, 6.0s)')}",
        f"     {yel('… +37 lines')} {dim('(ctrl+o to expand)')}",
        "",
        f"{grn('●')} {b('Update')}(tests/e2e/checkout.spec.ts)",
        (f"  ⎿  Updated tests/e2e/checkout.spec.ts with {grn('6 additions')} and "
         f"{red('2 removals')}"),
        "",
        f"{yel('✻')} Tracing… {dim('(4m 12s · ↓ 18.4k tokens · esc to interrupt)')}",
        "",
        f"  {b('☒')} {dim('Reproduce the flake locally')}",
        f"  {b('☒')} {dim('Capture a trace of a failing run')}",
        "  ☐ Wait for the iframe instead of the network idle event",
        "  ☐ Open a PR with the fix",
        "", RULE, "❯ ", RULE,
        f"{cyn('~/src/shop-web')} on {mag('fix/checkout-flake')} | {blu('Opus 5')}",
        f"{dim('session:')} {grn('+64')}/{red('-12')} lines · {yel('41% ctx')} · {yel('$3.12')}",
        f"{dim('-- INSERT --')} {mag('⏵⏵ accept edits on')} {dim('(shift+tab to cycle)')}",
        f"{grn('●')} main",
        f"  {yel('◯')} Diff passing and failing traces {dim('· 2m · ↓ 9.1k tokens')}",
        f"  {grn('✓')} Search for other networkidle waits {dim('· 1m · ↓ 4.0k tokens')}",
    ]),
    "preview deploy": "\n".join([
        f"{b('●')} Preview is up at https://{ORG}/shop-api/deployments/preview",
        "  Open it, then check it before I merge:",
        "", f"  {blu('! make test')}", "",
        '  Or say "ship it" and I\'ll merge it behind CI.', "",
        f"{dim('✻ Worked for 41s · done 2:14 PM')}", "", RULE, "❯ ", RULE,
        f"{cyn('~/src/shop-api')} on {mag('feat/preview')} | {blu('Opus 5')}",
        f"{mag('⏵⏵ auto mode on')} {dim('(shift+tab to cycle)')}",
    ]),
    "backup verify": "\n".join([
        f"{grn('dev@ops')}$ sudo ./verify-snapshots.sh", "[sudo] password for dev: "]),
}

# Extra card fields for the panes the screenshots open, so every section has something.
DETAIL = {
    # A sudo prompt: its tty stopped echoing, so the composer is a password field.
    "backup verify": {"secret": True, "headline": "sudo is asking for a password.",
                      "status_line": "sudo is asking for a password."},
    "e2e triage": {
        "model": "Opus 5", "context_pct": 41, "cost": "$3.12", "mode": "accept edits",
        "input_below": 7,
        "session_summary": "The checkout flake reproduces only when the payment iframe loads "
                        "after the coupon request. A traced 20x rerun is in progress; next is "
                        "waiting on the iframe instead of network idle, then a PR.",
        "working": {"verb": "Tracing", "elapsed": "4m 12s", "tokens": "18.4k"},
        "status_entries": ["fix/checkout-flake", "+64 / -12"],
        "tasks": [{"text": "Reproduce the flake locally", "done": True},
               {"text": "Capture a trace of a failing run", "done": True},
               {"text": "Wait for the iframe instead of the network idle event", "done": False},
               {"text": "Open a PR with the fix", "done": False}],
        "subagents": [{"label": "Diff passing and failing traces", "state": "running",
                    "elapsed": "2m", "tokens": "9.1k"},
                   {"label": "Search for other networkidle waits", "state": "done",
                    "elapsed": "1m", "tokens": "4.0k"}],
        "agents": 1,
        "prs": [{"repo": "example-org/shop-web", "number": 412,
              "title": "Stabilize checkout.spec under slow iframes", "state": "OPEN"}],
        "links": [{"href": f"https://{ORG}/shop-web/actions/runs/1029384756", "text": "CI run"}]},
    # Idle at its own prompt while its background agents work: the graph shows it as waiting.
    "release notes agent": {
        "agents": 1,
        "subagents": [{"label": "general-purpose", "state": "running", "elapsed": "6m",
                       "tokens": "41.2k"},
                      {"label": "Explore", "state": "waiting", "elapsed": "3m", "tokens": "8.8k"}]},
    "api contract diff": {
        "model": "Sonnet 5", "context_pct": 39, "cost": "$0.84", "agents": 2,
        "subagents": [{"label": "List clients of the two changed endpoints", "state": "running",
                    "elapsed": "1m", "tokens": "7.4k"},
                   {"label": "Draft the v3 migration note", "state": "running", "elapsed": "40s",
                    "tokens": "3.1k"}],
        "session_summary": "Moving money fields to a structured type changed two public "
                        "endpoints. Both break existing clients, so they move to a v3 API.",
        "prs": [{"repo": "example-org/shop-api", "number": 409,
              "title": "Structured money type for order totals", "draft": True, "state": "OPEN"}]},
    # The tmux-rc session (TMUXRC_DEMO_GRAPH=1): what the zoomed Fleet graph labels.
    "graph zoom controls": {"model": "Opus 5", "context_pct": 52, "cost": "$1.12"},
    "docs screenshot refresh": {
        "model": "Opus 5", "context_pct": 63, "cost": "$2.41", "agents": 1,
        "working": {"verb": "Shooting", "elapsed": "2m 31s", "tokens": "14.2k"},
        "subagents": [{"label": "Diff shots vs main", "state": "running", "elapsed": "3m 05s",
                       "tokens": "6.8k"}]},
    "parser eval sweep": {
        "model": "GPT-6.1", "context_pct": 34, "cost": "$0.96", "agents": 2,
        "working": {"verb": "Scoring", "elapsed": "12m", "tokens": "22.7k"},
        "subagents": [{"label": "Running the test suite", "state": "running",
                       "elapsed": "29m 10s", "tokens": "12.6k"},
                      {"label": "Score hard captures", "state": "running", "elapsed": "6m 40s",
                       "tokens": "9.3k"}]},
    "push retry backoff": {
        "model": "Sonnet 5", "context_pct": 27, "cost": "$1.37", "agents": 1,
        "working": {"verb": "Editing", "elapsed": "48s", "tokens": "3.9k"},
        "subagents": [{"label": "Find push call sites", "state": "running", "elapsed": "1m 20s",
                       "tokens": "4.4k"}]},
    "restore smoke test": {"model": "Claude Sonnet 5", "context_pct": 22, "cost": "$0.58"},
    "changelog draft": {"model": "GPT-6.1", "context_pct": 18, "cost": "$0.33"},
    "refunds": {
        "headline": "Refund PRs ready to merge", "status_line": "Refund PRs ready to merge",
        "model": "Opus 5", "context_pct": 47, "cost": "$1.96",
        "session_summary": "Both PRs passed CI and have an approving review. #414 builds on "
                           "#413, so merging both ships partial refunds end to end.",
        "prs": [{"repo": "example-org/shop-api", "number": 413,
                 "title": "Partial refunds in the payments service", "state": "OPEN"},
                {"repo": "example-org/shop-api", "number": 414,
                 "title": "Refund button on the order page", "state": "OPEN"}]},
    # A finished turn in auto mode that hands the user a command: classify()'s offers, and
    # the question its _final_ask leaves (no reply options, since the command is the answer).
    "preview deploy": {"offers": ["! make test", "ship it"], "input_below": 3,
                       "headline": "Preview deployed; the checks are yours to run.",
                       # A link the question names: its card leads with it (and Copy link).
                       "question": {"prompt": "Open it, then check it before I merge:",
                                    "options": [], "answer_style": "text",
                                    "link": f"https://{ORG}/shop-api/deployments/preview"},
                       "links": [{"href": f"https://{ORG}/shop-api/deployments/preview",
                                  "text": "Preview link"}]},
    # A finished turn whose reply holds code blocks: classify()'s copyables, each with Copy.
    "lint autofix": {"copyables": [
        {"label": "Commit", "text": 'git commit -am "Lint: fix 38 warnings across 9 files"'},
        {"label": "Push", "text": "git push -u origin lint-autofix"}]},
    # An agy pane on its personal login, its 5h Gemini pool spent and its credits off (AGY):
    # the card names why and offers the gcloud launcher (demo_server's ADC_LAUNCHER).
    "alert tuning": {"activity": "quota_blocked", "resets": "4:10pm",
                     "headline": "Quota exhausted for the Gemini models; resets at 4:10pm",
                     "status_line": "Paused mid-way through tuning the disk alerts"},
    "cost report": {"activity": "compacting", "headline": "Compacting the conversation",
                        "status_line": "Compacting the conversation", "context_pct": 94},
    "terraform plan review": {
        "activity": "waiting", "waiting_on": "external", "model": "Opus 5", "context_pct": 58,
        "cost": "$2.05",
        "mode": "plan mode", "agents": 3,
        "subagents": [{"label": "Check replacements for data loss", "state": "running",
                    "elapsed": "3m", "tokens": "21.7k"},
                   {"label": "Cross-check IAM changes", "state": "running", "elapsed": "2m",
                    "tokens": "12.3k"},
                   {"label": "Summarize the 33 in-place changes", "state": "running",
                    "elapsed": "48s", "tokens": "6.2k"},
                   {"label": "Wait for the plan's CI check", "state": "waiting", "elapsed": "5m"}],
        "tables": [{"title": "Plan summary", "headers": ["Action", "Count"],
                 "rows": [["add", "6"], ["change", "33"], ["replace", "2"], ["destroy", "0"]]}]},
}

# Activity feeds for the panes the screenshots open: (minutes before NOW, text).
EVENTS = {
    "e2e triage": [(48, "Started on the checkout.spec flake"),
                   (35, "Reproduced it 3 times in 20 local runs"),
                   (22, "Traced a failing run: the iframe loads after the coupon call"),
                   (12, "Swapped the networkidle wait for an iframe locator"),
                   (4, "Started a traced 20x rerun")],
    "api contract diff": [(30, "Generated the OpenAPI spec for the money type"),
                          (9, "Diffed it against the published v2 contract"),
                          (3, "Started on the v3 migration note")],
}

_UNITS = {"m": 60, "h": 3600, "d": 86400}
# Stale sessions (openbus/stale.py): idle Claude panes nobody has used for days, days idle and
# MB held each; one already stopped; and the memory reading the dashboard warns on.
STALE_PANES = {"paper notes": (9, 412), "k8s upgrade notes": (12, 338), "rss digest": (8, 296),
               "dns cleanup": (10, 367), "launch email": (15, 321)}
# The model's verdict on each (stale.verdict), and the PRs each worked on with their states.
VERDICTS = {
    "k8s upgrade notes": ({"verdict": "done", "reason": "Checklist merged; you said thanks",
                           "about": "A checklist for moving staging to Kubernetes 1.31.",
                           "ask": "Put the checklist in the docs and open a PR.",
                           "answer": "Opened the PR with the checklist; it was merged."},
                          [{"repo": "example-org/infra", "number": 212, "state": "MERGED",
                            "title": "Kubernetes 1.31 upgrade checklist"}]),
    "rss digest": ({"verdict": "unclear", "reason": "Ended on a summary; nothing asked",
                    "about": "A weekly digest of the feeds the user follows.",
                    "ask": "What is new this week?",
                    "answer": "Listed twelve new posts and picked three worth reading."}, []),
    "paper notes": ({"verdict": "loose", "reason": "Offered to summarise section 5; no reply",
                     "about": "Notes on a paper about queueing in web services.",
                     "ask": "Summarise sections 3 and 4.",
                     "answer": "Summarised both and offered to do section 5 next."}, []),
    "dns cleanup": ({"verdict": "done", "reason": "Records removed; PR merged",
                     "about": "Removing DNS records that pointed at retired hosts.",
                     "ask": "Remove the ones nothing resolves any more.",
                     "answer": "Removed 9 records; the change was merged."},
                    [{"repo": "example-org/infra", "number": 207, "state": "MERGED",
                      "title": "Remove 9 stale DNS records"}]),
    "launch email": ({"verdict": "done", "reason": "Copy sent; you said it went out",
                      "about": "The announcement email for the 0.15 launch.",
                      "ask": "Send the final copy for review.",
                      "answer": "Sent. You replied that it went out on Tuesday."}, []),
}
STOPPED = [{"session_id": "5e1f0c2a-7b3d-4c8e-9a6f-2d4b8e1c7a90", "cwd": "/work/notes",
            "title": "reading list", "stopped_at": NOW - 2 * 3600, "rss": 287_000_000,
            "headline": "Saved reading-list.md with 14 articles in 4 groups.", "prs": [],
            "verdict": {"verdict": "done", "reason": "List saved; nothing open",
                        "about": "Sorting a backlog of saved articles into a reading list."}}]
# The Old sessions reader's turns (stale.read): the stopped one's, a stale pane's its verdict's.
STOPPED_TURNS = [
    ("user", "Group these by topic and drop the duplicates."),
    ("assistant", ("> Read saved/articles.md\n\nFound 3 duplicates. Grouped the other 14 "
                   "by topic:\n\n- **Databases**: 5\n- **Queues**: 4\n"
                   "- **Testing** and **writing**: 5")),
    ("user", "Put it in a file I can keep."),
    ("assistant", "> Write reading-list.md\n\nSaved `reading-list.md`, one heading per group."),
    ("user", "Good, that's all for now."),
    ("assistant", "Done. The list is in reading-list.md whenever you want it."),
    ("user", "Thanks."),
]


# The Pull requests page (openbus/pull_requests.py): number, repository, title, state and why,
# hours waited, the pane it comes from (None: its session has closed), and lines by kind.
PULLS = [
    (398, "shop-api", "Ask for a reason when an order is cancelled", "call",
     "mara reviewed an earlier version", 26, "%8", {"code": [41, 6], "tests": [38, 0]}),
    (388, "infra", "Keep a week of database snapshots", "ready",
     "reviewed and clean, no approval needed", 52, "%30", {"code": [14, 3]}),
    (412, "shop-web", "Checkout on one page", "ready", "reviewed and clean, no approval needed",
     31, "%9", {"code": [188, 310], "tests": [74, 20], "docs": [12, 0]}),
    (413, "shop-api", "Partial refunds in the payments service", "ready", "approved by mara",
     20, "%48", {"code": [64, 12], "tests": [90, 0]}),
    (81, "docs", "Explain the refund states", "ready", "reviewed and clean, no approval needed",
     9, "%20", {"docs": [64, 10]}),
    (377, "shop-web", "Drop the old search box", "ready", "approved by mara", 6, "%36",
     {"code": [6, 241], "tests": [0, 88]}),
    (401, "shop-web", "Remember the shipping address", "ready",
     "reviewed and clean, no approval needed", 30, None, {"code": [58, 4]}),
    (409, "shop-api", "Move stock reservation to a background job", "fix",
     "4 unresolved threads", 0.1, "%4", {"code": [126, 48], "tests": [57, 9]}),
    (77, "docs", "Reference pages for the v3 endpoints", "wait",
     "draft: its session is still building it", 0.2, "%21", {"docs": [420, 35]}),
    (414, "shop-api", "Refund button on the order page", "ready", "approved by mara", 4, "%48",
     {"code": [22, 3], "tests": [18, 0]}),
    (411, "shop-api", "Stop the stock count going below zero", "notlive",
     "ready, but its latest commit is not in the running copy", 7, "%47",
     {"code": [18, 5], "tests": [44, 0]}),
]

# What each says the user will notice, its description's opening sentence (pr_export.summary).
PULL_SUMMARY = {
    398: "Cancelling an order now asks the shopper why, and the reason shows on the order.",
    388: "The database keeps a snapshot a day for a week, so a bad deploy can be rolled back.",
    412: "Checkout is one page instead of four, with the total always in view.",
    413: "Support can refund part of an order, not only all of it.",
    81: "The refund guide explains each state a refund can be in.",
    377: "The old search box is gone; the new one is the only search.",
    401: "A returning shopper's last shipping address is filled in for them.",
    414: "The order page gets a Refund button for orders that can still be refunded."}


# The one the user held, with why: the merge nudge leaves it out of its batch.
PULL_HELD = ("example-org/shop-web", 412, f"{412:040x}", "Split the address step into its own PR")


# What reviews say some of them do, (row, word, reason) as a qs-review's Impact table has them.
QUIET4 = [("Irreversible", "none", "-"), ("LLM", "none", "-"), ("Performance", "none", "-")]
PULL_IMPACT = {
    398: [("Complexity", "same", "-"), *QUIET4],
    388: [("Complexity", "same", "-"),
          ("Irreversible", "yes", "Snapshots older than a week are deleted for good."),
          ("LLM", "none", "-"), ("Performance", "none", "-")],
    412: [("Complexity", "lower", "One page replaces four, and their shared state is gone."),
          ("Irreversible", "none", "-"), ("LLM", "none", "-"),
          ("Performance", "better", "The cart loads once for the whole checkout.")],
    413: [("Complexity", "higher", "A dropped refund is queued and tried again."), *QUIET4,
          ("Accessibility", "worse", "The new refund dialog traps keyboard focus.")]}
# shop-api runs an integration branch: how many hours ago each PR's head came into it (the rest
# of its PRs are not in it), and an earlier head of one. The other repositories run none.
PULL_LIVE, PULL_OLDER = {413: 5, 414: 0.6}, {409: 30}
# The sections of the repository's pull request template each description fills in.
PULL_FIELDS = {413: [["How to test", ("Refund half of a paid demo order, then stop the fake "
                                      "provider: the refund retries and lands once it is back.")]]}
# The files some of them change, with lines added and removed.
PULL_FILES = {
    412: [["src/checkout/CheckoutPage.tsx", 142, 38], ["src/checkout/total.ts", 46, 0],
          ["src/checkout/steps/AddressStep.tsx", 0, 121],
          ["src/checkout/steps/PaymentStep.tsx", 0, 151], ["tests/checkout.spec.ts", 74, 20],
          ["docs/checkout.md", 12, 0]],
    413: [["src/refunds/retry.py", 52, 4], ["src/refunds/provider.py", 12, 8],
          ["tests/test_refund_retry.py", 90, 0]],
    414: [["src/refunds/receipt.py", 22, 3], ["tests/test_receipt.py", 18, 0]]}
PULL_DIFF = """@@ -12,7 +12,14 @@ from .provider import Provider, ProviderTimeout
 MAX_TRIES = 3


-def refund(order, provider):
-    return provider.refund(order.payment_id, order.total)
+def refund(order, provider, queue):
+    \"\"\"Send a refund, and queue it again when the payment provider drops the call.\"\"\"
+    try:
+        return provider.refund(order.payment_id, order.total, idempotency_key=f"refund-{order.id}")
+    except ProviderTimeout:
+        if order.refund_tries < MAX_TRIES:
+            queue.later(refund, order, delay=60 * 2 ** order.refund_tries)
+        raise"""
PULL_TEST_DIFF = """@@ -8,3 +8,5 @@ def test_a_refund_that_fails(provider):
     provider.down()
+    refund(ORDER, provider, queue)
+    assert queue.delays == [60]"""
# What its reviews left outstanding (pull_requests.facts' review): every other one is clean on its
# latest commit. 409's latest round found four things to fix; two commits since, no round has seen
# whether they fixed them, and Copilot missed the last.
def _finding(level, title, text, path, n):
    return {"level": level, "title": title, "text": text, "path": path,
            "url": f"https://{ORG}/shop-api/pull/409#discussion_r{n}"}


PULL_REVIEW = {409: {"threads": 4, "review": {"qs": {"behind": 2, "fix": True, "findings": [
    _finding("P2", "Release the reservation when the job gives up",
             "After the third failed try the job stops, but the units it reserved stay held, so "
             "the shop shows them as sold out until someone frees them by hand.",
             "src/stock/jobs.py", 1),
    _finding("P2", "Keep two jobs from reserving the same last unit",
             "Both jobs read the count before either writes it, so two orders can each get the "
             "last unit.", "src/stock/reserve.py", 2),
    _finding("P2", "Show the order as pending while the job runs",
             "The order page says Confirmed before the job has reserved anything.",
             "src/orders/status.py", 3),
    _finding("P2", "Test a job that runs after its order was cancelled",
             "Nothing covers a cancel arriving first, which is the case the old code got wrong.",
             "tests/test_reserve_job.py", 4),
    _finding("P3", "Name the retry delay", "The 30 is a bare number in two places.",
             "src/stock/jobs.py", 5)]}, "copilot": {"behind": 1}}}}
PULL_CLEAN = {"threads": 0, "review": {"qs": {"behind": 0, "fix": False, "findings": []},
                                       "copilot": None}}
PULL_SHOTS = {412: ["wide-checkout", "mobile-checkout"], 377: ["mobile-search"]}


def pull_requests(states: dict, of: set | None = None) -> dict:
    """What GET /api/prs answers, with the words its `states` have."""
    return {"prs": [{
        "repo": f"example-org/{repo}", "number": n, "title": title, "state": state, "why": why,
        "summary": PULL_SUMMARY.get(n, ""), "url": f"https://{ORG}/{repo}/pull/{n}", "size": size,
        "files": len(PULL_FILES.get(n, size)),
        "areas": ["src", "tests", "docs"][:len(size)], "since": NOW - hours * 3600,
        "group": state if state in ("call", "ready") and pane else "more", "people": ["mara"],
        "pane": pane, "session_id": f"demo-{n}", "listed": n == 81,
        "changed": PULL_FILES.get(n) or [
            [{"code": "src/app.py", "tests": "tests/test_app.py", "docs": "docs/guide.md"}[kind],
             *lines] for kind, lines in size.items()], "at": "demo", "head": f"{n:040x}",
        **PULL_REVIEW.get(n, PULL_CLEAN), "draft": n == 77,
        "reviewers": [*[{"login": "mara", "state": "APPROVED", "older": False}]
                      * (why == "approved by mara"),
                      {"login": "qs-review", "state": "COMMENTED", "older": False},
                      *[{"login": "theo", "state": "REQUESTED", "older": None}] * (n == 398)],
        "flags": ["Workflow changed"] if n == 388 else [],
        "decided": ["Deleted the old step pages outright: nothing else links to them",
                    "Put the total in a sticky footer, as the cart has it"] if n == 412 else [],
        "impact": {"older": False, "lines": [
            {"name": name, "word": word, "why": why.strip("-")}
            for name, word, why in PULL_IMPACT[n]]}
        if n in PULL_IMPACT else None,
        "live": None if repo != "shop-api" else NOW - PULL_LIVE[n] * 3600 if n in PULL_LIVE else 0,
        "older": NOW - PULL_OLDER[n] * 3600 if n in PULL_OLDER else 0,
        "fields": PULL_FIELDS.get(n, []),
        "shots": [[name, ["base", "head", "diff"]] for name in PULL_SHOTS.get(n, ())],
        "moved": len(PULL_SHOTS.get(n, ())) if repo == "shop-web" else None,
    } for n, repo, title, state, why, hours, pane, size in PULLS
        if not of or (f"example-org/{repo}", n) in of], "states": states,
        "read_at": NOW - 240, "complete": True, "failed": ""}


def pull_shot(side: str, name: str, width: int) -> bytes:
    """An invented page before and after, as WebP."""
    size = (390, 700) if name.startswith("mobile") else (900, 560)
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size[0], 56), fill="#24507a" if side == "base" else "#146c43")
    for i in range(7 if side == "base" else 3):
        draw.rectangle((24, 86 + 66 * i, size[0] - 24, 132 + 66 * i),
                       fill="#f3c5c5" if side == "diff" else "#e4e8ee")
    image.thumbnail((width, 2000))
    image.save(out := io.BytesIO(), "WEBP")
    return out.getvalue()


def stale_read(session_id: str, n: int, panes) -> dict:
    """stale.read over the fleet: no transcript is read."""
    pane = next((p for p in panes if (p.get("stale") or {}).get("session_id") == session_id), None)
    v = pane["stale"]["verdict"] if pane else None
    said = [("user", v["ask"]), ("assistant", v["answer"])] if v else STOPPED_TURNS
    return {"turns": said[-n:], "more": len(said) > n}


def pull_diff(path: str) -> dict:
    """The changed lines of a file any of them changes: a test's are its own."""
    lines = PULL_TEST_DIFF if path.startswith("tests/") else PULL_DIFF
    return {"lines": lines.split("\n"), "more": 0}


def pr_lines(prs):
    """What a pane that lists them is told where nothing more is known of them (pr_lines.py)."""
    return {f"https://github.com/{pr['repo']}/pull/{pr['number']}": {
        "at": "demo", "files": PULL_FILES[pr["number"]]}
        for pr in prs if pr["number"] in PULL_FILES}


# Side-by-side runs (openbus/side_by_side.py): one harness on two models, and another one,
# two of them done with their reports in scratch (SCRATCH) and one still at work; and an
# older run, so the view lists them. The website's demo (TMUXRC_DEMO_GRAPH=1) has instead of
# the first one prompt on three agents, each with the prototype it built (showcase_run).
_RUN = "3c9e51d0"
_SHOWCASE = "5d27b9e4"
WEBSITE = os.environ.get("TMUXRC_DEMO_GRAPH") == "1"


def _entry(n: int, icon: str, label: str, model: str | None, ran: str | None, title: str,
           cost: str | None = None, run: str = _RUN, repo: str = "shop-api") -> dict:
    """An entry working in the pane of that title."""
    titles = [line.split("|")[3] for line in ROWS.splitlines()]
    return {"label": label, "icon": icon, "model": model, "ran": ran, "cost": cost,
            "branch": f"side-by-side-{run}-{n}-{icon}",
            "worktree": f"/work/side-by-side/{run}/{repo}-{n}-{icon}",
            "pane": f"%{titles.index(title) + 1}", "birth": None, "started": NOW - 1500}


def side_by_side_runs() -> list[dict]:
    return [{"id": "8a41f2c7", "prompt": "Make every heading in the reference pages linkable.",
             "repo": "/work/docs-site", "base": "52e0b7a913", "from": "main", "uncommitted": 0,
             "created": NOW - 10800, "pick": 0, "entries": [
                 _entry(1, "opencode", "OpenCode", None, "Large 2", "api reference regen", None,
                        "8a41f2c7", "docs-site"),
                 _entry(2, "omp", "omp", None, "Small 2", "changelog bot", None, "8a41f2c7",
                        "docs-site")]},
            showcase_run() if WEBSITE else {
             "id": _RUN, "prompt": ("Importing an empty CSV throws. Make it import zero rows, "
                                    "and add a test."),
             "repo": "/work/shop-api", "base": "7be41c09d2", "from": "main", "uncommitted": 0,
             "created": NOW - 1500, "pick": None, "entries": [
                 _entry(1, "opencode", "OpenCode", "example/large-2", "Large 2", "log triage",
                        "$0.31") | {
                           "name": "Empty CSV import fix",
                           "work": {"seconds": 372, "tokens": 118_400}},
                 _entry(2, "opencode", "OpenCode", "example/small-2", "Small 2",
                        "invoice parser", "$0.04") | {
                           "made": {"csv-edge-cases": 0},
                           "work": {"seconds": 211, "tokens": 64_000}},
                 _entry(3, "codex", "Codex", None, "GPT Example", "dependency audit")]}]


def showcase_run() -> dict:
    """The website's comparison: three agents asked for one prototype, each page in SHOWCASE."""
    def made(n: int, icon: str, label: str, ran: str, title: str, cost: str | None,
             seconds: int, tokens: int) -> dict:
        return _entry(n, icon, label, None, ran, title, cost, _SHOWCASE, "status-page") | {
            "work": {"seconds": seconds, "tokens": tokens}}
    return {"id": _SHOWCASE, "prompt": (
                "Prototype a service map for the status page: every service a node, failing ones "
                "first, and a tap on one shows its last deploy and open alerts. Invented data, "
                "one page."),
            "repo": "/work/status-page", "base": "e19c40b7a2", "from": "main", "uncommitted": 0,
            "created": NOW - 1500, "pick": None, "entries": [
                made(1, "claude", "Claude", "Opus Example", "rss digest", "$1.12", 494, 61_800)
                | {"name": "Service map prototype"},
                made(2, "codex", "Codex", "GPT Example", "tokenizer bench", None, 611, 88_300),
                made(3, "antigravity", "Antigravity", "Gemini Example", "competitor scan", None,
                     342, 47_500)]}


def quick_read() -> dict:
    """What a quick read of the run says: of the CSV run, whose third agent has nothing to read
    yet, or in the website's demo of showcase_run."""
    def finding(kind: str, question: str, point: str, *answers: tuple[str, str] | None) -> dict:
        return {"kind": kind, "question": question, "point": point, "answers": [
            a and {"answer": a[0], "quote": a[1]} for a in answers]}
    if WEBSITE:
        return {"unread": [], "cut": [], "findings": [
            finding("differ", "How does the map show a service's health?",
                    "Each prototype shows health a different way.",
                    ("Node size and colour", "Failing services lead as large nodes"),
                    ("A list, worst first", "Every service a row, worst first"),
                    ("Red dependency edges", "the edge to failing search in red")),
            finding("differ", "Does it show the last deploy?", "Only one shows a deploy.",
                    ("Yes, v4.2.1 at 14:02", "Last deploy v4.2.1, 14:02"),
                    ("No, its last change", "with when each last changed"), None),
            finding("agree", "Is checkout-api failing?", "checkout-api is failing.",
                    ("Yes", "checkout-api Failing for 12m"), ("Yes", "checkout-api Failing 2m ago"),
                    ("Yes", "checkout-api is failing. Everything it calls")),
            finding("some", "What alerts are open on checkout-api?",
                    "checkout-api has alerts open on error rate, p99 and queue depth.",
                    ("Three", "3 open alerts: error rate, p99, queue depth"), None, None)],
            "opinion": {"entry": 0, "why": "It shows the failing services first, beside the "
                                           "selected one's last deploy and alerts."}}
    return {"unread": [2], "cut": [], "findings": [
        finding("differ", "Where are blank lines dropped?", "Blank lines go at different steps.",
                ("Before mapping rows", "now drops blank lines before mapping rows"),
                ("After the split", "Blank rows are filtered out after the split"), None),
        finding("differ", "Is there a new test?", "Only one change comes with a test.",
                ("Yes", "The new test, an empty file has no rows, passes"),
                ("No", "No test was added"), None),
        finding("agree", "What does an empty file import?", "An empty file imports zero rows.",
                ("Zero rows", "so an empty file gives []"),
                ("Zero rows", "so an empty file imports zero rows"), None),
        finding("some", "What does a blank line at the end do?",
                "A blank line at the end no longer adds a row.",
                None, ("Adds no row", "Blank line at the end | 1 extra row | Right"), None)],
        "opinion": {"entry": 0, "why": "It comes with a test that would catch the same bug again."}}


def review(launcher: dict, model: str | None, *, transcripts: bool) -> dict:
    """An agent sent to review them: the fleet's busiest pane stands in for it."""
    return _entry(9, launcher["icon"], launcher["label"], model, None,
                  "e2e triage") | {"transcripts": transcripts}


def side_by_side_facts(n: int) -> dict:
    """What each entry changed: the first is committed, the second is not, the third nothing."""
    return {"commits": int(n == 0), "elsewhere": 0, "uncommitted": int(n == 1), "pushable": True,
            "submodules": False}

# What a PR's Explain answers (openbus/explain.py), whichever PR it is asked of.
EXPLAIN = {
    "what": "A refund the payment provider drops is tried again a few minutes later, so a "
            "customer no longer waits on support to get their money back.",
    "how": ["`refund` now takes a queue and puts a dropped refund back on it.",
            "Each retry waits twice as long as the last, up to three tries.",
            "An idempotency key on each call stops the provider paying out twice.",
            "Tests cover a provider that is down, then up again."],
    "risks": ["A refund that fails three times only raises: nothing tells support."],
    "trimmed": ["poetry.lock"], "at": "demo"}


# The session report (openbus/report.py) on the pane its screenshots open, a closed PR
# replaced by another among its work; every other pane's is a Codex benchmark with no PR.
REPORT = {
    "started": "2026-06-12T09:10:00Z", "stepped_in": 11,
    "left": {"asked": "You asked it to find the end-to-end tests that fail at random, quarantine "
                      "them and fix the worst one.",
             "left": "Two tests were quarantined with an issue each. The fix for the coupon test "
                     "was in review.", "state": "loose"},
    "prs": [{"repo": "example-org/shop-web", "number": 418, "state": "OPEN", "draft": True,
             "title": "Report the ten slowest end-to-end tests"},
            {"repo": "example-org/shop-web", "number": 405, "state": "CLOSED", "draft": False,
             "title": "Retry the coupon test three times",
             "by": {"repo": "example-org/shop-web", "number": 411, "state": "MERGED",
                    "title": "Wait for the coupon frame before typing", "draft": False}},
            {"repo": "example-org/shop-web", "number": 407, "state": "MERGED", "draft": False,
             "title": "Quarantine two flaky end-to-end tests"}]}
NO_PR_REPORT = {
    "started": "2026-06-08T14:00:00Z", "stepped_in": 2, "prs": [],
    "left": {"asked": "You asked it to measure the new tokenizer against the old one on long "
                      "inputs.",
             "left": "The benchmark finished: the new one is 1.8 times faster. Nothing was "
                     "waiting.", "state": "done"}}
MEMORY = {"swap_pct": 82, "pressure": 3.4, "high": True}


def _age(text: str) -> int:
    return 30 if text == "now" else int(text[:-1]) * _UNITS[text[-1]]


def _pane(i: int, line: str, window: int) -> dict:
    s, tool, st, title, age, extra, text = line.split("|")
    since = NOW - _age(age)
    pane = {
        "pane_id": f"%{i}", "birth": None, "session": SESSIONS[int(s)], "window_index": str(window),
        "window_name": title, "label": title, "tmux_label": title, "title": title,
        "tool": tool, "identity_tool": tool,
        "activity": {"run": "running", "need": "waiting"}.get(st, "idle"),
        "headline": text, "status_line": text, "session_summary": text,
        "state_since": since, "updated_at": NOW - 2, "parsed_at": NOW - 2,
        "idle_seconds": int(NOW - since) if st == "idle" else 0,
        "last_activity_at": since if st == "idle" else NOW - 3,
        "snapshot_id": None, "cwd": _where(i)[0],
        "tmux_active": title == "e2e triage", "session_active": window == 0,
        "events": [], "events_seq": len(EVENTS.get(title, [])), "agents": 0,
    }
    if tool in MODELS:
        pane |= {"model": MODELS[tool][i % len(MODELS[tool])], "context_pct": 12 + i * 37 % 70}
    if st == "need":
        pane |= {"headline": extra, "status_line": extra, "session_summary": "",
                 "waiting_on": "user",
                 "question": {"prompt": extra, "options": text.split(",") if text else [],
                              "answer_style": "text"},
                 "asked_prs": DETAIL.get(title, {}).get("prs", [])}  # it asks about each it has
    if title in STALE_PANES:
        days, mb = STALE_PANES[title]
        pane["stale"] = {"since": NOW - days * 86400, "rss": mb * 1_000_000, "cwd": pane["cwd"],
                         "session_id": f"00000000-0000-4000-8000-{i:012d}"}
        pane["stale"]["verdict"], pane["stale"]["prs"] = VERDICTS[title]
    return pane | DETAIL.get(title, {})


def fleet() -> list[dict]:
    """The /api/state panes, one per ROWS line, pane ids %1.. in row order."""
    panes, windows = [], {}
    for i, line in enumerate(ROWS.splitlines(), 1):
        s = line.split("|", 1)[0]
        windows[s] = windows.get(s, -1) + 1
        panes.append(_pane(i, line, windows[s]))
    return panes


def sign_in_pane() -> dict:
    """The add flow's sign-in window, in the first session, as tmux-rc opens it."""
    return _pane(90, "0|claude|idle|sign in: Demo|2m||Waiting for /login in the browser.", 9)


def events_log() -> dict[str, list[dict]]:
    ids = {p["title"]: p["pane_id"] for p in fleet()}
    return {ids[title]: [{"ts": NOW - m * 60, "text": t} for m, t in rows]
            for title, rows in EVENTS.items()}


def capture(pane: dict) -> str:
    """The live terminal frame: hand-made for the panes the shots show, else a plain one
    built from the card so every pane still has something to draw."""
    return CAPTURES.get(pane["title"]) or "\n".join(
        [b(pane["headline"]), "", f"{grn('dev@' + pane['session'])}$ "])


STEP = 900  # one fleet state per 15 minutes
GAPS = ((1122, 1148), (2482, 2496))  # steps before NOW: two nights the laptop slept


def _counts(i: int, n: int, rng: random.Random, walk: float) -> tuple[int, int, int, float]:
    """(panes alive, running, needs you, walk) at step i of n: more work on weekday
    afternoons, a random walk on top, and a fleet that grows from 37 panes to today's."""
    t = datetime.fromtimestamp(NOW - (n - 1 - i) * STEP, UTC)
    hour, trend = t.hour + t.minute / 60, i / n
    day = math.exp(-((hour - 14) ** 2) / 22)
    walk = walk * 0.96 + (rng.random() - 0.5) * 1.1
    run = max(0, round(3.4 + trend * 4 + (8 if t.weekday() < 5 else 3) * day + walk))
    need = max(0, round(day * 1.2 + (rng.random() - 0.55) * 2.2))  # 0 to 2
    return 37 + round(trend * 8), run, need, walk


# The Fleet graph's History mode: a month of the fleet's agent sessions by repository and topic.
TOPICS = {"shop-web": ("Refund button", "Checkout copy", "Cart badge", "Order page layout"),
          "shop-api": ("Partial refunds", "Money type v3", "Webhook retries", "Rate limiter"),
          "infra": ("Kubernetes 1.31", "DNS cleanup", "Cert rotation"),
          "research": ("Prompt A/B sweep", "Eval harness"),
          "docs": ("Release notes", "API reference")}


def history_sessions(days: float) -> tuple[float, list[dict]]:
    """openbus.history_graph.sessions() over the fleet: a third of the sessions typed into, the
    rest an agent's, each joined to the biggest typed one on its topic's branch."""
    rng, out = random.Random(11), []
    for repo, topics in TOPICS.items():
        for i in range(len(topics) * 7):
            topic, steered = rng.choice(topics), rng.random() < 0.34
            out.append({"id": f"{repo}/{i}", "repo": repo, "parent": None, "runs": 1,
                        "size": int(2e4 * 2 ** (rng.random() * 10)), "steered": steered,
                        "title": topic if steered else "",
                        "tool": (tool := rng.choice(("claude", "codex"))),
                        "account": (account := tool + ("-personal" * (tool == "claude")
                                                       * (rng.random() < 0.5))),
                        "account_dir": f"~/.{account}",  # as the fleet's accounts name their dirs
                        "messages": rng.randint(1, 40) if steered else 0,
                        "last": NOW - rng.random() ** 2 * 30 * 86400,
                        "keys": {("branch", repo, topic.lower().replace(" ", "-"))}})
    typed = {}
    for n in sorted(out, key=lambda n: -n["size"]):
        if n["steered"]:
            typed.setdefault(min(n["keys"]), n["id"])
    for n in out:
        n["parent"] = None if n["steered"] else typed.get(min(n["keys"]))
    since = NOW - days * 86400
    return since, [n for n in out if n["last"] >= since]


def seed_history(history: History) -> History:
    """Fill a fresh History with HISTORY_DAYS of inventories plus the goal. The real
    recorder writes one a minute; one every COVERAGE seconds is the fewest that leave
    no false gaps."""
    panes, rng, walk = fleet(), random.Random(11), 0.0
    n = HISTORY_DAYS * 86400 // STEP
    gaps = {n - 1 - k for a, b in GAPS for k in range(a, b)}
    # One transaction: ~28k rows committed (and fsynced) one by one take minutes, long past
    # the demo server's start-up wait. The class's durable connect comes back after.
    db = sqlite3.connect(history.path)
    history.connect = lambda **_: nullcontext(db)
    for i in range(n):
        alive, run, need, walk = _counts(i, n, rng, walk)
        if i in gaps:
            continue
        if i == n - 1:
            states = panes  # the newest sample is the fleet on screen now
        else:
            # Rotate who is busy every hour so per-session and per-tool slices move too.
            busy = sorted(panes[:alive],
                          key=lambda p: (int(p["pane_id"][1:]) * 17 + i // 4 * 7) % 53)
            # A plan limit hit once a day: one pane quota blocked for its last two hours.
            acts = ["running"] * run + ["waiting"] * need + ["quota_blocked"] * (i % 96 >= 88)
            states = [p | {"activity": acts[k] if k < len(acts) else "idle",
                           "waiting_on": None, "subagents": []} for k, p in enumerate(busy)]
        # Recorded once, then carried to the step's last heartbeat: what a record every
        # COVERAGE seconds would leave, without building the same inventory eight times.
        t0 = int(NOW) - (n - 1 - i) * STEP
        history.record(states, "demo", now=t0)
        db.execute("UPDATE snapshot_intervals SET last_seen=? WHERE t=(SELECT max(t) FROM "
                   "snapshot_intervals)", (range(t0, min(t0 + STEP, int(NOW) + 1), COVERAGE)[-1],))
    db.commit()
    db.close()
    del history.connect
    with history.connect() as db:  # the shared goal line; inert on builds without one
        db.execute("INSERT OR REPLACE INTO metadata VALUES ('running_goal', ?)", (str(GOAL),))
    return history


def past_windows(seconds: int, start: float) -> list[tuple[float, float, float]]:
    """(start, end, peak scale) of the windows ended before one that opened at `start`."""
    if seconds > 86400:
        return [(start - k * seconds, start - (k - 1) * seconds, 1)
                for k in range(1, USAGE_DAYS * 86400 // seconds + 2)]
    out, today = [], start - start % 86400
    for day in range(int(today), int(today) - USAGE_DAYS * 86400, -86400):
        weekend = datetime.fromtimestamp(day, UTC).weekday() >= 5
        out += [(day + h * 3600, day + h * 3600 + seconds, 0.4 if weekend else 1)
                for h in (FIVE_HOUR_STARTS[1:2] if weekend else FIVE_HOUR_STARTS)]
    return [w for w in out if w[1] <= start]


def seed_usage(usage, two: bool = False):
    """Samples of each PLANS window, ending at its share at NOW, after USAGE_DAYS of ended
    windows (past_windows): five-minute ones for the last eight days, hourly before, as
    plan_usage keeps them. A weekly window climbs a step a day, and one of Work's quotas
    resets early, falling to zero before its scheduled reset. And the accounts the panes
    draw on, as discovery would find them. Claude's last read failed, so its samples stop
    STALE seconds short of NOW."""
    rows, panes = [], fleet()
    for i, (tool, name, sessions, windows) in enumerate([*plans(two), AGY]):
        last = NOW - STALE.get(tool, 0)
        for j, (window, seconds, share, pct) in enumerate(windows):
            start = NOW - share * seconds
            rows += [(tool, name, window, seconds, t,
                      min(100, round(pct * ((t - start) / (NOW - start)) ** 1.2)), start + seconds)
                     for t in range(int(last), int(start), -300)]
            days = seconds / 86400
            for k, (s, e, scale) in enumerate(past_windows(seconds, start)):
                peak = PAST_PEAKS[(k + 2 * j + 5 * i) % len(PAST_PEAKS)] * scale
                t = e - 1
                while t > s:
                    x = (t - s) / seconds
                    x -= math.sin(2 * math.pi * days * x) / (2 * math.pi * days) if days > 1 else 0
                    if (i, j, k) == (len(plans(two)) - 2, 1, 1) and x > 0.6:  # Work: early reset
                        x = (x - 0.6) / 2
                    rows.append((tool, name, window, seconds, t,
                                 min(100, round(peak * x ** 1.2)), e))
                    t -= 300 if t > NOW - 8 * 86400 else 3600
        usage.accounts[(tool, name)] = {"homes": [name], "panes": [
            p["pane_id"] for p in panes if p["tool"] == tool and p["session"] in sessions],
            "error": "unavailable" if tool in STALE else None}
    usage.history.record_usage(rows)
    return usage


# What each session spent of its account's plan, by provider: title | pane, if still open | hours
# before NOW it started, and stopped | weight per hour | runs, for work nobody sat at (headless),
# which is one row for the folder it ran in, untitled.
SPENDERS = {"claude": [
    ("api contract diff", "%4", 76, 0, 100, 0), ("release notes agent", "%1", 150, 0, 16, 0),
    ("search index rebuild", None, 160, 92, 30, 0), ("e2e triage", "%9", 52, 0, 13, 0),
    ("terraform plan review", "%30", 28, 0, 11, 0), ("webhook timeouts", "%47", 6, 0, 9, 0),
    ("sidebar toggle", "%41", 30, 0, 4, 0)], "codex": [
    ("shop-api", None, 120, 0, 60, 212), ("docs-site", None, 90, 0, 22, 64),
    ("dependency audit", "%30", 40, 0, 12, 0), ("status-page", None, 70, 20, 9, 31),
    ("tokenizer bench", None, 150, 100, 7, 0)]}


def usage_sessions(provider: str, since: int, until: int) -> dict:
    """GET /api/usage/sessions between two times (ms), alike for a provider's accounts."""
    from openbus.spend import bucket  # here: the base a PR's shots compare to may lack it
    step = bucket(until - since)
    start, sessions = since - since % step, []
    for i, (title, pane, began, ended, rate, runs) in enumerate(SPENDERS[provider]):
        hours = [(NOW - t / 1000) / 3600 for t in range(start, until, step)]
        row = [rate * (1.2 + math.sin(h / 2 + i)) * (ended <= h <= began and h % 24 < 16)
               for h in hours]
        sessions.append({"id": title, "title": None if runs else title, "pane": pane,
                         "runs": runs or 1, "headless": bool(runs), "cwd": f"/work/{title}",
                         "total": sum(row), "buckets": row})
    sessions = sorted((s for s in sessions if s["total"]), key=lambda s: -s["total"])
    return {"bucket_ms": step, "start": start, "sessions": sessions,
            "total": sum(s["total"] for s in sessions)}


# Reboot restore: the workspace of a tmux server that died this morning, as the recorder
# would have saved it (openbus/restore.py), and agent-history's word on each conversation.
# session | window id, index, name | pane: tool | title | cwd | activity | cost | minutes idle
# at shutdown, or "-" for a plain shell | its conversation's state (running, or blank).
DIED = NOW - 3 * 3600
RESTORE = """\
shop-api|@1 0 api|claude|Rate-limit the public API|/work/shop-api|waiting|$3.10|4|
shop-api|@1 0 api|shell||/work/shop-api|||-|
shop-api|@2 1 checkout|codex|Fix the checkout retry loop|/work/shop-api|running|$1.45|0|
shop-api|@3 2 webhooks|claude|Answer webhooks before reserving stock|/work/shop-api|idle|$0.80|95|
research|@4 0 tokenizer|claude|Tokenizer v2 benchmarks|/work/research|idle|$6.20|5760|
research|@4 0 tokenizer|codex|Eval harness flakes|/work/research|idle|$0.35|40|running
research|@5 1 papers|claude|Survey of retrieval papers|/work/research|waiting|$2.05|12|"""


def restore_snapshot() -> tuple[dict, dict]:
    """(the snapshot's payload, agent-history's entries by session id)."""
    sessions, windows, entries = {}, {}, {}
    for n, line in enumerate(RESTORE.splitlines()):
        session, window, tool, title, cwd, activity, cost, idle, state = line.split("|")
        wid, index, name = window.split()
        s = sessions.setdefault(session, {"name": session, "path": cwd, "group": "",
                                          "windows": []})
        if not any(w["id"] == wid for w in s["windows"]):
            s["windows"].append({"id": wid, "index": int(index), "current": not s["windows"]})
        w = windows.setdefault(wid, {"name": name, "manual": True, "zoomed": False,
                                     "layout": "", "panes": []})
        shell = tool == "shell"
        at = 0 if shell else int(DIED - int(idle) * 60) // 60 * 60
        sid = None if shell else f"demo-{n}"
        w["panes"].append({"index": len(w["panes"]), "active": not w["panes"], "cwd": cwd,
                           "command": "zsh" if shell else tool,
                           "binding": sid and {"harness": tool, "session_id": sid},
                           "title": title or None, "tool": None if shell else tool,
                           "activity": activity or None, "waiting_on": None,
                           "cost": cost or None, "context_pct": None, "last_activity": at})
        if sid:
            entries[sid] = {"cwd": cwd, "resume_argv": [tool, "resume", sid],
                            "last_active": datetime.fromtimestamp(at, UTC).isoformat(),
                            "running": {"pid": 1} if state == "running" else None}
    for w in windows.values():  # 178x41, the panes side by side
        width = (178 - len(w["panes"]) + 1) // len(w["panes"])
        cells = ",".join(f"{width}x41,{i * (width + 1)},0,{i}" for i in range(len(w["panes"])))
        w["layout"] = f"0000,178x41,0,0{{{cells}}}" if len(w["panes"]) > 1 else "0000,178x41,0,0,0"
    return {"sessions": list(sessions.values()), "windows": windows}, entries


def restore_seams() -> dict:
    """What restore.offer reads besides the database, over the fleet: agent-history answers
    from it, and its invented directories pass for present. The demo server swaps these in;
    Restore and Start fresh are mutations there, answered without running."""
    entries = restore_snapshot()[1]
    return {"agent_history": SimpleNamespace(reconcile=lambda: None, get_many=lambda ids: {
                i: entries[i] for i in ids if i in entries}),
            "os": SimpleNamespace(path=SimpleNamespace(
                isdir=lambda d: d.startswith("/work/"), basename=os.path.basename))}


def seed_restore(history: History) -> History:
    """The dead server's row; its id's boot never matches this machine's, so it reads dead."""
    payload, _ = restore_snapshot()
    with history.connect() as db:
        db.execute("INSERT INTO layout_snapshots VALUES (?, ?, ?, NULL)",
                   ("demo-boot:4242:1", DIED, json.dumps(payload)))
    return history


# The scratch gallery (/scratch/): folder | minutes since created, last changed | pane |
# title, or "-" to fall back on the page's own | description | what an update under way is
# changing, if one is. A pane the fleet lacks has closed; its folder is found in the
# transcript in SCRATCH_WRITERS.
SCRATCH = """\
checkout-variants|40,25|%5|Checkout flow, two variants|Single page against stepped, at \
phone width.
ab-sweep-interim|130,5|%14|Prompt A/B sweep: interim|Variant C leads after 60 of 200 runs.|\
Adding runs 61 to 120
release-notes-draft|190,190|%19|-|Merged PRs since v0.14, grouped by area.
digest-daily|540,540|%19|Daily digest|What moved yesterday, and what needs you.
cost-breakdown|1500,1380|%77|Monthly cost breakdown|Compute, storage and egress by team.
latency-heatmap|4400,4300|%18|-|p50 and p99 by endpoint over the long-input bench.
side-by-side-3c9e51d0-1-opencode|8,6|%26|Empty CSV: zero rows, with a test|The parser drops \
blank lines; a new test covers an empty file.
side-by-side-3c9e51d0-2-opencode|12,11|%44|Empty CSV now imports nothing|Blank rows are \
filtered after the split. No test added.
csv-edge-cases|14,13|%44|CSV edge cases, before and after|Six odd files and what each imports."""
SHOWCASE_SCRATCH = """
side-by-side-5d27b9e4-1-claude|17,16|%43|Service map: failing first|Failing services lead as \
large nodes, beside the selected one's last deploy and alerts.
side-by-side-5d27b9e4-2-codex|15,14|%18|Service map as a ranked list|Every service a row, worst \
first, with when each last changed.
side-by-side-5d27b9e4-3-antigravity|20,19|%38|Service map with dependencies|What checkout-api \
calls; its edge to the failing search is red."""
if WEBSITE:  # showcase_run's pages
    SCRATCH += SHOWCASE_SCRATCH
# Published copies (scratch_publish): one served, one whose last copy failed.
SCRATCH_PUBLISHED = {
    "cost-breakdown": {"publish": "https://example-org.github.io/scratch/cost-breakdown/"},
    "latency-heatmap": {"publish": "https://example-org.github.io/scratch/latency-heatmap/",
                        "publish_failed": "403 Forbidden"}}
SCRATCH_WRITERS = {"cost-breakdown": {"harness": "claude", "session_id": "demo-cost",
                                      "source": "~/.claude/projects/ops/demo-cost.jsonl",
                                      "resume_argv": ["claude", "--resume", "demo-cost"],
                                      "title": "Billing export analysis"},
                   # Its viewer sends only to a writer found running, here in %5.
                   "checkout-variants": {"harness": "claude", "session_id": "demo-checkout",
                                         "title": "preview deploy",
                                         "running": {"tmux_pane": "%5"}},
                   # Codex stamps its app-server's pane, so its pages go by the transcript.
                   "ab-sweep-interim": {"harness": "codex", "session_id": "demo-sweep",
                                        "title": "prompt A/B sweep",
                                        "running": {"tmux_pane": "%14"}}}
# Every folder is a real page, shot for its thumbnail as the gallery shoots any page:
# Markdown and HTML, charts drawn inline (no script, nothing fetched).
_HEAT = "".join(f'<rect x="{150 + c * 52}" y="{20 + r * 40}" width="50" height="38" '
                f'fill="hsl({200 - (r * 7 + c * 13) % 90 * 2}, 70%, 55%)"/>'
                for r in range(6) for c in range(9))
_REPORT = """\
# {title}

{did}

## How to see it

    npm test -- csv

{then}
"""
# Services for showcase_run's prototypes: name, state (0 failing, 1 degraded, 2 healthy).
_SERVICES = [("checkout-api", 0), ("search", 0), ("payments", 1), ("cart", 2), ("auth", 2),
             ("catalog", 2), ("images", 2), ("orders", 2), ("email", 2)]
_HUE = ["#d64545", "#e0a21b", "#2f9e66"]
_PROTO = ("<!doctype html><style>body{font:26px/1.4 system-ui,sans-serif;margin:28px auto;"
          "max-width:1180px;color:#1f2a24}h1{font-size:40px;margin:0 0 4px}text{font-size:14px}"
          ".p{border:1px solid #d5dcd8;border-radius:14px;padding:14px 18px}</style>")
_ROWS = "".join(f'<tr><td><b style="color:{_HUE[s]}">&#9679;</b> {n}</td>'
                f'<td>{["Failing", "Degraded", "Healthy"][s]}</td><td>{2 + i * 3}m ago</td></tr>'
                for i, (n, s) in enumerate(_SERVICES))
_RING = [(380, 150), *((380 + round(170 * math.cos(a)), 150 + round(110 * math.sin(a)))
                       for a in (i / 8 * math.tau for i in range(8)))]


def _nodes(spots: list[tuple[int, int]], big: int, small: int) -> str:
    """Each service a circle at its spot, a failing one `big` and the rest `small`."""
    return "".join(f'<circle cx="{x}" cy="{y}" r="{small if s else big}" fill="{_HUE[s]}"/>'
                   f'<text x="{x}" y="{y + big + 16}" text-anchor="middle">{n}</text>'
                   for (x, y), (n, s) in zip(spots, _SERVICES, strict=True))


_EDGES = "".join(f'<line x1="380" y1="150" x2="{x}" y2="{y}" stroke-width="2" '
                 f'stroke="{"#c8d1cc" if i else "#d64545"}"/>'
                 for i, (x, y) in enumerate(_RING[1:]))  # from checkout-api; to search, red
PAGES = {"side-by-side-5d27b9e4-1-claude": ("index.html", f"""\
{_PROTO}<h1>Service map: failing first</h1><p>Failing services lead as large nodes: \
2 failing, 1 degraded, 6 healthy. checkout-api selected.</p>
<div style="display:flex;gap:20px"><svg viewBox="0 0 560 260" width="68%">
{_nodes([(60 + i % 5 * 110, 50 + i // 5 * 120) for i in range(9)], 38, 26)}</svg>
<div class="p"><b>checkout-api</b><p style="color:#d64545">Failing for 12m</p><p>Last deploy \
v4.2.1, 14:02</p><p>3 open alerts: error rate, p99, queue depth</p></div></div>
"""), "side-by-side-5d27b9e4-2-codex": ("index.html", f"""\
{_PROTO}<h1>Service map as a ranked list</h1><p>Every service a row, worst first, \
with when each last changed.</p>
<table style="width:100%;border-collapse:collapse" cellpadding="6">{_ROWS}</table>
"""), "side-by-side-5d27b9e4-3-antigravity": ("index.html", f"""\
{_PROTO}<h1>Service map with dependencies</h1><p>checkout-api is failing. Everything it \
calls, with the edge to failing search in red.</p>
<svg viewBox="0 0 760 300" width="100%">{_EDGES}{_nodes(_RING, 16, 16)}</svg>
"""), "side-by-side-3c9e51d0-1-opencode": ("index.md", _REPORT.format(
    title="Empty CSV: zero rows, with a test",
    did="`parse` now drops blank lines before mapping rows, so an empty file gives `[]`.",
    then="The new test, *an empty file has no rows*, passes with the other 14.")),
    "side-by-side-3c9e51d0-2-opencode": ("index.md", _REPORT.format(
        title="Empty CSV now imports nothing",
        did="Blank rows are filtered out after the split, so an empty file imports zero rows.",
        then="No test was added; the existing 14 still pass.")),
    "csv-edge-cases": ("index.md", """\
# CSV edge cases, before and after

| File | Before | After |
|---|---|---|
| Empty | Throws | 0 rows |
| One blank line | Throws | 0 rows |
| Header only | 0 rows | 0 rows |
| Blank line at the end | 1 extra row | Right |
"""),
    "checkout-variants": ("index.html", """\
<!doctype html><title>Checkout flow, two variants</title>
<style>body{font:15px/1.5 system-ui,sans-serif;margin:32px auto;max-width:760px;color:#1f2a24}
h1{font-size:22px}main{display:flex;gap:32px}section{flex:1;border:1px solid #d5dcd8;
border-radius:16px;padding:20px}h2{font-size:15px;margin:0 0 12px}.f{height:34px;border:1px \
solid #c8d1cc;border-radius:8px;margin:8px 0;padding:0 10px;line-height:34px;color:#6b7670}
.b{background:#1b7a52;color:#fff;border-radius:8px;text-align:center;padding:9px;margin-top:14px}
.s{display:flex;gap:6px;margin-bottom:12px}
.s i{flex:1;height:6px;border-radius:3px;background:#d5dcd8}
.s i.on{background:#1b7a52}</style>
<h1>Checkout flow, two variants</h1><p>Single page against stepped, at phone width.</p>
<main><section><h2>A: single page</h2><div class="f">Email</div><div class="f">Card number</div>
<div class="f">Expiry · CVC</div><div class="f">Postcode</div>
<div class="b">Pay $48.00</div></section>
<section><h2>B: stepped</h2><div class="s"><i class="on"></i><i class="on"></i><i></i></div>
<div class="f">Card number</div><div class="f">Expiry · CVC</div><div class="b">Continue</div>
</section></main>
"""), "release-notes-draft": ("index.md", """\
# Release notes draft

Merged PRs since v0.14, grouped by area.

## Dashboard
- Activity chart compares sessions on one shared scale (#501)
- Session cards show who needs you in the header (#507)

## Agents
- Codex panes report their plan window (#512)
- Restore skips agents already running elsewhere (#518)

## Fixes
- Voice follow-ups no longer repeat after a reconnect (#521)
- The composer keeps its draft across a reload (#524)
"""), "latency-heatmap": ("index.html", f"""\
<!doctype html><title>Latency heatmap</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;margin:32px auto;max-width:720px;color:#1f2a24}}
h1{{font-size:22px}}text{{font-size:12px;fill:#55605a}}</style>
<h1>Latency heatmap</h1><p>p50 and p99 by endpoint over the long-input bench.</p>
<svg viewBox="0 0 640 270" width="100%"><g text-anchor="end"><text x="140" y="44">/search</text>
<text x="140" y="84">/checkout</text><text x="140" y="124">/cart</text><text x="140" y="164">\
/login</text><text x="140" y="204">/feed</text><text x="140" y="244">/upload</text></g>{_HEAT}</svg>
"""), "ab-sweep-interim": ("index.md", """\
# Prompt A/B sweep: interim

Variant C leads after 60 of 200 runs. Its lead over the baseline has held since run 40;
the sweep finishes in about two hours.

| Variant | Runs | Pass rate | vs A |
| --- | ---: | ---: | ---: |
| A (baseline) | 60 | 71% | — |
| B | 60 | 73% | +2 |
| C | 60 | 75% | +4 |

- [x] Baseline rerun on the new samples
- [x] Variants B and C through run 60
- [ ] Runs 61–200
- [ ] Per-category breakdown

```mermaid
flowchart LR
  S[Samples] --> A & B & C --> J[Judge] --> R[Report]
```
"""), "digest-daily": ("index.md", """\
# Tuesday morning

Refunds work end to end on your machine and are ready to ship. The checkout tests are still
stuck on the slow iframe.

- **Needs you:** refunds can merge, and the preview deploy wants its checks run.
- **Moved yesterday:** release notes and the cost reports reached main.
"""), "cost-breakdown": ("index.html", """\
<!doctype html><title>Monthly cost breakdown</title>
<style>body{font:15px/1.5 system-ui,sans-serif;margin:32px auto;max-width:720px;color:#1f2a24}
h1{font-size:22px}text{font-size:12px;fill:#55605a}
.k{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px}</style>
<h1>Monthly cost breakdown</h1><p>May, by team: compute still dominates, and storefront's
egress doubled with the image CDN move.</p>
<p><i class="k" style="background:#2a78d6"></i>Compute <i class="k" style="background:#eb6834">\
</i>Storage <i class="k" style="background:#1baf7a"></i>Egress</p>
<svg viewBox="0 0 640 260" width="100%">
<g stroke="#e3e8e5"><path d="M100 40H620M100 110H620M100 180H620"/></g>
<g text-anchor="end"><text x="90" y="44">$12k</text><text x="90" y="114">$8k</text>\
<text x="90" y="184">$4k</text></g>
<text x="100" y="34">Storefront</text><rect x="100" y="52" width="196" height="14" fill="#2a78d6"/>\
<rect x="298" y="52" width="60" height="14" fill="#eb6834"/>\
<rect x="360" y="52" width="94" height="14" fill="#1baf7a"/>
<text x="100" y="104">Platform</text><rect x="100" y="122" width="240" height="14" fill="#2a78d6"/>\
<rect x="342" y="122" width="110" height="14" fill="#eb6834"/>\
<rect x="454" y="122" width="36" height="14" fill="#1baf7a"/>
<text x="100" y="174">Research</text><rect x="100" y="192" width="300" height="14" fill="#2a78d6"/>\
<rect x="402" y="192" width="40" height="14" fill="#eb6834"/>\
<rect x="444" y="192" width="18" height="14" fill="#1baf7a"/>
</svg>
""")}


# The dashboard's Digest card (web/m/digest.js): this morning's summary, as the job outside
# the daemon leaves it beside its page in scratch (SCRATCH's digest-daily).
DIGEST = {
    "generated": datetime.fromtimestamp(NOW - 9 * 3600, UTC).isoformat(),
    "verdict": "Refunds work end to end and are ready to ship. "
               "Checkout tests are still stuck.",
    "needs_you": [{"text": "Refunds can merge: reviewed and green",
                   "href": f"https://{ORG}/shop-api/pull/413"}],
    "more": 1, "pace": "On pace",
    "themes": [{"name": name, "state": state, "share": share} for name, state, share in (
        ("Refunds", "Live on your machine, not on main", .34), ("Checkout tests", "Stuck", .22),
        ("Money type migration", "In progress", .2), ("Release notes", "Live on main", .14),
        ("Cost reports", "Live on main", .1))]}


def seed_scratch(root) -> None:
    """Write SCRATCH's folders: each its page (PAGES), its meta.json, and a thumbnail shot
    through the gallery's own renderer (openbus.scratch_sidecars, served as it serves them),
    or a blank one when the suite asks (TMUXRC_DEMO_THUMBS=blank, in make test). The
    digest's folder holds its summary too."""
    from openbus import scratch_sidecars
    from openbus.server import WEB_DIR

    with scratch_sidecars.serving(root, WEB_DIR) as url:
        for line in SCRATCH.splitlines():
            name, ages, pane, title, description, *updating = line.split("|")
            created, changed = (NOW - int(m) * 60 for m in ages.split(","))
            folder = root / name
            folder.mkdir()
            index, body = PAGES[name]
            (folder / index).write_text(body)
            if name == "digest-daily":
                (folder / "summary.json").write_text(json.dumps(DIGEST))
            (folder / "meta.json").write_text(json.dumps({
                "title": "" if title == "-" else title, "description": description,
                "pane": pane, "created": datetime.fromtimestamp(created, UTC).isoformat(),
                **dict(zip(["updating"], updating, strict=False)),
                **SCRATCH_PUBLISHED.get(name, {})}))
            if os.environ.get("TMUXRC_DEMO_THUMBS") == "blank":  # the suite's (Makefile)
                Image.new("RGB", scratch_sidecars.THUMB, "white").save(folder / "thumb.webp")
            else:
                scratch_sidecars.shoot(f"{url}/{name}/", folder / "thumb.webp", root)
            for path in folder.iterdir():
                os.utime(path, (created, changed if path.suffix != ".json" else created))
