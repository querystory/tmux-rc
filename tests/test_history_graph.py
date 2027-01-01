"""The Fleet graph's History data from an invented, fake agent-history index: every session
a circle, headless runs folded per branch, tool and account, and links between them."""

import json
import random
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Response

from openbus import agent_history, history_graph, server

REPOS = ("widgets", "gadgets", "garden-planner", "recipe-box")
TASKS = ("Fix the login form", "Add dark tiles", "Speed up search", "Write the import guide",
         "Plan the spring release", "Tidy the settings page")


def entry(root, harness, sid, size=10**5, parent=None, typed=0, ran=0, age=None, **meta):
    """One index entry with `typed` messages a person typed and `ran` a program sent, and a
    transcript of `size` bytes where its harness keeps one."""
    sessions = root / "sessions" / "2026" / "12" / "01"  # Codex's layout, which it globs
    source = sessions / f"rollout-{sid}.jsonl" if harness == "codex" else root / f"{sid}.jsonl"
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("wb") as f:
        f.truncate(size)  # sparse: a fixture of megabyte transcripts takes no disk
    when = (datetime.now(UTC) - timedelta(hours=age or size % 97 + 1)).isoformat()
    meta = {"harness": harness, "session_id": sid, "source": str(source), "started": when,
            "last_active": when, **({"parent_session": parent} if parent else {}), **meta}
    path = root / "index" / harness / (parent or "") / f"{sid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in meta.items())
                    + "---\n" + f"\n## {when} · typed\n\nPlease look.\n" * typed
                    + f"\n## {when} · exec\n\nReview it.\n" * ran)


def fake_index(root, sessions=12, seed=3):
    """`sessions` people-steered sessions, each with a subagent, a PR, and a headless review
    run with its own subagent on the session's branch; the first branch has a second run."""
    rng = random.Random(seed)
    for i in range(sessions):
        repo = rng.choice(REPOS)
        common = {"cwd": f"/srv/example-org/{repo}", "branches": [f"feature-{i}"],
                  "prs": [f"https://github.com/example-org/{repo}/pull/{i + 1}"]}
        entry(root, "claude", f"s{i}x", rng.randint(10**4, 10**7), entrypoint="cli",
              title=TASKS[i % len(TASKS)], typed=rng.randint(1, 30), **common)
        entry(root, "claude", f"a{i}x", rng.randint(10**4, 10**6), f"s{i}x", **common)
        for run in [f"r{i}x"] + ["q0x"] * (i == 0):
            entry(root, "codex", run, rng.randint(10**4, 10**6), entrypoint="exec", **common)
            entry(root, "codex", f"u{run}", 10**5, run, cwd=common["cwd"])  # no branch of its own
    # A batch run in a fresh temp folder: an agent's, though it holds a typed message.
    entry(root, "antigravity", "t1", 10**4, cwd="/var/tmp/batch/xk2", typed=1)


def test_lines_join_sessions_sharing_a_pr_a_branch_or_a_parent(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    pr = {"prs": ["https://github.com/example-org/w/pull/1"]}
    for sid, extra in (("p1", pr), ("p2", pr), ("b1", {"branches": ["idea"]}),
                       ("b2", {"branches": ["idea"]}), ("m1", {"branches": ["main"]}),
                       ("m2", {"branches": ["main"]})):
        entry(tmp_path, "claude", sid, cwd="/srv/example-org/w", typed=2, **extra)
    entry(tmp_path, "claude", "kid", parent="m1", cwd="/srv/example-org/w")
    entry(tmp_path, "claude", "grandkid", parent="kid", cwd="/srv/example-org/w")
    for omp in ("o1", "o2"):  # omp names a subagent only within its parent
        entry(tmp_path, "omp", omp, cwd="/srv/example-org/w", typed=1)
        entry(tmp_path, "omp", "reviewer", parent=omp, cwd="/srv/example-org/w")
    _, nodes = history_graph.sessions(7)
    edges = {("claude:/p1", "claude:/p2"), ("claude:/b1", "claude:/b2"),  # main joins nothing
             ("claude:/m1", "claude:m1/kid"), ("claude:kid/grandkid", "claude:m1/kid"),
             ("omp:/o1", "omp:o1/reviewer"), ("omp:/o2", "omp:o2/reviewer")}
    assert set(history_graph._edges(nodes)) == edges
    assert sum(n["steered"] for n in nodes) == 8


def test_a_headless_family_is_one_circle_and_a_resumed_thread_keeps_its_person(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    cwd = "/srv/example-org/w"
    entry(tmp_path, "codex", "run", entrypoint="exec", cwd=cwd, branches=["review"], ran=3)
    entry(tmp_path, "codex", "child", parent="run", cwd=cwd)
    entry(tmp_path, "codex", "grandchild", parent="child", cwd=cwd)
    entry(tmp_path, "codex", "resumed", entrypoint="exec", cwd=cwd, typed=2, ran=4)
    other = "/srv/other-org/w"  # no repository here either: the same name is not the same place
    entry(tmp_path, "codex", "elsewhere", entrypoint="exec", cwd=other, branches=["review"])
    nodes = {n["id"]: n for n in history_graph.sessions(7)[1]}
    loops = {n["id"].split("\0")[1]: n["runs"]
             for n in nodes.values() if n["id"].startswith("loop")}
    assert loops == {cwd: 3, other: 1}
    assert nodes["codex:/resumed"]["steered"]
    assert nodes["codex:/resumed"]["messages"] == 2  # the exec prompts are not theirs
    assert len(nodes) == 3


def git(*args):
    return subprocess.run(["git", *map(str, args)], check=True, capture_output=True,
                          text=True).stdout.strip()


def checkout(path, origin, shared=False):
    """A git repository at `path`, its origin shared by every worktree or its main one's."""
    path.mkdir(parents=True)
    git("init", "-q", path)
    git("-C", path, "config", "extensions.worktreeConfig", "true")
    git("-C", path, "config", *() if shared else ("--worktree",), "remote.origin.url", origin)
    return path


def test_repositories_are_told_apart_by_identity_not_name(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(history_graph, "_temp", set)  # these checkouts sit under /tmp
    a = checkout(tmp_path / "org-a" / "web-mine", "git@SSH.GITHUB.COM:org-a/web.git")
    b = checkout(tmp_path / "org-b" / "web", "https://github.com/org-b/web.git")
    c = checkout(tmp_path / "org-c" / "web-copy", "https://github.com/org-b/web.git",
                 shared=True)  # a second clone of org-b/web, named by its remote, not folder
    for sid, path in (("org-a", a), ("org-b", b), ("org-c", c)):  # all named web by remote
        entry(tmp_path, "claude", sid, cwd=str(path), typed=1, branches=["idea"])
    # A worktree of org-a's checkout that fetches from a fork is still org-a's repository.
    fork = tmp_path / "org-a" / "web-fork"
    git("-C", a, "worktree", "add", "-q", "--orphan", "-b", "fork", fork)
    git("-C", fork, "config", "--worktree", "remote.origin.url",
        "https://github.com/someone/web-fork.git")
    assert git("-C", fork, "remote", "get-url", "origin") != git("-C", a, "remote", "get-url",
                                                                   "origin")
    entry(tmp_path, "claude", "forked", cwd=str(fork), typed=1, branches=["idea"])
    # Removed worktrees find their checkout through their PR, unless two clones share it.
    entry(tmp_path, "claude", "gone", cwd="/srv/removed/wt-1", typed=1, branches=["idea"],
          prs=["https://github.com/Org-A/web/pull/5"])
    entry(tmp_path, "claude", "unsure", cwd="/srv/removed/wt-2", typed=1, branches=["idea"],
          prs=["https://github.com/org-b/web/pull/6"])
    entry(tmp_path, "antigravity", "nowhere", typed=1)  # Antigravity may know no folder
    _, nodes = history_graph.sessions(7)
    assert sorted(n["repo"] for n in nodes) == ["no folder"] + ["web"] * 6
    assert set(history_graph._edges(nodes)) == {  # "idea" elsewhere is another repository's
        ("claude:/forked", "claude:/gone"), ("claude:/forked", "claude:/org-a"),
        ("claude:/gone", "claude:/org-a")}


def test_a_removed_worktree_joins_a_job_whose_checkout_only_an_old_root_names(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(history_graph, "_temp", set)
    d = checkout(tmp_path / "org-d" / "web", "https://github.com/org-d/web.git", shared=True)
    run = {"entrypoint": "exec", "branches": ["rv"], "ran": 1}
    entry(tmp_path, "codex", "old", cwd=str(d), age=24 * 30, **run)  # outside the window
    entry(tmp_path, "codex", "kid", parent="old", cwd="/srv/elsewhere")  # names no checkout
    entry(tmp_path, "codex", "away", cwd="/srv/removed/wt-3",
          prs=["https://github.com/org-d/web/pull/3"], **run)
    _, nodes = history_graph.sessions(7)
    assert [n["runs"] for n in nodes] == [2]  # the child and the removed worktree's run


def test_a_removed_worktree_finds_a_checkout_only_its_fork_worktree_uses(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(history_graph, "_temp", set)
    main = checkout(tmp_path / "e" / "lib", "https://gitlab.example/team/pull/lib.git")
    fork = tmp_path / "e" / "lib-fork"  # a nested group named pull, and a fork's own origin
    git("-C", main, "worktree", "add", "-q", "--orphan", "-b", "z", fork)
    git("-C", fork, "config", "--worktree", "remote.origin.url", "company:me/lib.git")
    git("-C", main, "config", "url.https://gitlab.example/.insteadOf", "company:")
    git("-C", main, "config", "--worktree", "--add", "remote.origin.url",
        "https://gitlab.example/team/pull/other.git")  # a second URL: the PR names the first
    git("-C", main, "config", "url.https://mirror.example/.insteadOf", "https://gitlab.example/")
    assert git("-C", main, "remote", "get-url", "origin").startswith("https://mirror.example/")
    assert git("-C", fork, "remote", "get-url", "origin") != git("-C", main, "remote",
                                                                   "get-url", "origin")
    entry(tmp_path, "claude", "fork", cwd=str(fork), typed=1, branches=["z"])
    entry(tmp_path, "claude", "gone", cwd="/srv/removed/wt-4", typed=1, branches=["z"],
          prs=["https://gitlab.example/team/pull/lib/pull/2"])
    entry(tmp_path, "claude", "gone2", cwd="/srv/removed/wt-5", typed=1, branches=["z"],
          prs=["https://gitlab.example/me/lib/pull/7"])  # the fork's, as rewritten
    _, nodes = history_graph.sessions(7)
    assert [n["repo"] for n in nodes] == ["lib", "lib", "lib"]
    assert set(history_graph._edges(nodes)) == {
        ("claude:/fork", "claude:/gone"), ("claude:/fork", "claude:/gone2"),
        ("claude:/gone", "claude:/gone2")}


def test_only_a_pr_link_loses_its_pull_number():
    for clone in ("https://gitlab.example/services/pull/123.git",
                  "https://gitlab.example/services/pull/123"):
        assert history_graph._remote(clone)[2] == "123"
    assert history_graph._remote("https://gitlab.example/services/pull/123/pull/4",
                                 pr=True)[1:] == ("services/pull", "123")


def test_graph_hands_the_app_each_session_with_its_repo_parent_and_links(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(agent_history, "binary", lambda: None)  # never index real sessions
    fake_index(tmp_path)
    g = json.loads(json.dumps(history_graph.graph(7)))  # it travels as JSON
    sessions = g["sessions"]
    # 12 sessions + 12 subagents + one circle per branch for its review runs and their
    # subagents + one for the temp-folder run; a folded circle counts each run.
    assert len(sessions) == 12 + 12 + 12 + 1
    assert sum(s["runs"] for s in sessions) == 51
    assert {s["repo"] for s in sessions} <= {*REPOS, "temp folders"}
    started = [s for s in sessions if s["parent"] >= 0]
    assert len(started) == 12 and all(sessions[s["parent"]]["steered"] for s in started)
    assert g["links"] and all(0 <= i < len(sessions) for link in g["links"] for i in link)
    assert sum(s["steered"] for s in sessions) == 12
    assert all(s["last"] > 0 and s["tool"] for s in sessions)


def test_a_sessions_account_is_its_config_dir_and_never_more(tmp_path, monkeypatch):
    monkeypatch.setattr(history_graph.Path, "home", lambda: tmp_path)
    def account(harness, source):
        return history_graph._account({"harness": harness, "source": source})[0]
    assert account("claude", str(tmp_path / ".claude-work/projects/w/1.jsonl")) == "claude-work"
    assert account("codex", str(tmp_path / ".codex/sessions/2026/12/01/r.jsonl")) == "codex"
    assert account("claude", "/srv/accounts/first/projects/p/1.jsonl") == "accounts-first"
    assert account("codex", "/srv/one/codex/sessions/2026/12/01/r.jsonl") == "one-codex"
    assert account("codex", "/srv/two/codex/sessions/2026/12/01/r.jsonl") == "two-codex"
    assert account("opencode", str(tmp_path / ".local/share/opencode/db")) == "opencode"
    assert account("claude", "/srv/example-org/elsewhere.jsonl") == "claude"
    assert account("opencode", ["shared"]) == "opencode"
    assert account("omp", str(tmp_path / ".omp-work/agent/sessions/s.jsonl")) == "omp-work"
    work = history_graph._account(
        {"harness": "claude", "source": str(tmp_path / ".claude-work/projects/w/1.jsonl")})
    assert work[1] == str(tmp_path / ".claude-work")  # the dir the app's account filter matches


def test_headless_runs_on_a_branch_fold_into_one_circle_per_tool(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(agent_history, "binary", lambda: None)
    cwd = "/srv/example-org/w"
    entry(tmp_path, "codex", "cx", entrypoint="exec", cwd=cwd, branches=["review"], ran=2)
    entry(tmp_path, "claude", "cl", entrypoint="sdk-cli", cwd=cwd, branches=["review"], ran=2)
    entry(tmp_path, "claude", "kid", parent="cl", cwd=cwd)
    app = history_graph.graph(7)["sessions"]
    assert sorted((s["tool"], s["runs"]) for s in app) == [("claude", 2), ("codex", 1)]


def test_a_session_open_in_a_pane_carries_its_cost_and_no_other_does(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(agent_history, "binary", lambda: None)
    sid = "0b5e2c1a-1111-4222-8333-944455556666"
    entry(tmp_path, "claude", sid, cwd="/srv/example-org/w", typed=2)
    entry(tmp_path, "claude", "closedx", cwd="/srv/example-org/w", typed=2)
    assert history_graph.dollars("$0.09 (+$0.18) (sub)") == pytest.approx(0.27)
    assert history_graph.dollars("") is None
    thread = "01a2ae7d-13bd-7270-bbfa-33cfb92cb73f"
    costs = history_graph.pane_costs([
        {"turn": f"{sid}.jsonl:abc", "cost": "$1,204.50"},
        {"turn": f"rollout-2026-12-25T10-36-02-{thread}_0001.jsonl:abc", "cost": "$2"},  # resumed
        {"turn": "transcript.jsonl:abc", "cost": "$3"}, {"turn": "f00d", "cost": "$4"},
        {"turn": f"{sid}.jsonl:abc", "cost": "$" + "9" * 310}])
    assert costs == {sid: 1204.5, thread: 2.0}  # no session id, or no finite cost, names nothing
    sessions = history_graph.graph(7, costs)["sessions"]
    assert sorted(s.get("cost", -1) for s in sessions) == [-1, 1204.5]  # none, never $0


def test_a_day_reaches_back_to_your_thirtieth_latest_session_and_other_ranges_stay_exact(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(history_graph, "_RECONCILED", [float("inf")])  # no reconcile
    for i in range(40):  # one you typed into every 3 hours, with a headless run beside each
        entry(tmp_path, "claude", f"s{i}x", age=3 * i + 1, typed=1, cwd="/srv/example-org/w")
        entry(tmp_path, "codex", f"r{i}x", age=3 * i + 1, entrypoint="exec", ran=1)
    g = history_graph.graph(1)
    back = (datetime.now(UTC).timestamp() - g["since"]) / 3600
    assert 3 * 29 + 1 <= back < 3 * 29 + 1.1  # the 30th: not its headless neighbour
    assert sum(s["steered"] for s in g["sessions"]) == 30
    three = history_graph.graph(3)
    assert sum(s["steered"] for s in three["sessions"]) == 24 and "since" not in three


def test_a_stale_index_is_reconciled_in_the_background_one_run_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(history_graph, "_RECONCILED", [0.0])
    monkeypatch.setattr(history_graph, "_RECONCILING", threading.Lock())  # not an earlier test's
    started, done, runs = threading.Event(), threading.Event(), []
    def slow(home):
        runs.append(home)
        started.set()
        done.wait(10)
    monkeypatch.setattr(agent_history, "reconcile", slow)
    monkeypatch.setattr(history_graph.accounts, "codex_homes", list)
    entry(tmp_path, "claude", "s1x", typed=1, cwd="/srv/example-org/w")
    g = history_graph.graph(7)  # answered while it still runs, and says so
    assert len(g["sessions"]) == 1 and g["refreshing"]
    assert started.wait(5) and history_graph._RECONCILING.locked()
    reply = Response()  # the app hears it in a header, so an unchanged body stays the same
    assert "refreshing" not in server.get_history_graph(reply, 7) and reply.headers["X-Refreshing"]
    history_graph._RECONCILED[0] = 0.0  # even due again, a second run waits for the first
    history_graph.graph(7)
    done.set()
    for _ in range(100):
        if not history_graph._RECONCILING.locked():
            break
        time.sleep(0.05)
    assert not history_graph._RECONCILING.locked() and runs == [None]
    history_graph._RECONCILED[0] = time.time()
    assert "refreshing" not in history_graph.graph(7)
