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


def entry(root, harness, sid, size=10**5, parent=None, **meta):
    """One index entry and a transcript of `size` bytes where its harness keeps one."""
    sessions = root / "sessions" / "2026" / "12" / "01"  # Codex's layout, which it globs
    source = sessions / f"rollout-{sid}.jsonl" if harness == "codex" else root / f"{sid}.jsonl"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(b"x" * size)
    when = (datetime.now(UTC) - timedelta(hours=size % 97 + 1)).isoformat()
    meta = {"harness": harness, "session_id": sid, "source": str(source), "started": when,
            "last_active": when, **({"parent_session": parent} if parent else {}), **meta}
    path = root / "index" / harness / (parent or "") / f"{sid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in meta.items())
                    + "---\n")


def fake_index(root, sessions=12, seed=3):
    """`sessions` people-steered sessions, each with a subagent, a PR, and a headless review
    run with its own subagent on the session's branch; the first branch has a second run."""
    rng = random.Random(seed)
    for i in range(sessions):
        repo = rng.choice(REPOS)
        common = {"cwd": f"/srv/example-org/{repo}", "branches": [f"feature-{i}"],
                  "prs": [f"https://github.com/example-org/{repo}/pull/{i + 1}"]}
        entry(root, "claude", f"s{i}x", rng.randint(10**4, 10**7), entrypoint="cli",
              title=TASKS[i % len(TASKS)], messages=rng.randint(1, 30), **common)
        entry(root, "claude", f"a{i}x", rng.randint(10**4, 10**6), f"s{i}x", messages=1, **common)
        for run in [f"r{i}x"] + ["q0x"] * (i == 0):
            entry(root, "codex", run, rng.randint(10**4, 10**6), entrypoint="exec", messages=1,
                  **common)
            entry(root, "codex", f"u{run}", 10**5, run, messages=1, **common)
    # A batch run in a fresh temp folder: an agent's, though it holds a typed message.
    entry(root, "antigravity", "t1", 10**4, cwd="/var/tmp/batch/xk2", messages=1)


@pytest.fixture
def graph(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(agent_history, "binary", lambda: None)  # never index real sessions
    monkeypatch.setattr(history_graph.shutil, "which", lambda _: None)
    out = tmp_path / "graph.svg"

    def run(*args):
        history_graph.cli([*args, "-o", str(out)])
        svg = out.read_text()
        return svg, list(ET.fromstring(svg).iter("{http://www.w3.org/2000/svg}circle"))
    return run


def test_every_session_is_a_circle_and_headless_runs_fold(graph, tmp_path):
    fake_index(tmp_path)
    svg, circles = graph()
    # 12 sessions + 12 subagents + one circle per branch for its review runs and their
    # subagents + one for the temp-folder run.
    assert len(circles) == 12 + 12 + 12 + 1
    assert "51 agent sessions in 7 days" in svg  # every session counted, folded or not
    assert "into 12 of them" in svg
    assert "12 pull requests" in svg
    assert "widgets" in svg
    assert "Fix the login form" in svg


def test_lines_join_sessions_sharing_a_pr_a_branch_or_a_parent(graph, tmp_path):
    for sid, extra in (("p1", {"prs": ["https://github.com/example-org/w/pull/1"]}),
                       ("p2", {"prs": ["https://github.com/example-org/w/pull/1"]}),
                       ("b1", {"branches": ["idea"]}), ("b2", {"branches": ["idea"]}),
                       ("lone", {"branches": ["main"]})):
        entry(tmp_path, "claude", sid, cwd="/srv/example-org/w", entrypoint="cli", messages=2,
              **extra)
    entry(tmp_path, "claude", "kid", parent="lone", cwd="/srv/example-org/w", messages=1)
    svg, circles = graph()
    assert len(circles) == 6
    assert svg.count('stroke="#6b6b6b"') == 3  # p1-p2, b1-b2, lone-kid; main joins nothing


def test_censor_hides_repositories_and_titles(graph, tmp_path):
    fake_index(tmp_path)
    svg, _ = graph("--censor")
    assert "Project A" in svg
    for name in (*REPOS, *TASKS):
        assert name not in svg


def test_censor_map_names_what_it_lists(graph, tmp_path):
    fake_index(tmp_path)
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"widgets": "widgets (open source)", "gadgets": "Hardware"}))
    svg, _ = graph("--censor", str(names))
    assert "widgets (open source)" in svg
    assert "Hardware" in svg
    assert "garden-planner" not in svg
    assert "Project A" in svg


@pytest.mark.parametrize("args", [("--censor", "null.json"), ("-o", "graph.png")])
def test_refuses_a_bad_map_or_output_before_writing(tmp_path, monkeypatch, args):
    fake_index(tmp_path)
    (tmp_path / "null.json").write_text("null")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    with pytest.raises(SystemExit):
        history_graph.cli([*args])
    assert not list(tmp_path.glob("*.svg")) and not (tmp_path / "graph.png").exists()


def test_a_control_character_in_a_title_keeps_the_svg_valid(graph, tmp_path):
    entry(tmp_path, "claude", "c1", cwd="/srv/example-org/w", entrypoint="cli", messages=3,
          title="Odd\u001ftitle")
    svg, circles = graph()  # parses
    assert len(circles) == 1
    assert "Oddtitle" in svg
