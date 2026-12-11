"""Side-by-side runs (docs/design/side-by-side.md) against throwaway repositories and a
private tmux server. The agents are shell one-liners: what they do to files is the test's."""

import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T
from openbus import side_by_side as sbs
from tests.test_new_session import audits, pytestmark, sock  # noqa: F401  (fixtures, no-tmux skip)

WHO = ["-c", "user.name=Ada", "-c", "user.email=ada@example.org"]


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *WHO, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def agent(icon, script, **more):
    """A launcher whose command runs `script`, then stays open as an agent does."""
    return {"label": icon.title(), "icon": icon,
            "command": f"sh -c '{script}; exec sleep 60' agent", **more}


@pytest.fixture
def repo(tmp_path, monkeypatch, sock):  # noqa: F811
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(T, "pane_pid", lambda p: T._run(
        ["display-message", "-p", "-t", p, "#{pane_pid}"]).strip() or None)
    path = tmp_path / "bakery"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "loaf.txt").write_text("flour\nwater\n")
    (path / ".gitignore").write_text("*.log\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "First loaf")
    return path


@pytest.fixture
def client(repo, monkeypatch):
    class Watcher:
        states, dropped = [], set()
        def request_reparse(self, _pane): pass
        def drop_panes(self, panes): self.dropped |= panes
    monkeypatch.setattr(S.app.state, "watcher", Watcher(), raising=False)
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        agent("codex", 'echo "$@" > args.txt; echo salt >> loaf.txt', models=["small", "large"]),
        agent("claude", "echo rye > rye.txt; echo noise > run.log"),
        {"label": "Shell", "icon": "shell", "command": "sh"}]))
    return TestClient(S.app)


def start(client, repo, *entries, prompt="Add salt"):
    return client.post("/api/side-by-side", json={
        "cwd": str(repo), "prompt": prompt,
        "entries": [{"launcher": label, "model": model} for label, model in entries]})


def until(check, wait=5):
    end = time.monotonic() + wait
    while not (got := check()) and time.monotonic() < end:
        time.sleep(0.05)
    return got


def started(client, repo, *entries):
    run = start(client, repo, *entries).json()
    assert until(lambda: all(sbs.facts(run, n)["files"] for n in range(len(entries))))
    return run


def test_one_harness_twice_with_two_models_each_in_its_own_worktree(client, repo):
    base = git(repo, "rev-parse", "HEAD")
    run = started(client, repo, ("Codex", "small"), ("Codex", "large"))
    trees = [Path(e["worktree"]) for e in run["entries"]]
    assert len(set(trees)) == 2
    for tree, model in zip(trees, ("small", "large"), strict=True):
        assert git(tree, "rev-parse", "HEAD") == run["base"] == base
        sent = (tree / "args.txt").read_text()
        assert sent.startswith(f"--model {model} Add salt\n")
        assert "Do not push" in sent
    assert git(repo, "status", "--porcelain") == ""  # the user's checkout is untouched
    assert sbs.get(run["id"])["prompt"] == "Add salt"  # from disk, as a restart reads it


def test_a_prompt_is_one_argument_no_shell_reads(client, repo, tmp_path):
    run = start(client, repo, ("Codex", None), ("Claude", None),
                prompt=f"'; touch {tmp_path}/owned; $(touch {tmp_path}/owned)").json()
    assert until(lambda: sbs.facts(run, 0)["files"])
    assert not (tmp_path / "owned").exists()


def test_facts_count_uncommitted_and_new_files_and_leave_git_alone(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree = run["entries"][1]["worktree"]
    before = git(tree, "status", "--porcelain"), git(repo, "count-objects")
    facts = client.get(f"/api/side-by-side/{run['id']}/1").json()
    assert facts["files"] == [{"path": "rye.txt", "added": 1, "removed": 0}]  # run.log is ignored
    assert "+rye" in facts["diff"]
    assert (facts["commits"], facts["uncommitted"]) == (0, 1)
    assert (git(tree, "status", "--porcelain"), git(repo, "count-objects")) == before


def test_an_agent_that_changed_nothing_shows_nothing(client, repo, monkeypatch):
    idle = [agent("codex", "true"), agent("claude", "true")]
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps(idle))
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    assert client.get(f"/api/side-by-side/{run['id']}/0").json()["files"] == []


def test_discard_closes_only_its_own_window_and_keeps_the_work_on_the_branch(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    url, (kept, gone) = f"/api/side-by-side/{run['id']}", run["entries"]
    assert client.post(f"{url}/discard", json={"entry": 1}).status_code == 409  # nothing picked yet
    assert client.post(f"{url}/pick", json={"entry": 0}).json()["pick"] == 0
    assert client.post(f"{url}/discard", json={"entry": 0}).status_code == 409  # the pick
    split = T._run(["split-window", "-d", "-P", "-F", "#{pane_id}", "-c", "/", "-t", gone["pane"],
                    "sleep 60"]).strip()  # the user's own, beside the agent
    assert client.post(f"{url}/discard", json={"entry": 1}).status_code == 200
    assert {p.id for p in T.list_panes()} == {kept["pane"], split}
    assert not Path(gone["worktree"]).exists()
    assert git(repo, "show", f"{gone['branch']}:rye.txt") == "rye"
    assert (Path(kept["worktree"]) / "args.txt").exists()
    facts = client.get(f"{url}/1").json()  # still readable, from the branch
    assert [f["path"] for f in facts["files"]] == ["rye.txt"]
    assert client.post(f"{url}/pick", json={"entry": 1}).status_code == 409
    assert client.post(f"{url}/discard", json={"entry": 1}).status_code == 200  # a second tap


def test_picking_none_lets_every_one_go(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    url = f"/api/side-by-side/{run['id']}"
    client.post(f"{url}/pick", json={"entry": -1})
    for n in (0, 1):
        assert client.post(f"{url}/discard", json={"entry": n}).status_code == 200
    assert len(git(repo, "branch", "--list", "side-by-side/*").splitlines()) == 2


def test_discard_keeps_commits_the_agent_made_on_either_branch(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree, branch = (run["entries"][1][k] for k in ("worktree", "branch"))
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "Rye")
    git(tree, "switch", "-qc", "elsewhere", run["base"])
    (Path(tree) / "oats.txt").write_text("oats\n")
    sbs.pick(run["id"], 0)
    sbs.discard(run["id"], 1)
    assert git(repo, "show", f"{branch}:oats.txt") == "oats"
    assert "Rye" in git(repo, "log", "--format=%s", branch)


def test_discard_refuses_rather_than_lose_work_it_cannot_keep(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree = Path(run["entries"][1]["worktree"])
    (tree / ".git").unlink()
    sbs.pick(run["id"], 0)
    answer = client.post(f"/api/side-by-side/{run['id']}/discard", json={"entry": 1})
    assert answer.status_code == 409
    assert (tree / "rye.txt").exists()


def test_discard_waits_for_what_the_agent_left_running(client, repo, monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree = run["entries"][1]["worktree"]
    sbs.pick(run["id"], 0)
    monkeypatch.setattr(sbs._quiet, "__defaults__", (0.3,))
    with subprocess.Popen(["sleep", "60"], cwd=tree) as left:
        answer = client.post(f"/api/side-by-side/{run['id']}/discard", json={"entry": 1})
        left.kill()
    assert (answer.status_code, "sleep is still running" in answer.json()["detail"]) == (409, True)
    assert Path(tree).exists()
    sbs.discard(run["id"], 1)
    assert not Path(tree).exists()


def test_hooks_never_see_the_daemons_keys(client, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "invented")
    hook = repo / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\nenv > {tmp_path}/seen\n")
    hook.chmod(0o755)
    start(client, repo, ("Codex", None), ("Claude", None))
    assert "OPENAI_API_KEY" not in (tmp_path / "seen").read_text()


def test_an_entry_that_did_not_start_can_be_discarded(client, repo, monkeypatch):
    real = sbs.live.open_window

    def second_fails(name, *args, **kw):
        if name == "Claude":
            raise OSError("no window")
        return real(name, *args, **kw)
    monkeypatch.setattr(sbs.live, "open_window", second_fails)
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    assert "did not open" in run["entries"][1]["error"]
    sbs.pick(run["id"], 0)
    sbs.discard(run["id"], 1)
    assert not Path(run["entries"][1]["worktree"]).exists()


def test_discard_refuses_a_repository_inside_the_worktree(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    inner = Path(run["entries"][1]["worktree"]) / "vendor"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "oven.txt").write_text("hot\n")
    git(inner, "add", "-A")
    git(inner, "commit", "-qm", "Oven")
    sbs.pick(run["id"], 0)
    with pytest.raises(ValueError, match="vendor is a repository of its own"):
        sbs.discard(run["id"], 1)
    assert (inner / "oven.txt").exists()


def test_a_run_outlives_the_worktree_it_started_from(client, repo, tmp_path):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked))
    run = started(client, linked, ("Codex", None), ("Claude", None))
    git(repo, "worktree", "remove", str(linked))
    sbs.pick(run["id"], 0)
    sbs.discard(run["id"], 1)
    assert [f["path"] for f in sbs.facts(sbs.get(run["id"]), 1)["files"]] == ["rye.txt"]


def test_only_the_user_can_read_the_record_and_the_copies(client, repo):
    start(client, repo, ("Codex", None), ("Claude", None))
    assert sbs.root().stat().st_mode & 0o077 == 0
    assert sbs.store().parent == sbs.root()


def test_a_reused_pane_id_is_never_closed(client, repo, monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    sbs.pick(run["id"], 0)
    sbs.change(run["id"], lambda r: r["entries"][1].update(birth="1"))
    monkeypatch.setattr(sbs._quiet, "__defaults__", (0.3,))
    with pytest.raises(ValueError, match="still running in its folder"):
        sbs.discard(run["id"], 1)
    assert len(T.list_panes()) == 2


def test_a_failed_worktree_undoes_the_run(client, repo, monkeypatch):
    real = sbs._git

    def fails_second(cwd, *args, env=None):
        if args[:2] == ("worktree", "add") and args[3].endswith("2-claude"):
            raise ValueError("disk full")
        return real(cwd, *args, env=env)
    monkeypatch.setattr(sbs, "_git", fails_second)
    undone(client, repo, "disk full")


def test_a_failed_record_undoes_the_run(client, repo, monkeypatch):
    def full(*_args):
        raise OSError("disk full")
    monkeypatch.setattr(sbs.scratch, "save", full)
    undone(client, repo, "disk full")


def undone(client, repo, why):
    answer = start(client, repo, ("Codex", None), ("Claude", None))
    assert (answer.status_code, answer.json()["detail"]) == (409, why)
    assert sbs.runs() == []
    assert git(repo, "branch", "--format=%(refname:short)") == "main"
    assert not T.server_running()


@pytest.mark.parametrize(("entries", "status"), [
    ([("Codex", None)], 422), ([("Codex", None)] * 5, 422),
    ([("Codex", None), ("Shell", None)], 400),
    ([("Codex", None), ("Nobody", None)], 404), ([("Codex", "huge"), ("Claude", None)], 422)])
def test_refused_entries_start_nothing(client, repo, entries, status):
    assert start(client, repo, *entries).status_code == status
    assert sbs.runs() == []


def test_source_says_what_the_worktrees_will_not_have(client, repo, tmp_path):
    (repo / "loaf.txt").write_text("flour\n")
    got = client.get("/api/side-by-side/source", params={"cwd": str(repo)}).json()
    assert (got["from"], got["uncommitted"]) == ("main", 1)
    (tmp_path / "plain").mkdir()
    assert client.get("/api/side-by-side/source",
                      params={"cwd": str(tmp_path / "plain")}).status_code == 422


def test_models_are_those_of_the_session_the_run_opens_in(repo, tmp_path):
    whose = tmp_path / "whose"
    whose.write_text('#!/bin/sh\necho "model-of-$CODEX_HOME"\n')
    os.chmod(whose, 0o755)
    (repo / "src").mkdir()
    for session, folder in (("attic", "/"), ("bakery", str(repo))):  # attic is listed first
        T.new_session(session, folder, "sleep 60")
        T.set_env("CODEX_HOME", session, session)
    for asked in (repo, repo / "src"):  # a folder inside it opens in the same one
        assert sbs.models({"icon": "codex", "command": str(whose)}, str(asked)) == [
            "model-of-bakery"]


def test_models_include_those_the_repository_configures(repo, tmp_path):
    local = tmp_path / "local"
    local.write_text("#!/bin/sh\necho shared\ncat project-models 2>/dev/null\nexit 0\n")
    os.chmod(local, 0o755)
    (repo / "project-models").write_text("only-here\n")
    (repo / "src").mkdir()
    entry = {"icon": "opencode", "command": str(local)}
    T.new_session("bakery", "/", "sleep 60")
    for folder, listed in ((repo, ["shared", "only-here"]), (repo / "src", ["shared", "only-here"]),
                           (tmp_path, ["shared"])):  # each its own list, never another's cached
        assert sbs.models(entry, str(folder)) == listed


def test_a_finished_turn_is_in_the_very_next_listing(client, repo):
    """The phone asks as soon as it sees the turn end, and may not ask again."""
    e = started(client, repo, ("Codex", None), ("Claude", None))["entries"][0]
    pane = {"pane_id": e["pane"], "birth": e["birth"]}
    S.app.state.watcher.states = [pane | {"activity": "running", "state_since": 60.0}]
    client.get("/api/side-by-side")
    S.app.state.watcher.states = [pane | {"activity": "idle", "state_since": 90.0}]
    assert client.get("/api/side-by-side").json()["runs"][0]["entries"][0]["finished"] == 90.0


def test_first_turn_end_model_and_cost_are_noted_once(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    e = run["entries"][0]
    pane = {"pane_id": e["pane"], "birth": e["birth"], "activity": "idle", "state_since": 50.0}
    sbs.change(run["id"], lambda r: r["entries"][1].update(server="an earlier one"))
    other = pane | {k: run["entries"][1][v] for k, v in (("pane_id", "pane"), ("birth", "birth"))}
    sbs.observe([other | {"activity": "running", "model": "Someone else's"}])
    assert "ran" not in sbs.get(run["id"])["entries"][1]
    sbs.observe([pane])  # idle before it ever worked: not a finish
    assert "finished" not in sbs.get(run["id"])["entries"][0]
    sbs.observe([pane | {"activity": "waiting"}])  # a trust prompt, before the turn
    sbs.observe([pane | {"activity": "running", "state_since": 60.0, "model": "Large 2",
                         "cost": "$0.12"}])
    sbs.observe([pane | {"activity": "waiting", "waiting_on": "external"}])  # CI, not the user
    sbs.observe([pane | {"state_since": 90.0}])
    sbs.observe([pane | {"activity": "running"}])
    sbs.observe([pane | {"state_since": 400.0}])
    got = sbs.get(run["id"])["entries"][0]
    assert (got["began"], got["finished"], got.get("asked")) == (60.0, 90.0, None)
    assert (got["ran"], got["cost"]) == ("Large 2", "$0.12")
    assert "finished" not in sbs.get(run["id"])["entries"][1]


def test_models_come_from_the_agent_or_the_configuration(sock, tmp_path, monkeypatch):  # noqa: F811
    lines = tmp_path / "lines"
    lines.write_text("#!/bin/sh\necho 'Fetching models...'\n"
                     "printf 'bread-1\\tBread One\\ncake-2\\n'\n")
    catalog = tmp_path / "catalog"
    catalog.write_text("""#!/bin/sh
echo '{"models":[{"slug":"a","visibility":"list"},{"slug":"b","visibility":"hide"}]}'\n""")
    for f in (lines, catalog):
        os.chmod(f, 0o755)
    listed = lambda icon, cmd, **more: sbs.models(  # noqa: E731
        {"icon": icon, "command": str(cmd), **more}, "/")
    assert listed("opencode", lines) == ["bread-1", "cake-2"]
    assert listed("codex", catalog) == ["a"]
    assert listed("codex", catalog, models=["mine"]) == ["mine"]
    assert listed("claude", lines) == []
    whose = tmp_path / "whose"
    whose.write_text('#!/bin/sh\necho "model-of-$CODEX_HOME"\n')
    os.chmod(whose, 0o755)
    T.new_session("bakery", "/", "sleep 60")
    for home in ("one", "two"):  # the session's account, and its own cached list
        T.set_env("CODEX_HOME", home, "bakery")
        assert listed("codex", whose) == [f"model-of-{home}"]
