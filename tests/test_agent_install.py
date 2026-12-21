"""New session's Try another agent: the missing agents it lists, and the install route, which runs
only the registry's command for an agent named in its path."""

import json

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T
from openbus import agents

PATH = "/tmux-path-for-tests"
# The known agents the host below has installed: each follows a configured list, by default.
INSTALLED = [a["label"] for name, a in agents.AGENTS.items() if name not in {"codex", "opencode"}]


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    """A tmux PATH that holds only `present`, and a tmux that records instead of running."""
    monkeypatch.delenv("TMUXRC_LAUNCHERS", raising=False)
    monkeypatch.delenv("TMUXRC_TARGET", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(T, "server_path", lambda: PATH)
    monkeypatch.setattr(T, "server_env", dict)
    present = {"npm", "node", "uv", "curl", "bash", *(
        c for name, a in agents.AGENTS.items() if name not in {"codex", "opencode"}
        for c in a["commands"])}
    monkeypatch.setattr(S.shutil, "which", lambda c, path=None: c if c in present else None)
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv, **_: (calls.append(argv), "%5")[1])
    return present, calls


def test_more_agents_lists_the_missing_and_drops_their_launchers():
    got = TestClient(S.app).get("/api/launchers").json()
    assert [m["name"] for m in got["more"]] == ["codex", "opencode"]
    codex = got["more"][0]
    assert codex["command"] == "npm install -g --prefix ~/.local @openai/codex"
    assert codex["source"] == "npm" and codex["login"]
    assert {"Codex", "OpenCode"}.isdisjoint(e["label"] for e in got["launchers"])


def test_a_launcher_by_its_own_path_stays(monkeypatch, tmp_path):
    exe = tmp_path / "codex"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    mine = {"label": "Mine", "command": str(exe), "icon": "codex"}
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([mine]))
    got = TestClient(S.app).get("/api/launchers").json()
    assert [e["label"] for e in got["launchers"]] == ["Mine", *INSTALLED]
    assert got["more"][0]["name"] == "codex"


def test_an_installed_agent_never_doubles_a_configured_label(monkeypatch):
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([{"label": "Gemini", "command": "gem"}]))
    labels = [e["label"] for e in S._launchers()]
    assert labels.count("Gemini") == 1 and labels[0] == "Gemini"
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([{"label": "gemini", "command": "gem"}]))
    assert {"gemini", "Gemini"} <= {e["label"] for e in S._launchers()}  # no cross-match


def test_nothing_more_when_every_agent_is_installed(_host):
    _host[0].update({"codex", "opencode"})
    assert TestClient(S.app).get("/api/launchers").json()["more"] == []


def test_install_runs_the_registry_command_in_its_own_session(_host):
    r = TestClient(S.app).post("/api/agents/codex/install", json={"command": "rm -rf ~"})
    assert r.status_code == 200 and r.json()["pane_id"] == "%5"
    [argv] = [a for a in _host[1] if a[0] == "new-session"]
    assert argv[argv.index("-s") + 1] == "install-codex"
    npm = "npm install -g --prefix ~/.local @openai/codex"
    run = 'PATH="$HOME/.local/bin:$PATH" codex'
    assert argv[-3:] == ["/bin/sh", "-c", f'{npm} && {run}; exec "${{SHELL:-sh}}"']
    assert "rm -rf" not in " ".join(argv)


@pytest.mark.parametrize("name", ["nope", "codex; rm -rf ~", "shell"])
def test_install_refuses_an_unknown_agent(_host, name):
    r = TestClient(S.app).post(f"/api/agents/{name}/install")
    assert r.status_code == 404
    assert not any(a[0] == "new-session" for a in _host[1])


def test_a_second_install_gets_a_session_of_its_own(_host, monkeypatch):
    """Never another session that happens to carry the name: a fresh one beside it."""
    monkeypatch.setattr(T, "list_panes", lambda: [T.Pane("install-codex", "1", "w", "0", "%9",
                                                         "bash", "t")])
    assert TestClient(S.app).post("/api/agents/codex/install").status_code == 200
    [argv] = [a for a in _host[1] if a[0] == "new-session"]
    assert argv[argv.index("-s") + 1] == "install-codex-2"


def test_a_running_install_is_not_started_twice(_host, monkeypatch):
    """Until its `sh -c` has become the shell it ends in; then a retry is fine."""
    pane = T.Pane("install-codex", "1", "w", "0", "%9", "node", "t", pid="77")
    monkeypatch.setattr(T, "list_panes", lambda: [pane])
    cmdline = {"77": "sh\0-c\0npm install -g --prefix ~/.local @openai/codex; exec sh\0"}
    monkeypatch.setattr(T, "proc_read", lambda pid, _name: cmdline.get(pid, ""))
    client = TestClient(S.app)
    got = client.get("/api/launchers").json()
    assert "codex" not in [m["name"] for m in got["more"]] and got["installing"] == ["codex"]
    assert client.post("/api/agents/codex/install").status_code == 409
    cmdline["77"] = "bash\0"
    assert client.get("/api/launchers").json()["installing"] == []
    assert client.post("/api/agents/codex/install").status_code == 200


def test_an_installed_agent_is_not_installed_again(_host):
    _host[0].add("codex")
    r = TestClient(S.app).post("/api/agents/codex/install")
    assert r.status_code == 409 and not any(a[0] == "new-session" for a in _host[1])


def test_npm_on_the_daemons_path_alone_is_not_enough(monkeypatch):
    """The pane runs with tmux's PATH, so that is where npm must be."""
    monkeypatch.setattr(S.shutil, "which", lambda c, path=None: c if path is None else None)
    r = TestClient(S.app).post("/api/agents/codex/install")
    assert r.status_code == 400 and "npm" in r.json()["detail"]


def test_with_no_tmux_server_the_login_path_decides(monkeypatch):
    monkeypatch.setattr(T, "server_path", lambda: None)
    monkeypatch.setattr(T, "server_running", lambda: False)
    monkeypatch.setattr(T, "server_env", lambda: {"PATH": "/login/bin"})
    monkeypatch.setattr(S.shutil, "which", lambda c, path=None: c if c in ("npm", "node")
                        or (c == "codex" and path is None) else None)  # the daemon's alone
    got = TestClient(S.app).get("/api/launchers").json()
    assert "codex" in [m["name"] for m in got["more"]]
    assert "Codex" not in [e["label"] for e in got["launchers"]]  # not on the login PATH


def test_a_wedged_tmux_offers_nothing_and_still_lists_launchers(monkeypatch):
    def wedged():
        raise FileNotFoundError("tmux")
    monkeypatch.setattr(T, "server_path", lambda: None)
    monkeypatch.setattr(T, "server_running", wedged)
    got = TestClient(S.app).get("/api/launchers").json()
    assert got["more"] == [] and got["launchers"]


def test_a_configured_launcher_stays_even_if_it_matches_a_default(monkeypatch):
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([{"label": "Codex", "command": "codex"}]))
    got = TestClient(S.app).get("/api/launchers").json()
    assert [e["label"] for e in got["launchers"]] == ["Codex", *INSTALLED]
    assert "codex" in got["launchers"][0]["unavailable"]


def test_an_agent_on_the_daemons_path_alone_is_missing(monkeypatch):
    """Its pane would get tmux's PATH, so Try another agent offers it."""
    monkeypatch.setattr(S.shutil, "which",
                        lambda c, path=None: c if path is None or c in ("npm", "node") else None)
    got = TestClient(S.app).get("/api/launchers").json()
    assert "codex" in [m["name"] for m in got["more"]]
    assert "Codex" in [e["label"] for e in got["launchers"]]  # a session that has it still runs it


def test_single_pane_mode_offers_no_install(monkeypatch):
    monkeypatch.setenv("TMUXRC_TARGET", "%1")
    assert TestClient(S.app).get("/api/launchers").json()["more"] == []


def test_npm_without_node_is_not_enough(_host):
    _host[0].discard("node")
    assert TestClient(S.app).post("/api/agents/codex/install").status_code == 400


def test_install_without_npm_is_refused_and_says_why(_host):
    _host[0].discard("npm")
    client = TestClient(S.app)
    got = client.get("/api/launchers").json()
    assert got["more"] == [] and "Codex" not in [e["label"] for e in got["launchers"]]
    r = client.post("/api/agents/codex/install")
    assert r.status_code == 400 and r.json()["detail"].startswith("Needs npm")
    assert not any(a[0] == "new-session" for a in _host[1])


def test_each_source_installs_into_the_home():
    assert agents.install("freehand") == ("uv", ("uv",), "uv tool install freehand-ai")
    omp = "curl -fsSL https://omp.sh/install | bash"
    assert agents.install("omp") == ("script", ("curl", "bash"), omp)
    assert agents.install("shell") is None
