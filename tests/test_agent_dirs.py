"""An agent installed where its installer puts it, off the tmux server's PATH, is found and
starts: the menu, its launch and every other start look in tmux.AGENT_DIRS after PATH."""

import os
import shutil

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.side_by_side as sbs
import openbus.tmux as T
from tests.helpers import executable, until

BARE = "/usr/bin:/bin"


@pytest.fixture
def local(monkeypatch, tmp_path):
    """A folder only AGENT_DIRS names, holding a `claude` that says which one ran, on what PATH."""
    folder = tmp_path / "local"
    folder.mkdir()
    executable(folder / "claude",
               f'#!/bin/sh\necho "local $PATH" > {tmp_path}/ran\nexec sleep 60\n')
    monkeypatch.setattr(T, "AGENT_DIRS", (str(folder), str(tmp_path / "missing")))
    monkeypatch.delenv("TMUXRC_LAUNCHERS", raising=False)
    monkeypatch.delenv("TMUXRC_TARGET", raising=False)
    return folder


def _ran(tmp_path):
    until(lambda: (tmp_path / "ran").exists() and (tmp_path / "ran").read_text().endswith("\n"))
    return (tmp_path / "ran").read_text().split()


def test_widened_only_adds_folders_that_exist_and_adds_them_last(local, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/usr")  # its bin is the daemon's, not the user's
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert T.widened("/sbin") == f"/sbin:{local}:/bin"  # the daemon's own PATH after all
    assert T.widened(BARE) == f"{BARE}:{local}"
    assert T.widened(f"{local}:/bin") == f"{local}:/bin"
    assert T.widened("") == f"{local}:/bin"  # no empty entry, which would mean the current folder


def test_only_a_virtualenvs_own_folder_is_left_out(monkeypatch, tmp_path):
    ours = tmp_path / "bin"
    ours.mkdir()
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", f"{ours}:/bin")
    monkeypatch.setattr(T.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(T.sys, "base_prefix", "/elsewhere")
    assert T.widened("/usr/bin") == "/usr/bin:/bin"
    monkeypatch.setattr(T.sys, "base_prefix", str(tmp_path))  # no virtualenv: Python's own
    assert T.widened("/usr/bin") == f"/usr/bin:{ours}:/bin"
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path))  # one that agents install to stays
    monkeypatch.setattr(T, "AGENT_DIRS", (str(ours),))
    assert T.widened("/usr/bin") == f"/usr/bin:{ours}:/bin"


def test_a_new_session_runs_what_the_running_server_finds(local, private_tmux, tmp_path):
    """Looked up on the running server's PATH, so run on it, before the login shell's."""
    mine = tmp_path / "mine"
    mine.mkdir()
    executable(mine / "claude",
               f'#!/bin/sh\necho "mine $PATH" > {tmp_path}/ran\nexec sleep 60\n')
    private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", f"{mine}:{BARE}")
    r = TestClient(S.app).post("/api/sessions", json={
        "name": "other", "cwd": str(tmp_path), "launcher": "Claude"})
    assert r.is_success, r.text
    who, path = _ran(tmp_path)
    assert who == "mine" and path.startswith(f"{mine}:{BARE}:") and str(local) in path.split(":")


def test_what_only_the_daemons_virtualenv_holds_is_refused(local, private_tmux, monkeypatch,
                                                           tmp_path):
    """No window gets that folder, so one opened for it would die at once."""
    executable(tmp_path / "venv/bin/zagent", "#!/bin/sh\n")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "venv"))
    monkeypatch.setenv("PATH", f"{tmp_path}/venv/bin:{os.environ['PATH']}")
    monkeypatch.setenv("TMUXRC_LAUNCHERS", '[{"label": "Z", "command": "zagent"}]')
    private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", BARE)
    client = TestClient(S.app)
    listed = {e["label"]: e for e in client.get("/api/launchers").json()["launchers"]}
    assert "zagent" in listed["Z"]["unavailable"]
    assert client.post("/api/windows", json={"session": "work", "launcher": "Z"}).status_code == 400
    assert client.post("/api/sessions", json={
        "name": "other", "cwd": str(tmp_path), "launcher": "Z"}).status_code == 400


def test_an_agent_off_the_path_is_offered_and_starts(local, private_tmux, tmp_path):
    private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", BARE)
    client = TestClient(S.app)
    got = client.get("/api/launchers").json()
    assert "Claude" in [e["label"] for e in got["launchers"]]
    assert "claude" not in [m["name"] for m in got["more"]]
    assert client.post("/api/windows", json={"session": "work", "launcher": "Claude"}).is_success
    who, path = _ran(tmp_path)
    assert who == "local" and path.startswith(f"{BARE}:{local}")
    assert T.show_env(fresh=True)["PATH"] == BARE  # the user's own panes keep their PATH


def test_the_users_own_path_wins(local, private_tmux, tmp_path):
    mine = tmp_path / "mine"
    mine.mkdir()
    executable(mine / "claude", f"#!/bin/sh\necho mine > {tmp_path}/ran\nexec sleep 60\n")
    private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", "/nowhere")
    T.set_env("PATH", f"{mine}:{BARE}", session="work")  # a session's own, over the server's
    T.new_window("work", "claude", ["claude"])
    assert _ran(tmp_path) == ["mine"]


def test_a_restarted_pane_and_a_new_session_find_it_too(local, private_tmux, tmp_path):
    pane = private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", BARE)
    pid = T.run("display-message", "-p", "-t", pane, "#{pane_pid}")
    assert T.respawn(pane, ["claude"], str(tmp_path), pid)
    assert _ran(tmp_path)[0] == "local"
    os.unlink(tmp_path / "ran")
    T.new_session("other", str(tmp_path), ["claude"])
    assert _ran(tmp_path)[0] == "local"


def test_a_server_tmux_rc_starts_and_the_model_list_have_it(local, private_tmux):
    assert str(local) in T.server_env()["PATH"].split(":")
    private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", BARE)
    assert sbs.session_env("/")["PATH"].startswith(f"{BARE}:{local}")


def test_an_agent_installed_nowhere_is_still_offered_to_install(local, private_tmux):
    private_tmux("-s", "work", "sleep 60")
    T.set_env("PATH", BARE)
    got = TestClient(S.app).get("/api/launchers").json()
    assert "omp" not in [e["label"] for e in got["launchers"]]
    assert "omp" in [m["name"] for m in got["more"]]


@pytest.mark.parametrize(("route", "body"), [
    ("teleport", {"cloud": "session_01ExampleSeedPlanner"}),
    ("accounts/login", {"dir": "/work/.claude"}),
])
def test_teleport_and_sign_in_look_where_their_window_does(private_tmux, tmp_path, monkeypatch,
                                                           route, body):
    """On the session's own PATH, whether it holds an agent the server's lacks or the reverse."""
    mine, tools = tmp_path / "mine", tmp_path / "tools"
    executable(mine / "claude", f"#!/bin/sh\necho mine > {tmp_path}/ran\nexec sleep 60\n")
    tools.mkdir()
    (tools / "tmux").symlink_to(shutil.which("tmux"))
    monkeypatch.setenv("PATH", f"{tools}:{BARE}")  # no agent of the dev's own
    monkeypatch.delenv("TMUXRC_TARGET", raising=False)
    monkeypatch.setattr(S.teleport, "fetch",
                        lambda *_: {"title": "Seed", "config": {"outcomes": []}})
    monkeypatch.setattr(S.accounts, "find", lambda *_: {
        "provider": "claude", "name": "Work", "dir": "/work/.claude", "tilde": "/work/.claude"})
    private_tmux("-s", "work", "sleep 60")
    client = TestClient(S.app)

    def ask():
        return client.post(f"/api/{route}", json={"session": "work", **body})
    T.set_env("PATH", f"{mine}:{BARE}")
    T.set_env("PATH", BARE, session="work")
    assert ask().status_code == 400 and len(T.list_panes()) == 1
    T.set_env("PATH", BARE)
    T.set_env("PATH", f"{mine}:{BARE}", session="work")
    r = ask()
    assert r.status_code == 200, r.text
    assert _ran(tmp_path) == ["mine"]
