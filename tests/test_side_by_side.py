"""Side-by-side runs (docs/design/side-by-side.md) against throwaway repositories and a
private tmux server. The agents are shell one-liners: what they do to files is the test's."""

import functools
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T
from openbus import side_by_side as sbs
from openbus.history import History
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
def client(repo, tmp_path, monkeypatch):
    class Watcher:
        states, dropped, nudges = [], set(), 0
        def nudge(self): self.nudges += 1
        def request_reparse(self, _pane): pass
        def drop_panes(self, panes): self.dropped |= panes
        def digest(self): return []
    monkeypatch.setattr(S.app.state, "watcher", Watcher(), raising=False)
    monkeypatch.setenv("TMUXRC_AGENT_HISTORY", "/nonexistent")  # never this machine's sessions
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "agent-history"))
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
    assert until(lambda: all(sbs.facts(run, n)["uncommitted"] for n in range(len(entries))))
    return run


def test_one_harness_twice_with_two_models_each_in_its_own_worktree(client, repo):
    base = git(repo, "rev-parse", "HEAD")
    run = started(client, repo, ("Codex", "small"), ("Codex", "large"))
    trees = [Path(e["worktree"]) for e in run["entries"]]
    assert len(set(trees)) == 2
    for tree, model in zip(trees, ("small", "large"), strict=True):
        assert git(tree, "rev-parse", "HEAD") == run["base"] == base
        sent = (tree / "args.txt").read_text()
        assert sent.startswith(f"--model {model} Task:\n\nAdd salt\n")
        assert "Do not push" in sent
    assert git(repo, "status", "--porcelain") == ""  # the user's checkout is untouched
    assert sbs.get(run["id"])["prompt"] == "Add salt"  # from disk, as a restart reads it


@pytest.fixture
def scratch_dir(tmp_path, monkeypatch):
    (tmp_path / "scratch").mkdir()
    monkeypatch.setenv("TMUXRC_SCRATCH_DIR", str(tmp_path / "scratch"))
    return tmp_path / "scratch"


def page(folder, at=0, **meta):
    """A scratch page made `at` seconds from now, its time written with an offset."""
    folder.mkdir()
    made = datetime.now(timezone(timedelta(hours=-8))) + timedelta(seconds=at)
    (folder / "meta.json").write_text(json.dumps({"created": made.isoformat(), **meta}))
    (folder / "index.md").write_text(f"# {folder.name}\n")


def cards(client):
    return client.get("/api/side-by-side").json()["runs"][0]["entries"]


def spoke(tmp_path, entry, *said):
    """A transcript of this entry's agent, indexed as agent-history indexes one."""
    source = tmp_path / f"{entry['icon']}.jsonl"
    source.write_text("".join(json.dumps(
        {"type": "event_msg", "payload": {"type": who, "message": text}}) + "\n"
        for text in said for who in ("user_message", "agent_message")))
    index = tmp_path / "agent-history" / "index" / entry["icon"]
    index.mkdir(parents=True)
    for n, start in enumerate(("2026-01-02T03:04:05Z", "2026-01-03T03:04:05Z")):
        (index / f"{n}.md").write_text("---\n" + "".join(
            f"{k}: {json.dumps(v)}\n" for k, v in {
                "harness": entry["icon"], "session_id": str(n), "cwd": entry["worktree"],
                "source": str(source) if n == 0 else "/a/later/one", "started": start}.items())
            + "---\n")


def test_each_agent_is_asked_for_a_report_its_card_then_shows(client, repo, scratch_dir):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    folder = sbs.report(run["entries"][0])
    assert folder.name == run["entries"][0]["branch"]  # one per run and entry
    sent = (Path(run["entries"][0]["worktree"]) / "args.txt").read_text()
    assert f"scratch page in {folder}/." in sent
    listed = cards(client)[0]
    assert listed["pages"] == []
    assert listed["ask"] == sbs.REPORT.strip().format(folder=folder)  # for an agent never asked
    page(folder, title="Salted", pane="%1")
    card, = cards(client)[0]["pages"]
    assert (card["title"], card["href"], card["pending"]) == ("Salted", f"{folder.name}/", False)


def test_a_page_with_no_thumbnail_is_handed_over_to_be_shot(client, repo, scratch_dir):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    folders, asked = [sbs.report(e) for e in run["entries"]], []
    for folder in folders:  # landed whole, and dated wrongly: no news to the push scan
        page(folder, -40000)
    (folders[1] / "thumb.webp").write_bytes(b"shot")
    sbs.listing(shoot=lambda pages: asked.extend(p["name"] for p in pages))
    assert asked == [folders[0].name]


def test_an_older_runs_report_folder_is_one_scratch_serves(scratch_dir):
    assert sbs.report({"branch": "side-by-side/1a2b/1-codex"}) == (
        scratch_dir / "side-by-side-1a2b-1-codex")


def test_a_card_shows_every_page_its_pane_made_and_no_other(client, repo, scratch_dir,
                                                            monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    e = run["entries"][1]
    here = f"{e['server']}:99"  # as a gallery notes it: the server, and when it started
    page(scratch_dir / "rye-tasting", 5, pane=e["pane"], server=here, title="Tasting",
         description="Four loaves, side by side.")
    page(scratch_dir / "rye-draft", 3, pane=e["pane"])  # no server noted yet: today's
    page(scratch_dir / "oats", -3600, pane=e["pane"], server=here)  # before the run
    page(scratch_dir / "barley", 5, pane=e["pane"], server="another:1:2")  # its id, elsewhere
    page(scratch_dir / "spelt", 5, pane="%999", server=here)
    os.utime(scratch_dir / "rye-draft" / "index.md", (1, 1))
    before = sbs.stamp()
    sbs.observe([])
    assert sbs.stamp() != before
    page(sbs.report(e), pane=e["pane"], title="Report")
    codex, claude = cards(client)
    assert [p["title"] for p in claude["pages"]] == ["Report", "Tasting", "rye-draft"]
    assert claude["pages"][1]["description"] == "Four loaves, side by side."
    assert codex["pages"] == []
    # The next server hands out the same ids: what was made is kept, and nothing new is its.
    monkeypatch.setattr(T, "server_uid", lambda **_: "next:1")
    page(scratch_dir / "millet", 9, pane=e["pane"])
    sbs.observe([])
    assert len(cards(client)[1]["pages"]) == 3
    picked = client.post(f"/api/side-by-side/{run['id']}/pick", json={"entry": 1}).json()
    assert picked["entries"] == cards(client)  # a tap's answer is drawn as the list is


def test_a_codex_agents_pages_are_those_it_links_to(client, repo, scratch_dir, tmp_path):
    # Every Codex session's pages name one pane, so its own is no evidence.
    run = started(client, repo, ("Codex", None), ("Claude", None))
    codex, claude = run["entries"]
    page(scratch_dir / "salt", 2, pane="%77")
    page(scratch_dir / "salt-2", 4, pane="%77")
    page(scratch_dir / "salt-3", 4, pane=codex["pane"])  # another session's
    page(scratch_dir / "rye", 4, pane=claude["pane"])
    page(scratch_dir / "salt notes", 4, pane="%77")
    page(scratch_dir / "kitchen-rules", -30, pane="%77")  # it only cites this one
    link = "[See it](https://host.example/scratch/{}/)"
    spoke(tmp_path, codex, link.format("salt"),
          f"{link.format('salt-2')} next to {link.format('rye')}, "
          f"{link.format('salt%20notes')} and {link.format('kitchen-rules')}")
    sbs.observe([{"pane_id": codex["pane"], "birth": codex["birth"], "activity": "running"}])
    assert cards(client)[0]["pages"] == []  # read once its turn ends
    sbs.observe([])
    assert {p["title"] for p in cards(client)[0]["pages"]} == {"salt", "salt-2", "salt notes"}
    assert [p["title"] for p in cards(client)[1]["pages"]] == ["rye"]


def test_a_link_early_in_a_long_codex_reply_still_counts(client, repo, scratch_dir, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    page(scratch_dir / "salt", 2, pane="%77")
    spoke(tmp_path, run["entries"][0], "[See it](https://host.example/scratch/salt/)"
          + " and more about salt." * 400)
    sbs.observe([])
    assert [p["title"] for p in cards(client)[0]["pages"]] == ["salt"]


def test_a_name_another_folder_took_is_not_the_agents_page(client, repo, scratch_dir):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    for name in ("rye", "rolls"):
        page(scratch_dir / name, 2, pane=run["entries"][1]["pane"])
    sbs.observe([])
    assert len(cards(client)[1]["pages"]) == 2
    before = sbs.stamp()
    (scratch_dir / "rye").rename(scratch_dir.parent / "archived")
    assert sbs.stamp() != before  # gone, though no newest time moved
    page(scratch_dir / "rye", 4, pane="%999")
    sbs.observe([])
    assert [p["title"] for p in cards(client)[1]["pages"]] == ["rolls"]


def test_a_codex_link_never_credits_a_later_page_of_that_name(client, repo, scratch_dir, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    page(scratch_dir / "salt", 2, pane="%77")
    spoke(tmp_path, run["entries"][0], "[See it](https://host.example/scratch/salt/)")
    sbs.observe([])
    assert len(cards(client)[0]["pages"]) == 1
    (scratch_dir / "salt").rename(scratch_dir.parent / "archived")
    page(scratch_dir / "salt", 9, pane="%77")  # another session's
    sbs.observe([])
    assert cards(client)[0]["pages"] == []


def test_a_report_that_cannot_be_read_stops_nothing_else(client, repo, scratch_dir):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    folder = sbs.report(run["entries"][0])
    page(folder, title="Salted")
    before = sbs.stamp()
    folder.chmod(0)
    try:
        assert sbs.stamp() not in ("", before)
    finally:
        folder.chmod(0o700)


def test_a_report_its_agent_never_finished_gives_way_to_its_message(client, repo, scratch_dir,
                                                                    tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    spoke(tmp_path, run["entries"][1], "The rye is in.")
    folder = sbs.report(run["entries"][1])
    page(folder, pane=run["entries"][1]["pane"], title="Rye, reported")
    (folder / "index.md").unlink()
    sbs.observe([])
    S.app.state.watcher.states = [{"pane_id": run["entries"][1]["pane"], "activity": "running",
                                   "birth": run["entries"][1]["birth"]}]
    coming = cards(client)[1]
    assert (coming["pages"][0]["pending"], coming["reply"]) == (True, "The rye is in.")
    S.app.state.watcher.states = []  # its window closed with the page unwritten
    left = cards(client)[1]
    assert (left["pages"], left["reply"]) == ([], "The rye is in.")
    assert left["ask"]


def test_a_codex_session_is_looked_for_in_every_account(client, repo, monkeypatch):
    homes = []
    monkeypatch.setattr(sbs.accounts, "codex_homes", lambda: ["/home-a", "/home-b"])
    monkeypatch.setattr(sbs.agent_history, "reconcile", homes.append)
    monkeypatch.setattr(sbs.tmux, "show_env", lambda *at: {"CODEX_HOME": "/its-session's"}
                        if at else {})
    # The account it was launched on, which need not be one that is listed.
    monkeypatch.setattr(sbs.plan_usage, "pane_env", lambda _pid, _tool: {"CODEX_HOME": "/its-own"})
    started(client, repo, ("Codex", None), ("Claude", None))
    sbs.observe([])
    sbs.observe([])  # not again at once
    assert homes == ["/its-own", "/its-session's", "/home-a", "/home-b"]


def test_with_no_page_a_card_has_its_agents_closing_message(client, repo, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    spoke(tmp_path, run["entries"][0], "Looking at the dough.", "Salt is in. It tastes **right**.")
    sbs.observe([])
    codex, claude = cards(client)
    assert codex["reply"] == "Salt is in. It tastes **right**."
    assert "source" not in codex
    assert claude["reply"] is None


def test_a_prompt_is_one_argument_no_shell_reads(client, repo, tmp_path):
    run = start(client, repo, ("Codex", None), ("Claude", None),
                prompt=f"'; touch {tmp_path}/owned; $(touch {tmp_path}/owned)").json()
    assert until(lambda: sbs.facts(run, 0)["uncommitted"])
    assert not (tmp_path / "owned").exists()


def test_facts_count_uncommitted_and_new_files_and_leave_git_alone(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree = run["entries"][1]["worktree"]
    before = git(tree, "status", "--porcelain"), git(repo, "count-objects")
    facts = client.post(f"/api/side-by-side/{run['id']}/1", json={}).json()
    assert facts == {"commits": 0, "elsewhere": 0, "uncommitted": 1,  # run.log is ignored
                     "submodules": False, "overlooked": False, "pushable": False,
                     "on": run["entries"][1]["branch"]}
    assert (git(tree, "status", "--porcelain"), git(repo, "count-objects")) == before


def test_an_agent_that_changed_nothing_shows_nothing(client, repo, monkeypatch):
    idle = [agent("codex", "true"), agent("claude", "true")]
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps(idle))
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    assert client.post(f"/api/side-by-side/{run['id']}/0", json={}).json() == {
        "commits": 0, "elsewhere": 0, "uncommitted": 0, "submodules": False,
        "overlooked": False, "pushable": False, "on": run["entries"][0]["branch"]}


def test_discard_closes_only_its_own_pane_and_keeps_the_branch(client, repo):
    run, _ = saved(client, repo)
    sbs.pick(run["id"], None)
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
    facts = client.post(f"{url}/1", json={}).json()  # still readable, from the branch
    assert facts["commits"] == 1
    assert client.post(f"{url}/pick", json={"entry": 1}).status_code == 409
    assert client.post(f"{url}/discard", json={"entry": 1}).status_code == 200  # a second tap


def test_picking_none_lets_every_one_go(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    url = f"/api/side-by-side/{run['id']}"
    client.post(f"{url}/pick", json={"entry": -1})
    for n in (0, 1):
        assert client.post(f"{url}/discard", json={"entry": n}).status_code == 200
    assert len(git(repo, "branch", "--list", "side-by-side-*").splitlines()) == 2


def discarded(run):
    sbs.discard(run["id"], 1)
    return sbs.get(run["id"])["entries"][1]


def saved(client, repo):
    """A run with its first entry picked and its second's work all committed."""
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree = Path(run["entries"][1]["worktree"])
    assert until(lambda: (tree / "run.log").exists())  # its agent's last act
    (tree / "run.log").unlink()
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "Rye")
    sbs.pick(run["id"], 0)
    return run, tree


def merging(tree):
    git(tree, "switch", "-qc", "side", "HEAD~1")
    git(tree, "commit", "-q", "--allow-empty", "-m", "Side")
    git(tree, "merge", "-q", "--no-ff", "--no-commit", "-")


def rebasing(tree):
    subprocess.run(["git", "-C", str(tree), *WHO, "rebase", "-q", "-i", "HEAD~1"], check=True,
                   env={**os.environ, "GIT_SEQUENCE_EDITOR": "sed -i s/^pick/edit/"},
                   capture_output=True)


def detached(tree, *, back=False):
    git(tree, "switch", "-q", "--detach")
    git(tree, "commit", "-q", "--allow-empty", "-m", "Loose")
    if back:  # nothing but HEAD's own log still knows the commit
        git(tree, "switch", "-q", f"side-by-side-{tree.parent.name}-2-claude")


def nested(tree, *, added=False):
    inner = tree / "vendor"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "oven.txt").write_text("hot\n")
    git(inner, "add", "-A")
    git(inner, "commit", "-qm", "Oven")
    if added:  # committed as a gitlink: status is clean, its files are nowhere else
        git(tree, "add", "vendor")
        git(tree, "commit", "-qm", "Vendor")


def bare(tree):
    """A repository with no .git: its own folder is what one holds."""
    git(tree, "init", "-q", "--bare", "oven.git")
    git(tree, "push", "-q", "oven.git", "HEAD:refs/heads/only-here")


def nested_in_tracked(tree):
    (tree / "pantry").mkdir()
    (tree / "pantry/flour.txt").write_text("flour\n")
    git(tree, "add", "-A")
    git(tree, "commit", "-qm", "Pantry")
    git(tree / "pantry", "init", "-q")  # status stays clean: only this folder has its commits
    git(tree / "pantry", "commit", "-q", "--allow-empty", "-m", "Shelf")


def submodule(tree):
    git(tree, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
        str(tree.parents[4] / "bakery"), "oven")
    git(tree, "commit", "-qm", "Oven")


def staged_then_edited(tree):
    (tree / "rye.txt").write_text("staged\n")
    git(tree, "add", "-A")
    (tree / "rye.txt").write_text("rye\n")  # as committed: only the index differs


def overlooked(tree):
    git(tree, "update-index", "--assume-unchanged", "rye.txt")
    (tree / "rye.txt").write_text("hidden from status\n")


def hidden_by_settings(tree):
    git(tree, "config", "status.showUntrackedFiles", "no")
    (tree / "oats.txt").write_text("oats\n")


@pytest.mark.parametrize(("leave", "why"), [
    (staged_then_edited, "uncommitted changes"),
    (lambda t: (t / "rye.txt").write_text("more\n"), "uncommitted changes"),
    (lambda t: (t / "oats.txt").write_text("oats\n"), "uncommitted changes"),
    (lambda t: (t / "run.log").write_text("a run\n"), "files git ignores"),
    (hidden_by_settings, "uncommitted changes"),
    (overlooked, "overlook"),
    (detached, "commits that are on no branch"),
    (functools.partial(detached, back=True), "commits that are on no branch"),
    (merging, "unfinished"),
    (rebasing, "unfinished"),
    (nested, "repository of its own"),
    (bare, "oven.git/ holds a repository"),
    (nested_in_tracked, "pantry/ holds a repository"),
    (functools.partial(nested, added=True), "submodule"),
    (submodule, "submodule"),
    (lambda t: (t / ".git").unlink(), "")],
    ids=["staged", "unstaged", "untracked", "ignored", "hidden", "assumed", "detached", "left",
         "merge", "rebase", "nested", "bare", "nested-tracked", "gitlink", "submodule", "no-git"])
def test_discard_keeps_the_folder_when_anything_is_only_there(client, repo, leave, why):
    run, tree = saved(client, repo)
    leave(tree)
    before = {p: p.read_bytes() for p in tree.rglob("*") if p.is_file()}
    e = discarded(run)
    assert e["discarded"]
    assert why in e["kept"]["why"]
    assert {p: p.read_bytes() for p in tree.rglob("*") if p.is_file()} == before
    assert [p.id for p in T.list_panes()] == [run["entries"][0]["pane"]]  # its agent is closed


def test_discard_removes_a_folder_whose_work_the_repository_has(client, repo):
    """Committed, on another branch, or stashed: all of it is the repository's, not the folder's."""
    run, tree = saved(client, repo)
    (tree / "oats.txt").write_text("oats\n")
    git(tree, "stash", "-u")
    git(tree, "switch", "-qc", "elsewhere")
    git(tree, "commit", "-q", "--allow-empty", "-m", "Elsewhere")
    assert discarded(run)["kept"] is None
    assert not tree.exists()
    assert git(repo, "show", f"{run['entries'][1]['branch']}:rye.txt") == "rye"
    assert git(repo, "log", "-1", "--format=%s", "elsewhere") == "Elsewhere"
    assert git(repo, "show", "stash@{0}^3:oats.txt") == "oats"


def test_a_run_never_touches_a_folder_that_was_there(client, repo, monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    monkeypatch.setattr(sbs.secrets, "token_hex", lambda _n: run["id"])
    assert start(client, repo, ("Codex", None), ("Claude", None)).status_code == 409
    assert all((Path(e["worktree"]) / ".git").exists() for e in run["entries"])
    assert len(sbs.runs()) == 1


def test_discard_keeps_the_folder_while_something_runs_in_it(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    monkeypatch.setattr(sbs._running, "__defaults__", (0.3,))
    with subprocess.Popen(["sleep", "60"], cwd=tree) as left:
        assert discarded(run)["kept"]["why"] == "sleep is still running in it"
        left.kill()
    assert tree.exists()
    assert discarded(run)["kept"] is None  # asked again, it goes
    assert not tree.exists()


def closed(client, repo, picked=0):
    """A run with one picked whose window has closed."""
    run = started(client, repo, ("Codex", "small"), ("Claude", None))
    sbs.pick(run["id"], picked)
    T.kill_pane(run["entries"][picked]["pane"], run["entries"][picked]["birth"])
    sbs._exit_file(run["entries"][picked]).write_text("0\nbye\n")
    return run


def carry_on(client, run, n=0):
    return client.post(f"/api/side-by-side/{run['id']}/continue", json={"entry": n})


def shell(pane):
    """What the pane runs, and where."""
    return T.run("display-message", "-p", "-t", pane,
                 "#{pane_start_command}|#{pane_current_path}|#{session_name}")


def test_continuing_with_an_open_pick_is_its_own_pane(client, repo, audits):  # noqa: F811
    run = started(client, repo, ("Codex", None), ("Claude", None))
    assert carry_on(client, run).json()["detail"] == "Pick it first."
    sbs.pick(run["id"], 0)
    got = carry_on(client, run).json()
    assert (got["pane"], got["how"]) == (run["entries"][0]["pane"], "open")
    assert len(T.list_panes()) == 2
    assert [x for x in audits if x[0] == "side_by_side_continue"] == [
        ("side_by_side_continue", "-", "rejected: Pick it first."),
        ("side_by_side_continue", got["pane"], "ok")]


def test_a_closed_pick_is_resumed_where_it_worked_and_is_the_entrys_again(client, repo,
                                                                          monkeypatch):
    run = closed(client, repo)
    e = run["entries"][0]
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s-1"))
    monkeypatch.setattr(sbs.live, "_resumed", {})
    monkeypatch.setattr(sbs.agent_history, "get", lambda sid: {
        "session_id": sid, "harness": "codex", "cwd": e["worktree"], "title": "Salt",
        "resume_argv": ["codex", "resume", sid]})
    monkeypatch.setattr(sbs.live.accounts, "resume_command",  # a stub, never a real agent
                        lambda entry: ["sh", "-c", "sleep 60", *entry["resume_argv"]])
    assert cards(client)[0]["resumes"] is True
    got = carry_on(client, run).json()
    assert got["how"] == "resumed"
    command, where, session = shell(got["pane"]).split("|")
    assert command == 'sh -c "sleep 60" codex resume s-1 --model small'  # the model it was given
    assert (where, session) == (e["worktree"], "bakery")
    card = got["run"]["entries"][0]
    assert (card["pane"], card["birth"]) == (got["pane"], T.pane_pid(got["pane"]))
    assert "exit" not in card
    assert carry_on(client, run).json()["pane"] == got["pane"]  # a second tap goes there
    assert len(T.list_panes()) == 2


def test_a_session_already_open_elsewhere_is_shown_but_never_the_runs(client, repo,
                                                                      monkeypatch):
    run = closed(client, repo)
    mine, theirs = run["entries"][0], run["entries"][1]["pane"]  # a pane the run did not open
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s-1"))

    async def resume(*_args, **_kw):
        return {"status": "already_running", "pane_id": theirs}
    monkeypatch.setattr(sbs.live, "resume", resume)
    got = carry_on(client, run).json()
    assert (got["pane"], got["how"]) == (theirs, "open")
    assert sbs.get(run["id"])["entries"][0]["pane"] == mine["pane"]  # discarding it spares it


def test_a_window_opened_as_the_pick_moved_on_is_closed_again(client, repo, monkeypatch):
    run = closed(client, repo)
    real = sbs._window

    def meanwhile(*args):  # another phone, as the window opens
        opened = real(*args)
        sbs.pick(run["id"], 1)
        return opened
    monkeypatch.setattr(sbs, "_window", meanwhile)
    assert carry_on(client, run).json()["detail"] == "It is no longer the pick."
    assert [p.id for p in T.list_panes()] == [run["entries"][1]["pane"]]
    assert sbs.get(run["id"])["entries"][0]["pane"] == run["entries"][0]["pane"]


def test_a_pane_tmux_keeps_after_its_agent_left_is_not_open(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    sbs.pick(run["id"], 0)
    e = run["entries"][0]
    T.run("set-option", "-p", "-t", e["pane"], "remain-on-exit", "on")
    os.kill(int(e["birth"]), 9)
    assert until(lambda: T.pane_dead(e["pane"]))
    got = carry_on(client, run).json()
    assert got["how"] == "started"
    assert got["pane"] != e["pane"]


def test_a_continued_agent_that_exits_at_once_says_why(client, repo, tmp_path, monkeypatch):
    run = closed(client, repo)
    real, go = sbs._window, tmp_path / "go"

    def failing(*args):  # over before its window is on record, in a pane tmux keeps
        T.run("set-option", "-g", "remain-on-exit", "on")
        opened = real(*args)
        go.touch()  # not sooner: a dead pane has no pid to be known by
        assert until(lambda: T.pane_dead(opened["pane"]))
        return opened
    monkeypatch.setattr(sbs, "_window", failing)
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([agent(
        "codex", f"until [ -e {go} ]; do sleep 0.05; done; echo no flour; exit 3")]))
    card = carry_on(client, run).json()["run"]["entries"][0]
    assert card["exit"]["code"] == 3
    assert "no flour" in card["exit"]["output"]


def test_a_resumed_codex_threads_new_rollout_is_the_one_read(client, repo, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    day = tmp_path / "codex/sessions" / time.strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    old, new = (day / f"rollout-{n}-t7.jsonl" for n in (1, 2))
    for file, said in ((old, "Salt is in."), (new, "Less salt now.")):
        file.write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "agent_message", "message": said}}) + "\n")
    e = sbs.change(run["id"], lambda r: r["entries"][0].update(
        session="t7", source=str(old)))["entries"][0]
    sbs.observe([{"pane_id": e["pane"], "birth": e["birth"], "activity": "idle"}])
    assert cards(client)[0]["reply"] == "Less salt now."


def test_a_resumed_codex_rollout_is_found_after_its_pane_closed(client, repo, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    day = tmp_path / "codex/sessions" / time.strftime("%Y/%m/%d")
    day.mkdir(parents=True)
    old, new = (day / f"rollout-{n}-t7.jsonl" for n in (1, 2))
    for file, said in ((old, "Salt is in."), (new, "Less salt now.")):
        file.write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "agent_message", "message": said}}) + "\n")
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="t7", source=str(old)))
    sbs.observe([])
    assert sbs.get(run["id"])["entries"][0]["source"] == str(new)


def test_a_state_dir_that_cannot_be_used_leaves_the_panes_alone(client, tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "file"))
    assert sbs.stamp()
    assert sbs.runs() == []


def test_a_pick_with_no_session_gets_a_fresh_agent_in_its_folder(client, repo):
    run = closed(client, repo)
    tree = Path(run["entries"][0]["worktree"])
    (tree / "args.txt").unlink()
    assert cards(client)[0]["resumes"] is False
    got = carry_on(client, run).json()
    assert got["how"] == "started"
    assert until(lambda: (tree / "args.txt").exists()
                 and (tree / "args.txt").read_text()) == "--model small\n"  # and no prompt
    assert sbs.get(run["id"])["entries"][0]["pane"] == got["pane"]


def test_an_antigravity_conversation_is_continued_by_its_folder(client, repo, tmp_path,
                                                                monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        agent("antigravity", 'echo "$@" > args.txt'), agent("claude", "echo rye > rye.txt")]))
    run = started(client, repo, ("Antigravity", None), ("Claude", None))
    e = run["entries"][0]
    kept = tmp_path / ".gemini/antigravity-cli/cache/last_conversations.json"
    kept.parent.mkdir(parents=True)
    kept.write_text(json.dumps({e["worktree"]: "c-7", "/elsewhere": "c-8"}))
    sbs.observe([])
    sbs.pick(run["id"], 0)
    T.kill_pane(e["pane"], e["birth"])
    (Path(e["worktree"]) / "args.txt").unlink()
    assert carry_on(client, run).json()["how"] == "resumed"
    assert until(lambda: (Path(e["worktree"]) / "args.txt").exists()
                 and (Path(e["worktree"]) / "args.txt").read_text()) == "--conversation c-7\n"


def test_what_cannot_be_continued_says_why(client, repo, monkeypatch):
    run = closed(client, repo)
    tree = Path(run["entries"][0]["worktree"])
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s-1"))
    monkeypatch.setattr(sbs.live, "_resumed", {})
    monkeypatch.setattr(sbs.agent_history, "get", lambda _sid: {
        "session_id": "s-1", "running_unknown": True, "cwd": str(tree),
        "resume_argv": ["codex", "resume", "s-1"]})
    answer = carry_on(client, run)
    assert (answer.status_code, answer.json()["detail"]) == (
        409, "Its session could not be resumed: can't tell whether it's already running.")
    tree.rename(tree.with_name("gone"))
    assert "folder is gone" in carry_on(client, run).json()["detail"]
    assert len(T.list_panes()) == 1
    assert carry_on(client, run, 5).status_code == 404


def test_a_branch_is_pushable_where_there_is_a_remote_it_is_not_on(client, repo, tmp_path):
    run, _ = saved(client, repo)
    assert sbs.facts(run, 1)["pushable"] is False
    git(repo, "init", "-q", "--bare", str(tmp_path / "far"))
    git(repo, "remote", "add", "origin", str(tmp_path / "far"))
    assert sbs.facts(run, 1)["pushable"] is True
    git(repo, "push", "-q", "origin", run["entries"][1]["branch"])
    assert sbs.facts(run, 1)["pushable"] is False


def test_hooks_never_see_the_daemons_keys(client, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "invented")
    hook = repo / ".git/hooks/post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\nenv > {tmp_path}/seen\n")
    hook.chmod(0o755)
    start(client, repo, ("Codex", None), ("Claude", None))
    assert "OPENAI_API_KEY" not in (tmp_path / "seen").read_text()


def test_a_branch_named_side_by_side_does_not_block_a_run(client, repo):
    git(repo, "branch", "side-by-side")  # as in any checkout of the branch that added this
    started(client, repo, ("Codex", None), ("Claude", None))


def test_windows_open_in_a_session_named_after_the_repo_not_the_active_one(client, repo, tmp_path):
    T.new_session("elsewhere", str(tmp_path), "sleep 60")
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    panes = {p.id: p.session for p in T.list_panes()}
    assert [panes[e["pane"]] for e in run["entries"]] == ["bakery", "bakery"]
    rooted = T._run(["display-message", "-p", "-t", "bakery:", "#{session_path}"]).strip()
    assert rooted == str(repo)  # a window the user opens there next starts in the repository


def test_a_session_working_in_the_repo_beats_the_one_named_after_it():
    pane = functools.partial(T.Pane, window_index="0", window_name="w", pane_index="0", id="%1",
                             current_command="sh", title="", window_active="1", pane_active="1")
    there = [pane(session="mine", cwd="/src/bakery/oven"), pane(session="bakery", cwd="/tmp")]
    assert sbs.live.session_for(there, "/src/bakery", "bakery") == "mine"
    assert sbs.live.session_for(there[1:], "/src/bakery", "bakery") == "bakery"
    elsewhere = [pane(session="other", cwd="/tmp")]
    assert sbs.live.session_for(elsewhere, "/src/bakery", "bakery") is None


def test_an_entry_that_did_not_start_can_be_discarded(client, repo, monkeypatch):
    real = sbs.live.open_window

    def second_fails(name, *args, **kw):
        if name == "2 Claude":
            raise OSError("no window")
        return real(name, *args, **kw)
    monkeypatch.setattr(sbs.live, "open_window", second_fails)
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    assert "did not open" in run["entries"][1]["error"]
    sbs.pick(run["id"], 0)
    sbs.discard(run["id"], 1)
    assert not Path(run["entries"][1]["worktree"]).exists()


def test_a_run_outlives_the_worktree_it_started_from(client, repo, tmp_path):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked))
    run = started(client, linked, ("Codex", None), ("Claude", None))
    git(repo, "worktree", "remove", str(linked))
    sbs.pick(run["id"], 0)
    sbs.discard(run["id"], 1)
    assert sbs.facts(sbs.get(run["id"]), 1)["uncommitted"] == 1  # its folder kept, still read


def test_only_the_user_can_read_the_record_and_the_copies(client, repo):
    start(client, repo, ("Codex", None), ("Claude", None))
    assert sbs.root().stat().st_mode & 0o077 == 0
    assert sbs.store().parent == sbs.root()


def test_a_reused_pane_id_is_never_closed(client, repo, monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    sbs.pick(run["id"], 0)
    sbs.change(run["id"], lambda r: r["entries"][1].update(birth="1"))
    monkeypatch.setattr(sbs._running, "__defaults__", (0.3,))
    assert "still running" in discarded(run)["kept"]["why"]
    assert len(T.list_panes()) == 2


def test_a_failed_worktree_undoes_the_run(client, repo, monkeypatch):
    real = sbs._git

    def fails_second(cwd, *args, env=None):
        if args[:2] == ("worktree", "add") and args[3].endswith("2-claude"):
            real(cwd, "branch", args[3], args[5])  # as git does, then fails to check out
            raise ValueError("disk full")
        return real(cwd, *args, env=env)
    monkeypatch.setattr(sbs, "_git", fails_second)
    undone(client, repo, "disk full")


def test_an_undo_keeps_a_same_named_branch_with_work(client, repo, monkeypatch):
    monkeypatch.setattr(sbs.secrets, "token_hex", lambda _n: "cafe0001")
    git(repo, "branch", "side-by-side-cafe0001-2-claude")
    git(repo, "commit", "-q", "--allow-empty", "-m", "Older work")
    git(repo, "branch", "-f", "side-by-side-cafe0001-2-claude")
    git(repo, "reset", "-q", "--hard", "HEAD~")
    assert start(client, repo, ("Codex", None), ("Claude", None)).status_code == 409
    assert git(repo, "branch", "--format=%(refname:short)").split() == [
        "main", "side-by-side-cafe0001-2-claude"]


def test_a_failed_record_undoes_the_run(client, repo, monkeypatch):
    def full(*_args):
        raise OSError("disk full")
    monkeypatch.setattr(sbs.scratch, "save", full)
    undone(client, repo, "disk full")


def test_an_agent_the_record_could_not_name_is_closed(client, repo, monkeypatch):
    real, saves = sbs.scratch.save, []

    def third_fails(*args):  # the run, the first window, then the second's
        saves.append(args)
        if len(saves) == 3:
            raise OSError("disk full")
        real(*args)
    monkeypatch.setattr(sbs.scratch, "save", third_fails)
    assert start(client, repo, ("Codex", None), ("Claude", None)).status_code == 409
    run, = sbs.runs()  # still there to look at and discard
    assert [p.id for p in T.list_panes()] == [run["entries"][0]["pane"]]
    assert "pane" not in run["entries"][1]


def test_a_discard_waits_for_the_windows_to_be_on_record(client, repo, monkeypatch):
    real, others = sbs.live.open_window, []

    def meanwhile(*args, **kw):
        if not others:  # another phone, as the first window opens
            run_id = sbs.runs()[0]["id"]
            others.append(threading.Thread(
                target=lambda: (sbs.pick(run_id, 0), sbs.discard(run_id, 1))))
            others[0].start()
            others[0].join(0.5)
        return real(*args, **kw)
    monkeypatch.setattr(sbs.live, "open_window", meanwhile)
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    others[0].join(10)
    assert sbs.get(run["id"])["entries"][1]["discarded"]
    assert [p.id for p in T.list_panes()] == [run["entries"][0]["pane"]]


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
    got = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()
    assert (got["from"], got["uncommitted"]) == ("main", 1)
    (repo / ".env").write_text("A=1\n")
    (repo / ".gitignore").write_text("*.log\n.env\n")
    (repo / "a.log").write_text("a\n")
    (repo / "src").mkdir()
    got = client.post("/api/side-by-side/source", json={"cwd": str(repo / "src")}).json()
    assert (got["repo"], got["inside"]) == (str(repo), "src")
    assert (got["ignored"], got["submodules"]) == ([".env", "a.log"], False)
    (tmp_path / "plain").mkdir()
    for folder in ("plain", "nowhere"):
        answer = client.post("/api/side-by-side/source", json={"cwd": str(tmp_path / folder)})
        assert answer.status_code == 422
        assert answer.json()["detail"] == "That is not a folder in a git repository."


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


def test_the_model_cost_and_headline_an_agent_shows_are_noted(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    e = run["entries"][0]
    pane = {"pane_id": e["pane"], "birth": e["birth"], "activity": "running"}
    sbs.change(run["id"], lambda r: r["entries"][1].update(server="an earlier one"))
    other = pane | {k: run["entries"][1][v] for k, v in (("pane_id", "pane"), ("birth", "birth"))}
    sbs.observe([pane | {"model": "Large 2", "cost": "$0.12", "headline": "Salted the loaf"},
                 other | {"model": "Not its own"}])
    sbs.observe([pane])  # a screen that shows neither takes nothing back
    noted, wrong = sbs.get(run["id"])["entries"]
    assert (noted["ran"], noted["cost"], noted["said"]) == ("Large 2", "$0.12", "Salted the loaf")
    assert "ran" not in wrong


def test_a_run_is_called_what_a_session_is_then_a_page_then_its_prompt(
        client, repo, scratch_dir, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    codex, claude = run["entries"]

    def name():
        return client.get("/api/side-by-side").json()["runs"][0]["name"]
    assert name() == "Add salt"
    page(scratch_dir / claude["branch"], title="Rye, salted")
    assert name() == "Rye, salted"
    pane = {"pane_id": claude["pane"], "birth": claude["birth"]}
    sbs.observe([pane | {"bootstrap_title": "Salt the loaf"}])
    assert name() == "Salt the loaf"
    sbs.observe([pane])  # one that shows none takes nothing back
    sbs.pick(run["id"], 1)
    sbs.observe([pane | {"bootstrap_title": "Open a pull request"}])  # what it went on to
    assert name() == "Salt the loaf"

    # Codex's window closed before its name was noted: its kept card has it, once.
    (tmp_path / "history").mkdir(mode=0o700)
    history = History(tmp_path / "history" / "history.sqlite3")
    history.save_checkpoints([
        {"uid": f"{e['server']}:{e['pane']}:{e['birth']}", "server": e["server"], "fp": "x",
         "last_activity_at": 1, "idle_since": None, "card": {"state": {"bootstrap_title": title}}}
        for e, title in ((codex, "Loaf seasoning"), (claude, "Not this one"))])
    sbs.observe([], sbs._kept_names(history))
    assert [e["name"] for e in cards(client)] == ["Loaf seasoning", "Salt the loaf"]
    assert sbs._kept_names(None) == {}


def test_a_prompt_that_starts_with_a_dash_is_not_an_option(client, repo):
    run = start(client, repo, ("Codex", None), ("Claude", None), prompt="- salt\n- yeast").json()
    args = Path(run["entries"][0]["worktree"]) / "args.txt"
    assert until(args.exists)
    assert until(args.read_text).startswith("Task:\n\n- salt\n- yeast\n")


@pytest.mark.parametrize("prefix", ["", "exec "])
def test_an_agent_that_exits_at_once_says_what_it_showed(client, repo, monkeypatch, prefix):
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        {"label": "Codex", "icon": "codex",
         "command": prefix + "sh -c 'echo no such model; exit 3' x"},
        agent("claude", "true")]))
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()

    def entries():
        return client.get("/api/side-by-side").json()["runs"][0]["entries"]
    assert until(lambda: "exit" in entries()[0])
    assert entries()[0]["exit"] == {"code": 3, "output": "no such model"}
    assert "exit" not in entries()[1]
    assert sbs._ours(run["entries"][0]) is None  # its pane is gone, if not its id
    assert sbs._ours(run["entries"][1])


def test_a_server_gone_with_the_first_agent_is_started_for_the_second(client, repo, monkeypatch):
    real, opened = sbs.live.open_window, []

    def gone_meanwhile(*args, **kw):
        opened.append(args)
        if len(opened) == 2:
            raise subprocess.CalledProcessError(1, "tmux")
        return real(*args, **kw)
    monkeypatch.setattr(sbs.live, "open_window", gone_meanwhile)
    running = sbs.tmux.server_running  # as the second fails, its server is gone
    monkeypatch.setattr(sbs.tmux, "server_running", lambda: len(opened) != 2 and running())
    run = start(client, repo, ("Codex", None), ("Claude", None)).json()
    assert all("pane" in e for e in run["entries"])


def test_a_launch_that_may_have_opened_is_not_tried_again_nor_logged(client, repo, monkeypatch,
                                                                      caplog):
    real, opened = sbs.live.open_window, []

    def timed_out(*args, **kw):  # tmux's timeout: the window may be there all the same
        opened.append(args)
        if len(opened) == 2:
            raise subprocess.CalledProcessError(124, ["tmux", "new-window", *args[1]])
        return real(*args, **kw)
    monkeypatch.setattr(sbs.live, "open_window", timed_out)
    running = sbs.tmux.server_running  # gone after it, too: the window may still have run
    monkeypatch.setattr(sbs.tmux, "server_running", lambda: len(opened) != 2 and running())
    run = start(client, repo, ("Codex", None), ("Claude", None), prompt="Secret recipe").json()
    assert (len(opened), "did not open" in run["entries"][1]["error"]) == (2, True)
    assert "Secret recipe" not in caplog.text


@pytest.mark.parametrize(("name", "old"), [("late.log", False), ("rye.txt", False),
                                           ("rye.txt", True)],
                         ids=["ignored", "tracked", "replaced-keeping-its-time"])
def test_a_file_written_as_the_folder_goes_keeps_it(client, repo, monkeypatch, name, old):
    run, tree = saved(client, repo)

    def late():  # after the look found it clean, before the folder goes
        (tree / name).write_text("late\n")
        if old:  # as cp -p does
            os.utime(tree / name, ns=(0, 0))
    after_the_look(monkeypatch, late)
    assert discarded(run)["kept"]
    assert (tree / name).read_text() == "late\n"
    assert git(repo, "show", f"{run['entries'][1]['branch']}:rye.txt") == "rye"


def test_a_locked_worktree_stays(client, repo):
    run, tree = saved(client, repo)
    git(repo, "worktree", "lock", "--reason", "mine", str(tree))
    assert discarded(run)["kept"]["why"] == "it is locked"
    assert (tree / "rye.txt").exists()


def test_commit_refuses_to_lose_a_staged_version(client, repo):
    run, tree = saved(client, repo)
    staged_then_edited(tree)
    with pytest.raises(ValueError, match="staged, then changed again"):
        sbs.commit(run["id"], 1)
    assert git(tree, "show", ":rye.txt") == "staged"
    git(tree, "restore", "--staged", "rye.txt")
    git(tree, "rm", "-q", "--cached", "loaf.txt")  # a deletion staged, the file made again
    with pytest.raises(ValueError, match="staged, then changed again"):
        sbs.commit(run["id"], 1)
    git(tree, "add", "loaf.txt")
    (tree / "oven").mkdir()
    (tree / "oven/heat.txt").write_text("220\n")
    git(tree, "add", "oven")
    git(tree, "commit", "-qm", "Oven")
    git(tree, "rm", "-q", "--cached", "oven/heat.txt")  # the same, with nothing else in its folder
    with pytest.raises(ValueError, match="staged, then changed again"):
        sbs.commit(run["id"], 1)
    git(tree, "reset", "-q")
    git(tree, "mv", "loaf.txt", "roll.txt")  # a rename staged, the old name made again
    (tree / "loaf.txt").write_text("rye\n")
    with pytest.raises(ValueError, match="staged, then changed again"):
        sbs.commit(run["id"], 1)


def test_an_exit_capture_changes_the_stamp(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    before = sbs.stamp()
    time.sleep(0.01)
    sbs._exit_file(run["entries"][0]).write_text("0\ndone\n")
    assert sbs.stamp() != before


def test_a_report_landing_changes_the_stamp(client, repo, scratch_dir):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    before = sbs.stamp()
    time.sleep(0.01)
    folder = sbs.report(run["entries"][0])
    folder.mkdir()
    (folder / "thumb.webp").write_bytes(b"")  # late, with no pane changing
    assert sbs.stamp() != before


def test_models_are_asked_with_a_post_a_foreign_page_cannot_send(client, repo):
    body = {"launcher": "Codex", "cwd": str(repo)}
    assert client.post("/api/launchers/models", json=body).json() == {"models": ["small", "large"]}
    foreign = client.post("/api/launchers/models", json=body,
                          headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert client.get("/api/launchers/models", params=body).status_code != 200


def test_new_files_count_where_the_users_settings_hide_them(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    git(repo, "config", "status.showUntrackedFiles", "no")
    assert sbs.facts(run, 1)["uncommitted"] == 1


def test_reading_the_facts_runs_nothing_the_repository_configures(client, repo, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree, ran = Path(run["entries"][0]["worktree"]), tmp_path / "ran"
    program = tmp_path / "program"
    program.write_text(f'#!/bin/sh\necho "$0 $*" >> {ran}\ncat\n')
    program.chmod(0o755)
    git(repo, "config", "filter.a=b.clean", program)
    git(repo, "config", "filter.a=b.required", "true")
    git(repo, "config", "filter.long.process", program)
    git(repo, "config", "core.fsmonitor", program)
    git(repo, "config", "diff.external", program)
    hook = repo / ".git/hooks/post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.symlink_to(program)
    (tree / ".gitattributes").write_text("loaf.txt filter=a=b\n.gitignore filter=long\n")
    os.utime(tree / ".gitignore", (1, 1))  # read again, as its time moved
    ran.unlink(missing_ok=True)
    facts = client.post(f"/api/side-by-side/{run['id']}/0", json={}).json()
    assert facts["uncommitted"] >= 1
    assert not ran.exists()
    foreign = client.post(f"/api/side-by-side/{run['id']}/0", json={},
                          headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert not client.get(f"/api/side-by-side/{run['id']}/0").is_success


def test_a_submodule_is_said_to_be_unread(client, repo):
    run, tree = saved(client, repo)
    submodule(tree)
    (tree / "oven/loaf.txt").write_text("burnt\n")
    assert sbs.facts(run, 1)["submodules"] is True
    sbs.shutil.rmtree(tree / "oven")  # nothing of it here: nothing unread
    assert sbs.facts(run, 1)["submodules"] is False


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_an_edit_git_is_told_to_overlook_is_said_to_be_unread(client, repo, flag):
    run, tree = saved(client, repo)
    git(tree, "update-index", flag, "loaf.txt")
    (tree / "loaf.txt").write_text("burnt\n")
    facts = sbs.facts(run, 1)
    assert (facts["uncommitted"], facts["overlooked"]) == (0, True)
    (tree / "loaf.txt").unlink()  # as a sparse checkout leaves it: nothing here to read
    assert sbs.facts(run, 1)["overlooked"] is (flag == "--assume-unchanged")


def test_windows_are_told_apart(client, repo, monkeypatch):
    long = "some-provider/a-family-of-models-with-a-long-name"
    launchers = [agent("codex", "true", models=[f"{long}-a", f"{long}-b"])]
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps(launchers))
    start(client, repo, ("Codex", f"{long}-a"), ("Codex", f"{long}-b"))
    assert len({p.window_name for p in T.list_panes()}) == 2


def test_commit_puts_the_work_on_its_branch_as_the_user(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    url, branch = f"/api/side-by-side/{run['id']}", run["entries"][0]["branch"]
    git(repo, "config", "user.name", "Ada")
    git(repo, "config", "user.email", "ada@example.org")
    assert sbs.facts(run, 0)["commits"] == 0
    hook = repo / ".git/hooks/pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'loaf.txt: too salty' >&2\nexit 1\n")
    hook.chmod(0o755)
    refused = client.post(f"{url}/commit", json={"entry": 0})
    assert (refused.status_code, refused.json()["detail"]) == (409, "loaf.txt: too salty")
    assert git(repo, "rev-parse", branch) == run["base"]
    hook.unlink()
    assert client.post(f"{url}/commit", json={"entry": 0}).json()["entries"][0]["committed"]
    assert git(repo, "log", "-1", "--format=%an %s", branch) == (
        "Ada Work by Codex in a side-by-side run")
    facts = sbs.facts(run, 0)
    assert (facts["commits"], facts["uncommitted"]) == (1, 0)
    assert git(repo, "show", f"{branch}:loaf.txt").endswith("salt")


def test_commit_refuses_a_folder_that_left_its_branch(client, repo):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    tree = run["entries"][0]["worktree"]
    git(tree, "switch", "-qc", "elsewhere")
    git(tree, "commit", "-q", "--allow-empty", "-m", "Elsewhere")
    facts = sbs.facts(run, 0)
    assert (facts["elsewhere"], facts["on"]) == (1, "elsewhere")
    with pytest.raises(ValueError, match="on elsewhere, not its own branch"):
        sbs.commit(run["id"], 0)


def test_leftover_files_go_only_when_the_user_saw_that_list(client, repo):
    run, tree = saved(client, repo)
    (tree / "run.log").write_text("a run\n")
    kept = discarded(run)["kept"]
    assert (kept["left"], kept["count"]) == (["run.log"], 1)
    (tree / "oats.txt").write_text("oats\n")  # since it was shown
    url = f"/api/side-by-side/{run['id']}/discard"
    client.post(url, json={"entry": 1, "delete": kept["id"]})
    kept = sbs.get(run["id"])["entries"][1]["kept"]
    assert sorted(kept["left"]) == ["oats.txt", "run.log"]
    e = client.post(url, json={"entry": 1, "delete": kept["id"]}).json()["entries"][1]
    assert (e["kept"], e["deleted"], tree.exists()) == (None, 2, False)
    assert git(repo, "show", f"{e['branch']}:rye.txt") == "rye"


def test_a_file_new_in_a_listed_folder_needs_a_fresh_look(client, repo):
    run, tree = saved(client, repo)
    (tree / "crumbs").mkdir()
    (tree / "crumbs/rye.txt").write_text("rye\n")
    kept = discarded(run)["kept"]
    assert kept["left"] == ["crumbs/"]
    (tree / "crumbs/oats.txt").write_text("oats\n")  # since it was shown: still "crumbs/"
    sbs.discard(run["id"], 1, kept["id"])
    assert (tree / "crumbs/oats.txt").exists()


@pytest.mark.parametrize("save", [
    lambda tree: (tree / "run.log").write_text("b run\n"),
    lambda tree: (tree / "crumbs/rye.txt").write_text("oat\n"),
    lambda tree: git(tree, "update-index", "--cacheinfo", "100644,"
                     + git(tree, "rev-parse", "HEAD:rye.txt") + ",new.txt"),
], ids=["file", "in a folder", "staged"])
@pytest.mark.parametrize("late", [False, True], ids=["before the tap", "during the delete"])
def test_a_leftover_saved_again_needs_a_fresh_look(client, repo, monkeypatch, save, late):
    run, tree = saved(client, repo)
    (tree / "run.log").write_text("a run\n")
    (tree / "crumbs").mkdir()
    (tree / "crumbs/rye.txt").write_text("rye\n")
    (tree / "new.txt").write_text("staged\n")
    git(tree, "add", "new.txt")
    (tree / "new.txt").write_text("edited\n")
    kept = discarded(run)["kept"]
    if late:
        after_the_look(monkeypatch, lambda: save(tree))
    else:
        save(tree)
    sbs.discard(run["id"], 1, kept["id"])
    now = sbs.get(run["id"])["entries"][1]["kept"]
    assert tree.exists()
    assert now["left"] == kept["left"]
    assert now["id"] != kept["id"]
    sbs.discard(run["id"], 1, now["id"])  # looked at again, they go
    assert not tree.exists()


def test_a_leftover_whose_name_is_not_text_is_never_deleted(client, repo):
    run, tree = saved(client, repo)
    odd = os.fsencode(tree) + b"/rye-\xff.txt"
    Path(os.fsdecode(odd)).write_text("rye\n")
    sbs.discard(run["id"], 1, (discarded(run)["kept"] or {}).get("id"))
    assert os.path.exists(odd)


def test_delete_takes_each_kind_of_leftover(client, repo):
    run, tree = saved(client, repo)
    (tree / "loaf.txt").unlink()
    (tree / "rye.txt").write_text("stale\n")  # tracked and edited
    (tree / "new [1].txt").write_text("staged\n")
    git(tree, "add", "new [1].txt")
    (tree / "crumbs/deep").mkdir(parents=True)
    (tree / "crumbs/deep/oats.txt").write_text("oats\n")
    (tree / "crumbs/link").symlink_to("deep")
    kept = discarded(run)["kept"]
    assert sorted(kept["left"]) == ["crumbs/", "loaf.txt", "new [1].txt", "rye.txt"]
    sbs.discard(run["id"], 1, kept["id"])
    e = sbs.get(run["id"])["entries"][1]
    assert (e["kept"], e["deleted"], tree.exists()) == (None, 4, False)


def after_the_look(monkeypatch, act):
    """Run `act` once, as soon as the folder has been looked at."""
    look, acted = sbs._only_here, []

    def late(at):
        found = look(at)
        if not acted:
            acted.append(act())
        return found
    monkeypatch.setattr(sbs, "_only_here", late)


def test_a_file_made_during_the_delete_keeps_the_folder(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    (tree / "run.log").write_text("a run\n")
    kept = discarded(run)["kept"]
    after_the_look(monkeypatch, lambda: (tree / "oats.txt").write_text("oats\n"))
    sbs.discard(run["id"], 1, kept["id"])
    assert sorted(sbs.get(run["id"])["entries"][1]["kept"]["left"]) == ["oats.txt", "run.log"]
    assert (tree / "oats.txt").exists()


def test_a_folder_swapped_for_a_link_never_leads_the_delete_out(client, repo, tmp_path,
                                                                monkeypatch):
    run, tree = saved(client, repo)
    for folder in (tree / "crumbs", tmp_path / "pantry"):
        folder.mkdir()
        (folder / "rye.txt").write_text("rye\n")
    kept = discarded(run)["kept"]

    def swap():
        (tree / "crumbs").rename(tmp_path / "crumbs")
        (tree / "crumbs").symlink_to(tmp_path / "pantry")
    after_the_look(monkeypatch, swap)
    sbs.discard(run["id"], 1, kept["id"])
    assert (tmp_path / "pantry/rye.txt").exists()


def test_a_save_as_the_folder_goes_is_never_lost(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    real, saves = os.lstat, []

    def save(path, **kw):  # right after the file was found unchanged
        found = real(path, **kw)
        if str(path) == str(tree / "rye.txt"):
            saves.append((tree / "rye.txt").write_text("more rye\n"))
        return found
    monkeypatch.setattr(sbs.os, "lstat", save)
    discarded(run)
    monkeypatch.undo()
    assert not saves or (tree / "rye.txt").read_text() == "more rye\n"


def test_discard_keeps_the_folder_while_a_file_in_it_is_open(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    monkeypatch.setattr(sbs._running, "__defaults__", (0.3,))
    with (tree / "rye.txt").open("a") as out, subprocess.Popen(["sleep", "60"], stdout=out,
                                                               cwd="/") as left:
        out.close()
        assert discarded(run)["kept"]["why"] == "sleep is still running in it"
        left.kill()


def test_discard_keeps_the_folder_while_a_file_in_it_is_mapped(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    monkeypatch.setattr(sbs._running, "__defaults__", (0.3,))
    # Python's mmap keeps a descriptor of its own, so every one is closed.
    script = ("import mmap, os, sys; m = mmap.mmap(os.open(sys.argv[1], os.O_RDWR), 0); "
              "os.closerange(3, 64); print(flush=True); sys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", script, str(tree / "rye.txt")], cwd="/",
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as left:
        left.stdout.readline()
        assert not any(str(tree) in os.readlink(f) for f in Path(f"/proc/{left.pid}/fd").iterdir())
        why = (discarded(run)["kept"] or {}).get("why", "")
        left.stdin.close()
    assert why.endswith(" is still running in it")
    assert tree.exists()


def test_discard_keeps_the_folder_where_processes_cannot_be_listed(client, repo, tmp_path,
                                                                   monkeypatch):
    run, tree = saved(client, repo)
    monkeypatch.setattr(sbs, "PROC", tmp_path / "no-proc")  # as on macOS
    kept = discarded(run)["kept"]
    assert kept["why"] == "this system can't tell whether something still runs in it"
    assert kept["left"] == []  # and no delete is offered
    assert tree.exists()


def test_a_discard_cut_short_is_taken_up_again(client, repo):
    run, tree = saved(client, repo)
    tree.rename(f"{tree}.discarding")  # as a crash would leave it
    assert discarded(run)["kept"] is None
    assert not tree.exists()
    assert not Path(f"{tree}.discarding").exists()
    assert str(tree) not in git(repo, "worktree", "list")


def test_what_is_written_there_again_stays_and_so_does_the_folder(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    real = os.rename

    def moved(src, dst):
        real(src, dst)  # then a script that only knows the old path, and a file that was late
        tree.mkdir()
        (tree / "oats.txt").write_text("oats\n")
        Path(dst, "run.log").write_text("a run\n")
    monkeypatch.setattr(sbs.os, "rename", moved)
    for _ in range(2):  # asked again, still so
        assert f"{tree}.discarding" in discarded(run)["kept"]["why"]
    assert (tree / "oats.txt").exists()
    assert Path(f"{tree}.discarding/run.log").exists()


def test_the_name_it_is_removed_under_is_on_no_record(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    own = git(tree, "rev-parse", "--path-format=absolute", "--git-dir")
    os.utime(f"{own}/gitdir", (1, 1))  # so old that git, run in the folder, would note a move
    look, lists = sbs._only_here, []

    def watched(at):
        found = look(at)
        lists.append(git(repo, "worktree", "list", "--porcelain"))
        return found
    monkeypatch.setattr(sbs, "_only_here", watched)
    assert discarded(run)["kept"] is None
    assert len(lists) == 2
    assert not any("discarding" in x for x in lists)
    assert str(tree) not in git(repo, "worktree", "list")


def test_a_removal_cut_short_leaves_a_worktree_to_look_at_again(client, repo, monkeypatch):
    run, tree = saved(client, repo)
    real = sbs.shutil.rmtree

    def stuck(path, **kw):
        if str(path).endswith(".discarding"):
            os.unlink(f"{path}/.git")
            raise OSError(39, "Directory not empty")
        real(path, **kw)
    monkeypatch.setattr(sbs.shutil, "rmtree", stuck)
    assert "Directory not empty" in discarded(run)["kept"]["why"]
    assert git(tree, "status", "--porcelain") == ""
    monkeypatch.setattr(sbs.shutil, "rmtree", real)
    assert discarded(run)["kept"] is None


def test_a_folder_whose_git_file_is_anothers_stays(client, repo):
    run, tree = saved(client, repo)
    (tree / ".git").write_bytes((Path(run["entries"][0]["worktree"]) / ".git").read_bytes())
    git(tree, "checkout", "-qf", "HEAD")
    git(tree, "clean", "-qfdx")
    assert discarded(run)["kept"]["why"] == "it is no longer a worktree"
    assert tree.exists()


def test_delete_never_takes_what_is_not_a_file(client, repo):
    run, tree = saved(client, repo)
    nested(tree)
    kept = discarded(run)["kept"]
    assert kept["left"] == []
    sbs.discard(run["id"], 1, kept["id"])
    assert (tree / "vendor/oven.txt").exists()


def test_a_deleted_branch_is_said_plainly(client, repo):
    run, _ = saved(client, repo)
    discarded(run)
    git(repo, "branch", "-D", run["entries"][1]["branch"])
    answer = client.post(f"/api/side-by-side/{run['id']}/1", json={})
    assert answer.json()["detail"] == "Its branch was deleted, so there is nothing left to show."


def test_a_repository_that_moved_since_it_was_shown_is_not_started_from(client, repo):
    src = sbs.source(str(repo))
    (repo / "loaf.txt").write_text("flour\n")
    body = {"cwd": str(repo), "prompt": "Add salt", "seen": [src["base"], src["uncommitted"]],
            "entries": [{"launcher": "Codex"}, {"launcher": "Claude"}]}
    answer = client.post("/api/side-by-side", json=body)
    assert answer.status_code == 409
    assert "with 1 uncommitted" in answer.json()["detail"]
    assert sbs.runs() == []
    assert client.post("/api/side-by-side", json=body | {"seen": [src["base"], 1]}).is_success


def test_every_change_to_a_run_reaches_the_other_clients(client, repo):
    stamps = {sbs.stamp()}
    run, _ = saved(client, repo)
    url, watcher = f"/api/side-by-side/{run['id']}", S.app.state.watcher
    for act, body in (("pick", {"entry": 0}), ("discard", {"entry": 1})):
        before = watcher.nudges
        stamps.add(sbs.stamp())
        assert client.post(f"{url}/{act}", json=body).is_success
        assert watcher.nudges == before + 1
        assert sbs.stamp() not in stamps


def test_too_long_a_prompt_says_by_how_much(client, repo):
    answer = start(client, repo, ("Codex", None), ("Claude", None), prompt="a" * (sbs.LONGEST + 7))
    assert answer.json()["detail"] == "The prompt is too long, by about 7 characters."
    assert start(client, repo, ("Codex", None), ("Claude", None),
                 prompt="a" * sbs.LONGEST).is_success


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
    assert listed("shell", lines) == []
    whose = tmp_path / "whose"
    whose.write_text('#!/bin/sh\necho "model-of-$CODEX_HOME"\n')
    os.chmod(whose, 0o755)
    T.new_session("bakery", "/", "sleep 60")
    for home in ("one", "two"):  # the session's account, and its own cached list
        T.set_env("CODEX_HOME", home, "bakery")
        assert listed("codex", whose) == [f"model-of-{home}"]


@pytest.mark.parametrize(("icon", "output", "expected"), [
    ("freehand", "loaf  (Whole grain)\nroll\n", ["loaf", "roll"]),
    ("gemini", '[{"id":"rye","name":"Rye"}]', ["rye"]),
    ("claude", json.dumps({"type": "status"}) + "\n" + json.dumps({
        "type": "control_response", "response": {"request_id": "1", "response": {"models": [
            {"value": "default"}, {"value": "large", "resolvedModel": "loaf-2"},
            {"value": "roll"}]}}}),
     ["loaf-2", "roll"]),
])
def test_picker_reads_the_cli_catalog(repo, icon, output, expected):
    cli = repo / "baker"
    cli.write_text(f"#!/bin/sh\ncat > request\ncat <<'EOF'\n{output}\nEOF\n")
    cli.chmod(0o755)
    assert sbs.models({"icon": icon, "command": str(cli)}, str(repo)) == expected
    request = (repo / "request").read_text()
    if icon == "claude":
        assert json.loads(request) == {"type": "control_request", "request_id": "1",
                                       "request": {"subtype": "initialize"}}
    else:
        assert not request
