"""New session's More agents: the missing agents it lists, and the install route, which runs
only the registry's command for an agent named in its path."""

import json

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T
from openbus import agents

PATH = "/tmux-path-for-tests"


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    """A tmux PATH that holds only `present`, and a tmux that records instead of running."""
    monkeypatch.delenv("TMUXRC_LAUNCHERS", raising=False)
    monkeypatch.delenv("TMUXRC_TARGET", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(T, "server_path", lambda: PATH)
    monkeypatch.setattr(T, "server_env", dict)
    present = {"claude", "omp", "freehand", "gemini", "agy", "npm", "uv", "curl"}
    monkeypatch.setattr(S.shutil, "which", lambda c, path=None: c if c in present else None)
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv, **_: (calls.append(argv), "%5")[1])
    return present, calls


def test_more_agents_lists_the_missing_and_drops_their_launchers():
    got = TestClient(S.app).get("/api/launchers").json()
    assert [m["name"] for m in got["more"]] == ["codex", "opencode"]
    codex = got["more"][0]
    assert codex["command"] == "npm install -g --prefix ~/.local @openai/codex"
    assert codex["source"] == "npm" and codex["login"] and "unavailable" not in codex
    assert {"Codex", "OpenCode"}.isdisjoint(e["label"] for e in got["launchers"])


def test_a_launcher_by_its_own_path_stays(monkeypatch, tmp_path):
    exe = tmp_path / "codex"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    mine = {"label": "Mine", "command": str(exe), "icon": "codex"}
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([mine]))
    got = TestClient(S.app).get("/api/launchers").json()
    assert [e["label"] for e in got["launchers"]] == ["Mine"] and got["more"][0]["name"] == "codex"


def test_nothing_more_when_every_agent_is_installed(_host):
    _host[0].update({"codex", "opencode"})
    assert TestClient(S.app).get("/api/launchers").json()["more"] == []


def test_install_runs_the_registry_command_in_its_own_session(_host):
    r = TestClient(S.app).post("/api/agents/codex/install", json={"command": "rm -rf ~"})
    assert r.status_code == 200 and r.json()["pane_id"] == "%5"
    [argv] = [a for a in _host[1] if a[0] == "new-session"]
    assert argv[argv.index("-s") + 1] == "install-codex"
    npm = "npm install -g --prefix ~/.local @openai/codex"
    assert argv[-3:] == ["sh", "-c", f'{npm}; exec "${{SHELL:-sh}}"']
    assert "rm -rf" not in " ".join(argv)


@pytest.mark.parametrize("name", ["nope", "codex; rm -rf ~", "shell"])
def test_install_refuses_an_unknown_agent(_host, name):
    r = TestClient(S.app).post(f"/api/agents/{name}/install")
    assert r.status_code == 404
    assert not any(a[0] == "new-session" for a in _host[1])


def test_install_without_npm_is_refused_and_says_why(_host):
    _host[0].discard("npm")
    client = TestClient(S.app)
    codex = client.get("/api/launchers").json()["more"][0]
    assert codex["unavailable"].startswith("Needs npm")
    r = client.post("/api/agents/codex/install")
    assert r.status_code == 400 and r.json()["detail"] == codex["unavailable"]
    assert not any(a[0] == "new-session" for a in _host[1])


def test_each_source_installs_into_the_home():
    assert agents.install("freehand") == ("uv", "uv", "uv tool install freehand-ai")
    assert agents.install("omp") == ("script", "curl", "curl -fsSL https://omp.sh/install | bash")
    assert agents.install("shell") is None
