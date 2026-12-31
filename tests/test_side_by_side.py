"""Side-by-side runs (docs/design/side-by-side.md) against throwaway repositories and a
private tmux server. The agents are shell one-liners: what they do to files is the test's."""

import contextlib
import functools
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T
from openbus import scratch
from openbus import side_by_side as sbs
from openbus.history import History
from tests.helpers import executable, git, jsonl, until
from tests.test_new_session import audits, pytestmark, sock  # noqa: F401  (fixtures, no-tmux skip)


def agent(icon, script, **more):
    """A launcher whose command runs `script`, then stays open as an agent does."""
    return {"label": icon.title(), "icon": icon,
            "command": f"sh -c '{script}; exec sleep 60' agent", **more}


@pytest.fixture
def repo(tmp_path, tmp_path_factory, monkeypatch, sock):  # noqa: F811
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(T, "pane_pid", lambda p: T._run(
        ["display-message", "-p", "-t", p, "#{pane_pid}"]).strip() or None)
    made = tmp_path_factory.getbasetemp() / "bakery"  # once a worker, then copied
    if not made.exists():
        made.mkdir()
        git(made, "init", "-q", "-b", "main")
        git(made, "config", "user.name", "Ada")
        git(made, "config", "user.email", "ada@example.org")
        (made / "loaf.txt").write_text("flour\nwater\n")
        (made / ".gitignore").write_text("*.log\n")
        git(made, "add", "-A")
        git(made, "commit", "-qm", "First loaf")
    return shutil.copytree(made, tmp_path / "bakery")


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


def launch(client, repo, *entries, prompt="Add salt", **more):
    return client.post("/api/side-by-side", json={
        "cwd": str(repo), "prompt": prompt, "entries": entries, **more})


def start(client, repo, *entries, prompt="Add salt"):
    return launch(client, repo, *({"launcher": label, "model": model} for label, model in entries),
                  prompt=prompt)


def started(client, repo, *entries):
    run = start(client, repo, *entries).json()
    # Each agent has written its files. (sbs.facts says so too, for nine git runs a look.)
    assert until(lambda: all(git(e["worktree"], "--no-optional-locks", "status", "--porcelain")
                             for e in run["entries"]))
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


def codex_day(tmp_path):
    """Today's folder of Codex's sessions. A resumed thread is looked for in its siblings, so a
    transcript outside one would have the whole temp root searched."""
    folder = tmp_path / "codex/sessions" / time.strftime("%Y/%m/%d")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def spoke(tmp_path, entry, *said):
    """A transcript of this entry's agent, indexed as agent-history indexes one."""
    source = codex_day(tmp_path) / f"{entry['icon']}.jsonl"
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


def test_a_page_the_run_knows_its_agent_made_is_answered_in_that_pane(client, repo, scratch_dir,
                                                                      tmp_path, monkeypatch):
    # Its writer's transcript is found, but no pane is seen running it (an Antigravity pane,
    # a Codex one whose status bar shows no session): its run knows which agent's pane it is.
    run = started(client, repo, ("Codex", None), ("Claude", None))
    codex, claude = run["entries"]
    # The index's own layout (agent-history's index.go): a session in its harness's folder,
    # each subagent in its parent's folder: index/codex/conv-0/sub-1.md, index/codex/sub-1/sub-2.md.
    monkeypatch.setattr(sbs.agent_history, "parents",
                        lambda: {"conv-0": "", "sub-1": "conv-0", "sub-2": "sub-1"})
    page(scratch_dir / "rye", 2, pane=claude["pane"], agent_session="conv-1")
    page(scratch_dir / "salt", 2, pane="%77", agent_session="sub-2")  # its subagent's subagent
    page(scratch_dir / "salt-2", 2, pane=codex["pane"])  # every Codex session stamps that pane
    page(scratch_dir / "oats", 2, pane="%77", agent_session="other")  # another's, cited
    page(scratch_dir / "rolls", 2, pane=claude["pane"])  # no transcript names its writer
    link = "[See it](https://host.example/scratch/{}/)"
    spoke(tmp_path, codex, " ".join(link.format(n) for n in ("salt", "salt-2", "oats")))
    sbs.observe([])
    for n in (0, 1):  # their conversations, as observe finds them
        sbs.change(run["id"], lambda r, n=n: r["entries"][n].update(session=f"conv-{n}"))
    states = [{"pane_id": e["pane"], "birth": e["birth"]} for e in run["entries"]]
    def to(name, states=states):
        pane = scratch.maker(scratch_dir, name, states, owner=sbs.owners(states))
        return pane and pane["pane_id"]
    assert [to(n) for n in ("rye", "salt", "salt-2", "oats", "rolls")] == [
        claude["pane"], codex["pane"], None, None, None]
    # The pane's own list of pages has the same pages its viewer sends from there.
    mine = scratch.made_by(scratch_dir, codex["pane"], states, [], owner=sbs.owners(states))
    assert [m["href"] for m in mine] == ["salt-2/", "salt/"]
    assert to("rye", []) is None  # its pane closed: the chooser
    sbs.change(run["id"], lambda r: r["entries"][1].update(pane="%5", birth="7"))  # resumed
    assert to("rye", [{"pane_id": "%5", "birth": "7"}]) == "%5"
    both = [*states, {"pane_id": "%5", "birth": "7"}]  # its pages follow it, off the old pane
    def listed(pane):
        return [m["href"] for m in scratch.made_by(scratch_dir, pane, both, [],
                                                   owner=sbs.owners(both, pane))]
    assert "rye/" not in listed(claude["pane"]) and "rye/" in listed("%5")
    # and its See all, the gallery opened on that pane, shows the same card under it
    gallery = scratch.page(scratch_dir, both, [], S.WEB_DIR / "m/style.css",
                           owner=sbs.owners(both, "%5"))
    assert 'data-name="rye" data-pane="%5"' in gallery
    (scratch_dir / "rye").rename(scratch_dir.parent / "archived")
    page(scratch_dir / "rye", 4, pane=claude["pane"], agent_session="conv-1")  # another folder
    assert to("rye", [{"pane_id": "%5", "birth": "7"}]) is None
    # Continue started anew in its pane: only what it makes since is answered there.
    begun = "2026-01-02T03:04:05Z"  # when its conversation began
    monkeypatch.setattr(sbs.agent_history, "indexed", lambda ids: {
        i: {"session_id": i, "started": begun} for i in ids if i in ("conv-0", "sub-1", "sub-2")})
    for launched, there in ((begun, codex["pane"]), ("2026-01-02T04:00:00Z", None)):
        sbs.change(run["id"], lambda r, at=launched: r["entries"][0].update(
            fresh=datetime.fromisoformat(at).timestamp()))
        assert to("salt") == there  # its conversation is the one Continue began, or older


def test_a_run_answers_only_while_its_conversation_may_be_in_its_pane(client, repo, scratch_dir,
                                                                      monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    e, asked = run["entries"][1], []
    for name in ("rye", "oats"):
        page(scratch_dir / name, 2, pane=e["pane"], agent_session="sub")  # a finished subagent
    sbs.observe([])
    sbs.change(run["id"], lambda r: r["entries"][1].update(session="conv"))
    monkeypatch.setattr(sbs.agent_history, "parents", lambda: {"sub": "conv", "conv": ""})
    states = [{"pane_id": e["pane"], "birth": e["birth"]}]
    pages = [{"name": n, "inode": (scratch_dir / n).stat().st_ino, "session_id": "sub"}
             for n in ("rye", "oats")]
    for entry, there in (
            (None, True), ({"running_unknown": True}, True),  # nobody can tell
            ({"running": {"pid": 0}}, True),  # Codex's daemon holds it, and names no pane
            ({"running": {"pid": int(e["birth"]), "tmux_pane": e["pane"]}}, True),
            ({"running": {"pid": 1, "tmux_pane": "%77"}}, False),  # resumed elsewhere
            ({"running": {"pid": 1}}, False),  # resumed in a terminal outside tmux
            ({"running": {"pid": 1, "tmux_pane": e["pane"]}}, False),  # that id, another server's
            ({"harness": "claude"}, False)):  # stopped: that pane's agent began another
        asked.clear()
        monkeypatch.setattr(sbs.agent_history, "get",
                            lambda sid, entry=entry: asked.append(f"live {sid}") or entry)
        monkeypatch.setattr(sbs.tmux, "pane_dead", lambda p: asked.append(f"dead {p}") and False)
        owner = sbs.owners(states)
        assert [bool(owner(p)) for p in pages] == [there, there]
        # pages of one writer share its pane's and its process's lookups
        assert asked == [f"dead {e['pane']}", "live conv"]
    # the writer as resolve's scan found it: not scanned again (that last get says stopped)
    asked.clear()
    assert sbs.owners(states)({**pages[0], "session_id": "conv", "writer": {
        "running": {"pid": 0}}}) and asked == [f"dead {e['pane']}"]
    # which found it stopped: still so when the scan in its account fails
    for failed in (None, {"running_unknown": True}):
        monkeypatch.setattr(sbs.agent_history, "get", lambda _sid, failed=failed: failed)
        owner = sbs.owners(states)
        assert owner(pages[1])  # a subagent's page, asked about first, has no such word
        assert not owner({**pages[0], "session_id": "conv", "writer": {"harness": "claude"}})
        assert not owner(pages[1])  # asked about after, it is held to that word too
    asked.clear()
    monkeypatch.setattr(sbs.agent_history, "get", lambda sid: asked.append(f"live {sid}"))
    assert not sbs.owners([])(pages[0])
    assert "live conv" not in asked  # its pane closed: no process scan


def test_a_fresh_continue_takes_the_conversation_begun_since(client, repo, scratch_dir, tmp_path,
                                                             monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    monkeypatch.setattr(sbs, "_work", lambda _e: None)  # the later one's transcript is invented
    launched = datetime.fromisoformat("2026-01-02T12:00:00Z").timestamp()  # between its two
    sbs.change(run["id"], lambda r: r["entries"][0].update(fresh=launched))
    # a stamp in whole seconds counts within its second; a finer one exactly
    assert sbs.agent_history.begun_since("2026-01-02T12:00:00Z", launched + 0.5)
    assert not sbs.agent_history.begun_since("2026-01-02T12:00:00.25Z", launched + 0.5)
    spoke(tmp_path, run["entries"][0], "Salted.")
    sbs.observe([])
    assert sbs.get(run["id"])["entries"][0]["session"] == "1"  # not the first one there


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
    monkeypatch.setattr(sbs.tmux, "show_env", lambda *at, **_: {"CODEX_HOME": "/its-session's"}
                        if at else {})
    # The account it was launched on, which need not be one that is listed.
    monkeypatch.setattr(sbs.plan_usage, "pane_env", lambda _pid, _tool: {"CODEX_HOME": "/its-own"})
    started(client, repo, ("Codex", None), ("Claude", None))
    sbs.observe([])
    sbs.observe([])  # not again at once
    assert homes == ["/its-own", "/its-session's", "/home-a", "/home-b"]


def test_a_continue_is_looked_for_at_once_and_an_older_look_writes_nothing_on_it(
        client, repo, monkeypatch):
    looked = []
    monkeypatch.setattr(sbs.agent_history, "first_in", lambda due, _since: looked.append(due) or {})
    run = started(client, repo, ("Codex", None), ("Claude", None))
    sbs.observe([])
    sbs.observe([])  # the same launch waits for its retry
    assert len(looked) == 1
    # Continue launches anew in a pane that got the old one's pid: looked for at once.
    relaunch = {"pane": "%9", "started": time.time() + 1, "fresh": time.time()}
    sbs.change(run["id"], lambda r: r["entries"][0].update(relaunch))
    sbs.observe([])
    assert len(looked) == 2
    # A look at the old launch that ends after Continue writes nothing over the new one.
    def slow(_entries):
        sbs.change(run["id"], lambda r: r["entries"][0].update(pane="%10", started=time.time() + 2))
        return {e["worktree"]: {"session": "old"} for e in run["entries"]}
    monkeypatch.setattr(sbs, "_sessions", slow)
    sbs.observe([])
    assert not sbs.get(run["id"])["entries"][0].get("session")


@pytest.fixture
def logins(client, repo, tmp_path, monkeypatch):
    """Two accounts of each agent in a home of its own, and agents that say which they run on.
    The run's tmux session is set to a third, so nothing lands on a login by luck."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    for var in sbs.accounts.ENV.values():
        monkeypatch.delenv(var, raising=False)
    for name in (".claude", "rye/claude", ".codex", ".codex-rye"):
        (home / name).mkdir(parents=True)
    who = json.dumps({"oauthAccount": {"accountUuid": "u-1", "displayName": "Ada"}})
    (home / ".claude.json").write_text(who)
    (home / "rye/claude/.claude.json").write_text(who)
    for name in (".codex", ".codex-rye"):
        (home / name / "auth.json").write_text("{}")
    sbs.accounts.add("claude", str(home / "rye/claude"), "Rye", [])  # where no scan looks
    says = 'echo "$CLAUDE_CONFIG_DIR|$CODEX_HOME" > on.txt; echo "$@" > args.txt'
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps(
        [agent("claude", says, models=["small"]), agent("codex", says, models=["small"])]))
    T.new_session("bakery", str(repo), "sleep 60")
    for var in sbs.accounts.ENV.values():
        T.set_env(var, "/session", "bakery")
    return home


def on_accounts(client, repo, *entries):
    return launch(client, repo, *(
        {"launcher": label, "account": on and str(on)} for label, on in entries))


def ran_on(entry):
    assert until(lambda: (Path(entry["worktree"]) / "args.txt").exists())
    return (Path(entry["worktree"]) / "on.txt").read_text().strip().split("|")


def test_each_entry_runs_on_the_account_chosen_for_it(client, repo, logins):
    run = on_accounts(client, repo, ("Claude", logins / "rye/claude"),
                      ("Claude", logins / ".claude"), ("Codex", logins / ".codex-rye"),
                      ("Codex", None)).json()
    assert [ran_on(e) for e in run["entries"]] == [
        [f"{logins}/rye/claude", "/session"], ["", "/session"],  # the standard login sets nothing
        ["/session", f"{logins}/.codex-rye"], ["/session", "/session"]]
    kept = sbs.get(run["id"])["entries"]
    assert [e.get("account") for e in kept] == [
        f"{logins}/rye/claude", f"{logins}/.claude", f"{logins}/.codex-rye", None]
    assert [e.get("home") for e in kept] == [None, None, f"{logins}/.codex-rye", "/session"]


def test_the_folder_names_the_account_an_entry_gets_unasked(client, repo, logins):
    found = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()
    assert found["accounts"] == {"claude": "/session", "CLAUDE_CONFIG_DIR": "/session",
                                 "codex": "/session", "CODEX_HOME": "/session"}
    T.set_env("CLAUDE_CONFIG_DIR", "", "bakery")
    found = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()
    assert found["accounts"]["claude"] == f"{logins}/.claude"


def test_an_account_signed_out_meanwhile_is_refused_before_anything_is_made(client, repo, logins):
    (logins / ".codex-rye/auth.json").unlink()
    for account in (logins / ".codex-rye", logins / ".claude", "/elsewhere"):  # or is not Codex's
        refused = on_accounts(client, repo, ("Claude", None), ("Codex", account))
        assert (refused.status_code, refused.json()["detail"]) == (
            409, "Codex: that account is no longer signed in here.")
    assert sbs.runs() == []
    assert git(repo, "worktree", "list").count("\n") == 0


def test_one_signed_out_while_the_models_are_read_is_refused_too(client, repo, logins,
                                                                monkeypatch):
    def models(*_):
        (logins / "rye/claude/.claude.json").unlink(missing_ok=True)
        return ["small"]
    monkeypatch.setattr(sbs, "models", models)
    refused = launch(client, repo, {"launcher": "Claude", "account": f"{logins}/rye/claude"},
                     {"launcher": "Codex", "model": "small"})
    assert refused.json()["detail"] == "Claude: that account is no longer signed in here."
    assert sbs.runs() == []


def test_a_default_account_changed_since_it_was_shown_is_refused_once(client, repo, logins):
    shown = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()["accounts"]
    T.set_env("CLAUDE_CONFIG_DIR", "/session-2", "bakery")

    def go(claude, usual):
        return launch(client, repo, {"launcher": "Claude", "account": claude},
                      {"launcher": "Codex"}, usual=usual)
    assert go(None, shown).json()["detail"].startswith("The default account changed")
    assert sbs.runs() == []
    assert go(f"{logins}/.claude", shown).is_success  # nobody is on Claude's default
    assert go(None, shown | {"claude": "/session-2", "CLAUDE_CONFIG_DIR": "/session-2"}).is_success


def test_a_default_changed_outside_tmux_rc_is_refused_past_cache(client, repo, logins):
    """Side-by-side launch checks must read live tmux defaults (fresh=True), catching an
    account change made directly in tmux even while show_env's cache is warm."""
    T.server_uid(strict=True)  # enable verified-server caching for show_env
    shown = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()["accounts"]
    assert T.show_env("bakery")["CLAUDE_CONFIG_DIR"] == "/session"

    # Mutate tmux directly without calling T.set_env(), leaving show_env's cache warm.
    subprocess.run(
        ["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "set-environment",
         "-t", "=bakery", "CLAUDE_CONFIG_DIR", "/external-2"],
        check=True,
    )
    assert T.show_env("bakery")["CLAUDE_CONFIG_DIR"] == "/session"  # cache is indeed stale

    refused = launch(client, repo, {"launcher": "Claude"}, {"launcher": "Codex"}, usual=shown)
    assert refused.json()["detail"].startswith("The default account changed")
    assert sbs.runs() == []


def test_the_standard_folder_named_since_it_was_shown_is_refused(client, repo, logins):
    # The same dir, but set rather than unset: Claude reads another login then.
    T.set_env("CLAUDE_CONFIG_DIR", "", "bakery")
    shown = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()["accounts"]
    T.set_env("CLAUDE_CONFIG_DIR", f"{logins}/.claude", "bakery")
    refused = launch(client, repo, {"launcher": "Claude"}, {"launcher": "Codex"}, usual=shown)
    assert refused.json()["detail"].startswith("The default account changed")
    assert sbs.runs() == []


def test_a_default_changed_while_the_folders_are_made_reaches_no_window(client, repo, logins,
                                                                        monkeypatch):
    real = sbs._open

    def late(*args):
        T.set_env("CODEX_HOME", "/session-2", "bakery")
        return real(*args)
    monkeypatch.setattr(sbs, "_open", late)
    run = on_accounts(client, repo, ("Codex", None), ("Codex", None)).json()
    assert [ran_on(e)[1] for e in run["entries"]] == ["/session", "/session"]
    kept = sbs.get(run["id"])["entries"]
    assert [(e["home"], e.get("account")) for e in kept] == [("/session", None)] * 2
    # Set to the standard folder is not unset: Claude keeps its login elsewhere then.
    T.set_env("CLAUDE_CONFIG_DIR", f"{logins}/.claude", "bakery")
    run = on_accounts(client, repo, ("Claude", None), ("Claude", logins / ".claude")).json()
    assert [ran_on(e)[0] for e in run["entries"]] == [f"{logins}/.claude", ""]


def test_with_no_server_yet_the_users_tmux_configuration_decides(client, repo, logins,
                                                                  monkeypatch):
    shown = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()["accounts"]
    for pane in T.list_panes():
        T.kill_pane(pane.id, pane.pid)

    def gone():
        with contextlib.suppress(subprocess.CalledProcessError):  # on its way out
            return not T.server_running()
    assert until(gone)
    (logins / ".tmux.conf").write_text("set-environment -g CODEX_HOME /configured\n")
    with monkeypatch.context() as m:  # nor is a login shell run to look
        m.setattr(T, "server_env", lambda: pytest.fail("asked the login shell"))
        found = client.post("/api/side-by-side/source", json={"cwd": str(repo)}).json()
    assert found["accounts"] == {}  # not known yet, so not named
    # The account shown before tmux stopped.
    refused = launch(client, repo, {"launcher": "Codex"}, {"launcher": "Codex"}, usual=shown)
    assert refused.json()["detail"].startswith("The default account changed")
    assert sbs.runs() == []
    run = on_accounts(client, repo, ("Codex", None), ("Codex", None)).json()
    assert [ran_on(e)[1] for e in run["entries"]] == ["/configured"] * 2
    assert [e["home"] for e in sbs.get(run["id"])["entries"]] == ["/configured"] * 2


def test_models_are_those_of_the_account_asked_for(client, repo, logins, tmp_path, monkeypatch):
    lists = executable(tmp_path / "lists", (
        '#!/bin/sh\necho "{\\"models\\":[{\\"slug\\":\\"on-${CODEX_HOME##*/}\\"}]}"\n'))
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps(
        [{"label": "Codex", "icon": "codex", "command": str(lists)}]))
    for account, model in ((None, "on-session"), (f"{logins}/.codex-rye", "on-.codex-rye"),
                           (f"{logins}/.codex", "on-")):
        got = client.post("/api/launchers/models", json={
            "launcher": "Codex", "cwd": str(repo), "account": account})
        assert got.json() == {"models": [model]}


def test_continuing_stays_on_the_entrys_account(client, repo, logins, monkeypatch):
    rye = logins / "rye/claude"
    run = on_accounts(client, repo, ("Claude", rye), ("Codex", None)).json()
    e = run["entries"][0]
    assert ran_on(e)[0] == str(rye)
    sbs.pick(run["id"], 0)

    def close():
        now = sbs.get(run["id"])["entries"][0]
        T.kill_pane(now["pane"], now["birth"])
        for name in ("on.txt", "args.txt"):
            (Path(e["worktree"]) / name).unlink()
    close()
    before = int(time.time())
    assert carry_on(client, run).json()["how"] == "started"  # no session was found
    now = sbs.get(run["id"])["entries"][0]
    assert before <= now["fresh"] <= now["started"]  # taken before its agent started
    assert ran_on(e)[0] == str(rye)
    close()
    # The name now starts another vendor's agent: never on this account.
    was = os.environ["TMUXRC_LAUNCHERS"]
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        agent("codex", "true") | {"label": "Claude"}]))
    assert "no longer signed in" in carry_on(client, run).json()["detail"]
    monkeypatch.setenv("TMUXRC_LAUNCHERS", was)
    # Its session found: resumed, by a stub, there too, though Move left a newer copy elsewhere.
    stub = executable(logins / "bin/claude", '#!/bin/sh\necho "$CLAUDE_CONFIG_DIR|" > on.txt\n'
                      'echo "$@" > args.txt\nexec sleep 60\n')
    monkeypatch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")  # tmux takes its client's
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s-1"))
    monkeypatch.setattr(sbs.live, "_resumed", {})
    open_in = {str(logins / ".claude"): "%99"}  # each account's own open sessions, by folder
    asked = lambda env: (env or {}).get("CLAUDE_CONFIG_DIR", f"{logins}/.claude")  # noqa: E731
    monkeypatch.setattr(sbs.agent_history, "_run", lambda _get, sid, env=None: {
        "session_id": sid, "harness": "claude", "cwd": e["worktree"], "title": "Salt",
        "source": f"{logins}/.claude/projects/p/{sid}.jsonl",
        "resume_argv": ["claude", "--resume", sid],
        "running": {"tmux_pane": open_in[asked(env)]} if asked(env) in open_in else None})
    monkeypatch.setattr(sbs.live, "running_pane", lambda entry, *_: entry["running"]["tmux_pane"])
    (rye / ".claude.json").rename(rye / "signed-out")
    assert carry_on(client, run).json()["detail"] == (
        "Claude: that account is no longer signed in here.")
    (rye / "signed-out").rename(rye / ".claude.json")
    assert carry_on(client, run).json()["how"] == "resumed"
    assert not sbs.get(run["id"])["entries"][0]["fresh"]
    assert ran_on(e)[0] == str(rye)
    assert (Path(e["worktree"]) / "args.txt").read_text() == "--resume s-1\n"
    # Its window lost to the record, but the session open in it there: that window, no other.
    mine = sbs.get(run["id"])["entries"][0]["pane"]
    open_in[str(rye)] = mine
    sbs.change(run["id"], lambda r: r["entries"][0].update(birth="0"))
    sbs.live._resumed["s-1"] = ("%98", "1", {}, f"{logins}/.claude")  # not the one it is on
    monkeypatch.setattr(T, "pane_dead", lambda _pane: False)
    pid_of = T.pane_pid
    monkeypatch.setattr(T, "pane_pid", lambda pane: "1" if pane == "%98" else pid_of(pane))
    before = len(T.list_panes())
    got = carry_on(client, run).json()
    assert (got["how"], got["pane"], len(T.list_panes())) == ("open", mine, before)


def test_a_session_is_looked_for_in_the_account_chosen_for_it(client, repo, logins, monkeypatch):
    looked = []
    monkeypatch.setattr(sbs.agent_history, "reconcile", lambda codex=None, claude_home=None:
                        looked.append((codex, claude_home)))
    run = on_accounts(client, repo, ("Claude", logins / "rye/claude"),
                      ("Codex", logins / ".codex-rye")).json()
    assert all(ran_on(e) for e in run["entries"])
    sbs.observe([])
    assert (f"{logins}/.codex-rye", None) in looked
    assert looked[-1] == (None, f"{logins}/rye/claude")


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


def bare(tree):
    """A repository with no .git: its own folder is what one holds."""
    git(tree, "init", "-q", "--bare", "oven.git")
    git(tree, "push", "-q", "oven.git", "HEAD:refs/heads/only-here")


def submodule(tree):
    git(tree, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
        str(tree.parents[4] / "bakery"), "oven")
    git(tree, "commit", "-qm", "Oven")


def staged_then_edited(tree):
    (tree / "rye.txt").write_text("staged\n")
    git(tree, "add", "-A")
    (tree / "rye.txt").write_text("rye\n")  # as committed: only the index differs


@pytest.mark.parametrize("held", ["cwd", "open", "mapped"])
def test_what_runs_in_a_folder_is_found_before_freehand_resumes_there(tmp_path, monkeypatch, held):
    assert sbs._running(str(tmp_path)) is None
    file = tmp_path / "loaf.txt"
    file.write_text("flour\n")
    # Python's mmap keeps a descriptor of its own, so every one is closed.
    hold = ("import mmap, os, sys; f = os.open(sys.argv[1], os.O_RDWR); m = mmap.mmap(f, 0); "
            "sys.argv[2] == 'mapped' and os.closerange(3, 64); print(flush=True); sys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", hold, str(file if held != "cwd" else __file__),
                           held], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          cwd=tmp_path if held == "cwd" else "/") as left:
        left.stdout.readline()
        fds = [os.readlink(f) for f in Path(f"/proc/{left.pid}/fd").iterdir()]
        assert (str(file) in fds) == (held == "open")
        assert sbs._running(str(tmp_path)).endswith("is still running in it")
        left.stdin.close()
    monkeypatch.setattr(sbs, "PROC", tmp_path / "no-proc")  # as on macOS
    assert "can't tell" in sbs._running(str(tmp_path))


@pytest.mark.parametrize("terminal", [True, False], ids=["at a terminal", "a daemon"])
def test_freehand_is_not_resumed_where_a_process_cannot_be_looked_into(client, repo, monkeypatch,
                                                                       terminal):
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        agent("freehand", "echo rye > rye.txt"), agent("claude", "echo rye > rye.txt")]))
    run = started(client, repo, ("Freehand", None), ("Claude", None))
    e = run["entries"][0]
    sbs.pick(run["id"], 0)
    T.kill_pane(e["pane"], e["birth"])
    assert until(lambda: sbs._running(e["worktree"]) is None)
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s-1"))

    async def resume(*_args, **_kw):
        return {"status": "already_running", "pane_id": run["entries"][1]["pane"]}
    monkeypatch.setattr(sbs.live, "resume", resume)
    # As ssh-agent does, and it has no terminal: those never stop a Continue.
    hide = ("import ctypes, fcntl, sys, termios; ctypes.CDLL(None).prctl(4, 0, 0, 0, 0); "
            "sys.argv[1:] and fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
            "print(flush=True); sys.stdin.read()")
    ours, theirs = os.openpty()
    with subprocess.Popen([sys.executable, "-c", hide, *(["tty"] if terminal else [])],
                          stdin=theirs, stdout=subprocess.PIPE, start_new_session=True,
                          cwd=e["worktree"]) as left:
        left.stdout.readline()
        with pytest.raises(PermissionError):
            os.readlink(f"/proc/{left.pid}/cwd")
        name = Path(f"/proc/{left.pid}/comm").read_text().strip()
        answer = carry_on(client, run)
        left.kill()
    os.close(ours)
    os.close(theirs)
    assert answer.json().get("detail") == (
        f"Not resumed: {name} can't be looked into, so it may still be running this session."
        if terminal else None)


def test_a_run_never_touches_a_folder_that_was_there(client, repo, monkeypatch):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    monkeypatch.setattr(sbs.secrets, "token_hex", lambda _n: run["id"])
    assert start(client, repo, ("Codex", None), ("Claude", None)).status_code == 409
    assert all((Path(e["worktree"]) / ".git").exists() for e in run["entries"])
    assert len(sbs.runs()) == 1


def closed(client, repo, picked=0):
    """A run with one picked whose window has closed."""
    run = started(client, repo, ("Codex", "small"), ("Claude", None))
    sbs.pick(run["id"], picked)
    T.kill_pane(run["entries"][picked]["pane"], run["entries"][picked]["birth"])
    sbs._exit_file(sbs.get(run["id"])["entries"][picked]).write_text("0\nbye\n")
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
    monkeypatch.setattr(sbs.agent_history, "get", lambda sid, _on=None: {
        "session_id": sid, "harness": "codex", "cwd": e["worktree"], "title": "Salt",
        "resume_argv": ["codex", "resume", sid]})
    monkeypatch.setattr(sbs.live.accounts, "resume_command",  # a stub, never a real agent
                        lambda entry, _on: ["sh", "-c", "sleep 60", *entry["resume_argv"]])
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
    assert sbs.get(run["id"])["entries"][0]["pane"] == mine["pane"]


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


def test_a_reviewer_a_mac_saved_before_its_boot_id_is_still_running(client, repo, monkeypatch,
                                                                    scratch_dir):
    """Until a Mac could read its boot id it saved 'nobootid:<pid>': after the update, that
    reviewer still runs, on the phone too, and is still the maker of its pages, so another is
    refused. The record keeps what it saved, for a daemon rolled back."""
    run = started(client, repo, ("Codex", None), ("Claude", None))
    monkeypatch.setattr(T, "_boot_id", lambda **_: "B007-1D")
    now = T.server_uid()
    old = f"nobootid:{now.rpartition(':')[2]}"
    sbs.change(run["id"], lambda r: r.update(review=r["entries"][1] | {"server": old}))
    got = client.get("/api/side-by-side").json()
    assert got["server"] == now == got["runs"][0]["review"]["server"]
    e = sbs.get(run["id"])["review"]
    page(scratch_dir / "rye-review", 5, pane=e["pane"], server=f"{now}:99")
    sbs.observe([{"pane_id": e["pane"], "birth": e["birth"], "headline": "Kneading"}])
    e = sbs.get(run["id"])["review"]
    assert (e["server"], e["said"], [*e["made"]]) == (old, "Kneading", ["rye-review"])
    with pytest.raises(ValueError, match="already reviewing"):
        sbs.review(run["id"], {"label": "Claude", "icon": "claude"}, None, None, transcripts=False)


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


@pytest.fixture
def resumed_rollout(client, repo, tmp_path):
    """A run whose Codex thread went on in a second rollout, which is returned with it."""
    run = started(client, repo, ("Codex", None), ("Claude", None))
    day = codex_day(tmp_path)
    old, new = (day / f"rollout-{n}-t7.jsonl" for n in (1, 2))
    for file, said in ((old, "Salt is in."), (new, "Less salt now.")):
        file.write_text(json.dumps({"type": "event_msg", "payload": {
            "type": "agent_message", "message": said}}) + "\n")
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="t7", source=str(old)))
    return run, new


def test_a_resumed_codex_threads_new_rollout_is_the_one_read(client, resumed_rollout):
    e = resumed_rollout[0]["entries"][0]
    sbs.observe([{"pane_id": e["pane"], "birth": e["birth"], "activity": "idle"}])
    assert cards(client)[0]["reply"] == "Less salt now."


def test_a_resumed_codex_rollout_is_found_after_its_pane_closed(resumed_rollout):
    run, new = resumed_rollout
    sbs.observe([])
    assert sbs.get(run["id"])["entries"][0]["source"] == str(new)


def test_a_state_dir_that_cannot_be_used_leaves_the_panes_alone(client, tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "file"))
    assert sbs.stamp()
    assert sbs.runs() == []


def test_a_pick_with_no_session_gets_a_fresh_agent_in_its_folder(client, repo, tmp_path):
    run = closed(client, repo)
    tree = Path(run["entries"][0]["worktree"])
    (tree / "args.txt").unlink()
    assert cards(client)[0]["resumes"] is False
    got = carry_on(client, run).json()
    assert got["how"] == "started"
    assert until(lambda: (tree / "args.txt").exists()
                 and (tree / "args.txt").read_text()) == "--model small\n"  # and no prompt
    mine = sbs.get(run["id"])["entries"][0]
    assert mine["pane"] == got["pane"]
    assert "exit" not in cards(client)[0]  # the last window's is not this one's
    source = codex_day(tmp_path) / "later.jsonl"  # its work is not the task's
    source.write_text(json.dumps({"type": "event_msg", "timestamp": "2026-01-02T03:00:00Z",
                                  "payload": {"type": "task_started"}}) + "\n")
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s", source=str(source)))
    sbs.observe([])
    assert sbs.get(run["id"])["entries"][0]["work"] == {"done": True}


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


def test_a_continued_agent_gone_before_it_was_seen_leaves_its_reason(client, repo, monkeypatch):
    run = closed(client, repo)

    def gone(*_args):
        raise subprocess.CalledProcessError(1, "tmux")
    with monkeypatch.context() as m:  # no window at all: the last one's reason stands
        m.setattr(sbs.live, "open_window", gone)
        assert carry_on(client, run).status_code == 409
    assert cards(client)[0]["exit"]["output"] == "bye"

    def seen_late(pane):
        assert until(lambda: len(list(sbs.root().glob("*/1-*.exit"))) > 1)
        gone(pane)
    monkeypatch.setattr(T, "pane_pid", seen_late)
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([agent("codex", "echo no flour; exit 3")]))
    assert carry_on(client, run).status_code == 409
    assert "no flour" in cards(client)[0]["exit"]["output"]


def test_what_cannot_be_continued_says_why(client, repo, monkeypatch):
    run = closed(client, repo)
    tree = Path(run["entries"][0]["worktree"])
    sbs.change(run["id"], lambda r: r["entries"][0].update(session="s-1"))
    monkeypatch.setattr(sbs.live, "_resumed", {})
    monkeypatch.setattr(sbs.agent_history, "get", lambda _sid, _on=None: {
        "session_id": "s-1", "running_unknown": True, "cwd": str(tree),
        "resume_argv": ["codex", "resume", "s-1"]})
    answer = carry_on(client, run)
    assert (answer.status_code, answer.json()["detail"]) == (
        409, "Its session could not be resumed: can't tell whether it's already running.")
    tree.rename(tree.with_name("gone"))
    assert "folder is gone" in carry_on(client, run).json()["detail"]
    assert len(T.list_panes()) == 1
    assert carry_on(client, run, 5).status_code == 404


def test_a_branch_is_pushable_where_there_is_a_remote_it_is_not_on(client, repo, tmp_path,
                                                                   monkeypatch):
    run, _ = saved(client, repo)
    assert sbs.facts(run, 1)["pushable"] is False
    git(repo, "init", "-q", "--bare", str(tmp_path / "far"))
    git(repo, "remote", "add", "origin", str(tmp_path / "far"))
    looks, daemon = [], os.environ.get("PATH") or os.defpath  # one ask of tmux per look
    real, at = subprocess.run, shutil.which("git")
    def on(m, path, ask):  # every git call of a look runs on `path`, after one `ask` of tmux
        m.setattr(T, "server_path", lambda: looks.append(1) or ask)
        m.setattr(sbs.subprocess, "run", lambda argv, env, **kw: (
            env.get("PATH") == path or pytest.fail(f"git on {env.get('PATH')}"),
            real([at, *argv[1:]], env=env, **kw))[1])
    with monkeypatch.context() as m:
        on(m, f"/tmux/bin{os.pathsep}{daemon}", f"/tmux/bin{os.pathsep}{daemon}")
        assert sbs.facts(run, 1)["pushable"] is True
    git(repo, "push", "-q", "origin", run["entries"][1]["branch"])
    with monkeypatch.context() as m:  # tmux can't say: the daemon's own
        m.setenv("PATH", daemon)
        on(m, daemon, None)
        assert sbs.facts(run, 1)["pushable"] is False
    with monkeypatch.context() as m:  # nor can the daemon: git gets none
        m.delenv("PATH", raising=False)
        on(m, None, None)
        assert sbs.facts(run, 1)["pushable"] is False
    assert len(looks) == 3


def test_hooks_never_see_the_daemons_keys(client, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "invented")
    executable(repo / ".git/hooks/post-checkout", f"#!/bin/sh\nenv > {tmp_path}/seen\n")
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
    own = pane(session=sbs.live.INTERNAL, cwd="/src/bakery")  # the app's, never the person's work
    assert sbs.live.session_for([own, *there[1:]], "/src/bakery", "bakery") == "bakery"
    assert sbs.live.session_for([own], "/src/bakery") is None


def test_a_run_outlives_the_worktree_it_started_from(client, repo, tmp_path):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", str(linked))
    run = started(client, linked, ("Codex", None), ("Claude", None))
    git(repo, "worktree", "remove", str(linked))
    assert sbs.facts(sbs.get(run["id"]), 1)["uncommitted"] == 1


def test_only_the_user_can_read_the_record_and_the_copies(client, repo):
    start(client, repo, ("Codex", None), ("Claude", None))
    assert sbs.root().stat().st_mode & 0o077 == 0
    assert sbs.store().parent == sbs.root()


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
    run, = sbs.runs()  # still there to look at
    assert [p.id for p in T.list_panes()] == [run["entries"][0]["pane"]]
    assert "pane" not in run["entries"][1]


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
    whose = executable(tmp_path / "whose", '#!/bin/sh\necho "model-of-$CODEX_HOME"\n')
    (repo / "src").mkdir()
    for session, folder in (("attic", "/"), ("bakery", str(repo))):  # attic is listed first
        T.new_session(session, folder, "sleep 60")
        T.set_env("CODEX_HOME", session, session)
    for asked in (repo, repo / "src"):  # a folder inside it opens in the same one
        assert sbs.models({"icon": "codex", "command": str(whose)}, str(asked)) == [
            "model-of-bakery"]


def test_models_include_those_the_repository_configures(repo, tmp_path):
    local = executable(tmp_path / "local",
                       "#!/bin/sh\necho shared\ncat project-models 2>/dev/null\nexit 0\n")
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
    sbs.observe([], sbs.kept_names(history))
    assert [e["name"] for e in cards(client)] == ["Loaf seasoning", "Salt the loaf"]
    assert sbs.kept_names(None) == {}


def test_how_long_it_took_is_read_once_it_rests_and_kept(client, repo, tmp_path):
    run = started(client, repo, ("Codex", None), ("Claude", None))
    e, source = run["entries"][1], tmp_path / "claude.jsonl"
    usage = {"input_tokens": 40, "output_tokens": 2}
    asked = {"type": "user", "promptSource": "sdk", "timestamp": "2026-01-02T04:00:00Z"}
    rows = [{"type": "user", "promptSource": "sdk", "timestamp": "2026-01-02T03:00:00Z"},
            {"type": "assistant", "timestamp": "2026-01-02T03:06:00Z",
             "message": {"id": "a", "stop_reason": "end_turn", "usage": usage}}]
    jsonl(source, rows)
    sbs.change(run["id"], lambda r: r["entries"][1].update(session="s", source=str(source)))
    pane = {"pane_id": e["pane"], "birth": e["birth"]}
    sbs.observe([pane | {"activity": "running"}])
    assert cards(client)[1]["took"] is None
    sbs.observe([pane | {"activity": "idle", "cost": "$0.12"}])
    assert [cards(client)[1][k] for k in ("took", "tokens", "cost")] == [360, 42, "$0.12"]
    stamp = sbs.stamp()
    sbs.observe([pane | {"activity": "idle"}])
    assert sbs.stamp() == stamp  # nothing new: not read, not written
    source.write_text(source.read_text() + json.dumps(asked) + "\n")
    sbs.observe([pane | {"activity": "idle", "cost": "$0.50"}])
    assert cards(client)[1]["cost"] is None  # its session's, which did more than the task by now
    source.unlink()
    sbs.observe([])
    assert cards(client)[1]["took"] == 360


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
    assert until(lambda: "exit" in cards(client)[0])
    assert cards(client)[0]["exit"] == {"code": 3, "output": "no such model"}
    assert "exit" not in cards(client)[1]
    assert sbs._ours(run["entries"][0]) is None  # its pane is gone, if not its id
    assert sbs._ours(run["entries"][1])


def test_an_agent_gone_before_its_window_was_looked_at_still_says_why(client, repo, monkeypatch):
    def gone(_pane):
        raise subprocess.CalledProcessError(1, "tmux")
    monkeypatch.setattr(T, "pane_pid", gone)
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        agent("codex", "echo no such model; exit 3"), agent("claude", "true")]))
    start(client, repo, ("Codex", None), ("Claude", None))
    assert until(lambda: "exit" in cards(client)[0])
    assert cards(client)[0]["exit"]["output"] == "no such model"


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
    program = executable(tmp_path / "program", f'#!/bin/sh\necho "$0 $*" >> {ran}\ncat\n')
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
    shutil.rmtree(tree / "oven")  # nothing of it here: nothing unread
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
    assert sbs.facts(run, 0)["commits"] == 0
    hook = executable(repo / ".git/hooks/pre-commit",
                      "#!/bin/sh\necho 'loaf.txt: too salty' >&2\nexit 1\n")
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


def test_a_deleted_branch_is_said_plainly(client, repo):
    run, tree = saved(client, repo)
    git(repo, "worktree", "remove", str(tree))
    git(repo, "branch", "-D", run["entries"][1]["branch"])
    answer = client.post(f"/api/side-by-side/{run['id']}/1", json={})
    assert answer.json()["detail"] == "Its branch was deleted, so there is nothing left to show."


def test_a_repository_that_moved_since_it_was_shown_is_not_started_from(client, repo):
    src = sbs.source(str(repo))
    (repo / "loaf.txt").write_text("flour\n")
    pair = {"launcher": "Codex"}, {"launcher": "Claude"}
    answer = launch(client, repo, *pair, seen=[src["base"], src["uncommitted"]])
    assert answer.status_code == 409
    assert "with 1 uncommitted" in answer.json()["detail"]
    assert sbs.runs() == []
    assert launch(client, repo, *pair, seen=[src["base"], 1]).is_success


def test_every_change_to_a_run_reaches_the_other_clients(client, repo):
    stamps = {sbs.stamp()}
    run, _ = saved(client, repo)
    url, watcher = f"/api/side-by-side/{run['id']}", S.app.state.watcher
    for act, body in (("commit", {"entry": 0}), ("pick", {"entry": 1})):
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
    lines = executable(tmp_path / "lines", "#!/bin/sh\necho 'Fetching models...'\n"
                       "printf 'bread-1\\tBread One\\ncake-2\\n'\n")
    catalog = executable(tmp_path / "catalog", """#!/bin/sh
echo '{"models":[{"slug":"a","visibility":"list"},{"slug":"b","visibility":"hide"}]}'\n""")
    listed = lambda icon, cmd, **more: sbs.models(  # noqa: E731
        {"icon": icon, "command": str(cmd), **more}, "/")
    assert listed("opencode", lines) == ["bread-1", "cake-2"]
    assert listed("codex", catalog) == ["a"]
    assert listed("codex", catalog, models=["mine"]) == ["mine"]
    assert listed("shell", lines) == []
    whose = executable(tmp_path / "whose", '#!/bin/sh\necho "model-of-$CODEX_HOME"\n')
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
    cli = executable(repo / "baker",
                     f"#!/bin/sh\ncat > request\ncat <<'EOF'\n{output}\nEOF\n")
    assert sbs.models({"icon": icon, "command": str(cli)}, str(repo)) == expected
    request = (repo / "request").read_text()
    if icon == "claude":
        assert json.loads(request) == {"type": "control_request", "request_id": "1",
                                       "request": {"subtype": "initialize"}}
    else:
        assert not request


def test_owner_reads_the_index_at_most_twice_a_page(client, repo, scratch_dir, monkeypatch,
                                                    tmp_path):
    """On an index laid out as agent-history writes it, with thousands of entries, a page's
    owner lists the index once for the chain, and reads the claims' starts in one more
    lookup when a fresh Continue made any: never a lookup per session climbed."""
    index = tmp_path / "ah" / "index" / "codex"
    def entry(path, sid, started):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'session_id: {json.dumps(sid)}\nharness: "codex"\n'
                        f"started: {json.dumps(started)}\n---\n")
    for i in range(3000):  # sessions, a subagent of each tenth, and its own subagent
        entry(index / f"s{i}.md", f"s{i}", "2026-01-02T03:04:05Z")
        if not i % 10:
            entry(index / f"s{i}" / f"a{i}.md", f"a{i}", "2026-01-02T05:00:00Z")
            entry(index / f"a{i}" / f"b{i}.md", f"b{i}", "2026-01-02T05:00:00Z")
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "ah"))
    run = started(client, repo, ("Codex", None), ("Claude", None))
    at = lambda stamp: datetime.fromisoformat(stamp).timestamp()  # noqa: E731
    # Two claims on one page: the session's, after its fresh Continue, and its subagent's,
    # whose Continue came after that subagent began (too old to be it).
    sbs.change(run["id"], lambda r: (
        r["entries"][0].update(session="s10", fresh=at("2026-01-02T03:00:00Z"), made={"p": 1}),
        r["entries"][1].update(session="a10", fresh=at("2026-01-02T06:00:00Z"), made={"p": 1})))
    listed, looked = [], []
    real_parents, real_indexed = sbs.agent_history.parents, sbs.agent_history.indexed
    monkeypatch.setattr(sbs.agent_history, "parents", lambda: listed.append(1) or real_parents())
    monkeypatch.setattr(sbs.agent_history, "indexed",
                        lambda ids: looked.append(sorted(ids)) or real_indexed(ids))
    states = [{"pane_id": e["pane"], "birth": e["birth"]} for e in run["entries"]]
    began = time.monotonic()
    owner = sbs.owners(states)
    for sid in ("b10", "a10", "s10"):  # a subagent's subagent, a subagent, the session
        found = owner({"name": "p", "session_id": sid, "inode": 1})
        assert found and found["pane_id"] == run["entries"][0]["pane"]  # only the valid claim
    assert len(listed) == 1  # one listing of the index for the whole look
    assert looked[0] == ["a10", "s10"] and len(looked) == 3  # both starts, read together
    assert owner({"name": "p", "session_id": "s11", "inode": 1}) is None and len(looked) == 3
    assert time.monotonic() - began < 5  # a lookup per session climbed took far longer
