"""`tmux-rc history-graph` draws an invented week from a fake agent-history index: every
session a circle, headless runs folded per branch, and --censor hiding names and titles."""

import json
import random
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta

import pytest

from openbus import agent_history, history_graph

REPOS = ("widgets", "gadgets", "garden-planner", "recipe-box")
TASKS = ("Fix the login form", "Add dark tiles", "Speed up search", "Write the import guide",
         "Plan the spring release", "Tidy the settings page")


def fake_index(root, sessions=12, seed=3):
    """An index of `sessions` people-steered sessions, each with a subagent, a headless
    review run with its own subagent on the session's branch, and a PR."""
    rng, now = random.Random(seed), datetime.now(UTC)

    def entry(path, size, **meta):
        source = root / "transcripts" / f"{path.stem}.jsonl"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"x" * size)
        when = (now - timedelta(hours=rng.uniform(1, 100))).isoformat()
        meta |= {"source": str(source), "started": when, "last_active": when}
        path.parent.mkdir(parents=True, exist_ok=True)
        front = "".join(f"{k}: {json.dumps(v)}\n" for k, v in meta.items())
        path.write_text(f"---\n{front}---\n")

    index = root / "index"
    for i in range(sessions):
        repo, branch = rng.choice(REPOS), f"feature-{i}"
        cwd = f"/srv/example-org/{repo}"
        pr = [f"https://github.com/example-org/{repo}/pull/{i + 1}"]
        sid, run = f"s{i}", f"r{i}"
        common = {"cwd": cwd, "branches": [branch], "prs": pr}
        entry(index / "claude" / f"{sid}.md", rng.randint(10**4, 10**7), harness="claude",
              session_id=sid, entrypoint="cli", title=TASKS[i % len(TASKS)],
              messages=rng.randint(1, 30), **common)
        entry(index / "claude" / sid / "agent-a.md", rng.randint(10**4, 10**6), harness="claude",
              session_id="agent-a", parent_session=sid, messages=1, **common)
        entry(index / "codex" / f"{run}.md", rng.randint(10**4, 10**6), harness="codex",
              session_id=run, entrypoint="exec", messages=1, **common)
        entry(index / "codex" / run / "sub.md", 10**5, harness="codex", session_id="sub",
              parent_session=run, messages=1, **common)
    # A batch run in a fresh temp folder: an agent's, though it holds a typed message.
    entry(index / "antigravity" / "t1.md", 10**4, harness="antigravity", session_id="t1",
          cwd="/var/tmp/batch/xk2", messages=1)


@pytest.fixture
def graph(tmp_path, monkeypatch):
    fake_index(tmp_path)
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(agent_history, "binary", lambda: None)  # never index real sessions
    monkeypatch.setattr(history_graph.shutil, "which", lambda _: None)
    out = tmp_path / "graph.svg"

    def run(*args):
        history_graph.cli([*args, "-o", str(out)])
        svg = out.read_text()
        tree = ET.fromstring(svg)
        return svg, [c for c in tree.iter() if c.tag.endswith("circle")]
    return run


def test_every_session_is_a_circle_and_headless_runs_fold(graph):
    svg, circles = graph()
    # 12 sessions + 12 subagents + one circle per branch for its review run and subagent
    # + one for the temp-folder run.
    assert len(circles) == 12 + 12 + 12 + 1
    assert "49 agent sessions in 7 days" in svg  # every session counted, folded or not
    assert "into 12 of them" in svg
    assert "widgets" in svg
    assert "Fix the login form" in svg


def test_censor_hides_repositories_and_titles(graph):
    svg, _ = graph("--censor")
    assert "Project A" in svg
    for name in (*REPOS, *TASKS):
        assert name not in svg


def test_censor_map_names_what_it_lists(graph, tmp_path):
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"widgets": "widgets (open source)", "gadgets": "Hardware"}))
    svg, _ = graph("--censor", str(names))
    assert "widgets (open source)" in svg
    assert "Hardware" in svg
    assert "garden-planner" not in svg
    assert "Project A" in svg
