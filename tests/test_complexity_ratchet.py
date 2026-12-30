"""Ratchet: ruff complexity findings in openbus/ may only go down. See AGENTS.md#python-lint."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

_RULES = ("C901", "PLR0911", "PLR0912", "PLR0915")

# Lower an entry when you simplify a function; raising one needs a reviewer's explicit sign-off.
BASELINE = {
    "accounts.py": 2,
    "agent_move.py": 1,
    "classify.py": 7,
    "dive.py": 9,
    "export.py": 4,
    "gpt_live.py": 3,
    "history.py": 1,
    "live.py": 24,
    "live_chat.py": 3,
    "live_providers.py": 2,
    "llm.py": 7,
    "peers.py": 2,
    "pr_export.py": 2,
    "pr_git.py": 1,
    "pull_requests.py": 5,
    "push.py": 5,
    "render.py": 2,
    "restore.py": 5,
    "scratch.py": 1,
    "scratch_sidecars.py": 1,
    "scratch_watch.py": 1,
    "server.py": 10,
    "side_by_side.py": 2,
    "tmux.py": 4,
    "transcript.py": 1,
    "watcher.py": 10,
}


def _counts(root: Path) -> dict[str, int]:
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--ignore-noqa",
         "--select", ",".join(_RULES), "--output-format", "json", "openbus"],
        cwd=root, capture_output=True, text=True, check=False,
    )
    assert proc.returncode in (0, 1), f"ruff check failed ({proc.returncode}): {proc.stderr}"
    items = json.loads(proc.stdout)
    assert all(i.get("code") in _RULES for i in items), proc.stdout
    openbus = (root / "openbus").resolve()
    return dict(Counter(
        Path(item["filename"]).resolve().relative_to(openbus).as_posix()
        for item in items
    ))


def test_complexity_count_only_goes_down() -> None:
    counts = _counts(Path(__file__).parent.parent)
    more = {f: (n, BASELINE.get(f, 0)) for f, n in counts.items() if n > BASELINE.get(f, 0)}
    assert not more, (
        f"complexity findings (now, baseline) went up: {more}. "
        f"Run `uv run ruff check --select {','.join(_RULES)} openbus` and simplify or split the "
        "function. See AGENTS.md#python-lint"
    )
    fewer = {f: (counts.get(f, 0), b) for f, b in BASELINE.items() if counts.get(f, 0) < b}
    assert not fewer, f"complexity findings (now, baseline) went down: {fewer}. Lower BASELINE."
