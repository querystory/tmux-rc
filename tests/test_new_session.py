"""POST /api/sessions: start a tmux session from the phone, including when no tmux
server is running at all (the host just rebooted).

Runs a REAL tmux on a private socket (TMUXRC_TMUX_SOCKET), never the developer's server:
the endpoint creates sessions, and the test that proves "no server -> one gets started"
needs a socket nobody else is using. Cleanup kills that socket's server and nothing else.
"""

import json
import os
import shutil
import subprocess
import time
import uuid

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture
def sock(monkeypatch):
    name = f"newsess-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # no systemd scope in tests
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        {"label": "Sleeper", "command": "sleep 30"},
        {"label": "Ghost", "command": "no-such-cmd-x"},
    ]))
    yield name
    # Close the exact panes this test made, on its own socket; the last one takes the
    # server with it. (No kill-server, even here — see AGENTS.md.)
    tmux = ["tmux", "-L", name]
    panes = subprocess.run([*tmux, "list-panes", "-a", "-F", "#{pane_id}"],
                           capture_output=True, text=True, check=False).stdout.split()
    for pane in panes:
        subprocess.run([*tmux, "kill-pane", "-t", pane], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.fixture
def audits(monkeypatch):
    lines = []
    monkeypatch.setattr(S, "_audit", lambda _r, action, pane, detail="", keys=None,
                        outcome="ok": lines.append((action, pane, outcome)))
    return lines


def _fmt(pane, fmt):
    return T._run(["display-message", "-p", "-t", pane, fmt]).strip()


def test_starts_the_server_when_none_is_running(sock, audits, tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/opt/venv")
    monkeypatch.setenv("PATH", "/opt/venv/bin:" + os.environ["PATH"])
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    assert not T.server_running()
    r = TestClient(S.app).post("/api/sessions", json={"name": "work", "cwd": str(tmp_path)})
    assert r.status_code == 200, r.text
    pane = r.json()["pane_id"]
    # tmux 3.6 (Ubuntu 26.04) chdirs the pane only after its systemd scope setup, so
    # for a moment the path reads as the server's (tmux issue 4719, fixed in 3.7).
    where = "#{session_name} #{pane_current_path}"
    for _ in range(50):
        if _fmt(pane, where) == f"work {tmp_path}":
            break
        time.sleep(0.02)
    assert _fmt(pane, where) == f"work {tmp_path}"
    # The server it started carries a user's environment, not the daemon's.
    env = T._run(["show-environment", "-g"])
    assert "OPENAI_API_KEY" not in env and "VIRTUAL_ENV" not in env and "/opt/venv/bin" not in env
    assert audits == [("new_session", pane, "ok")]


def test_new_server_gets_the_login_shells_path(sock, audits, tmp_path, monkeypatch):
    """The daemon's unit PATH is minimal; the server it starts must carry the PATH a login
    shell builds (nvm, ~/bin), even when the profile prints something first."""
    shell = tmp_path / "loginsh"
    shell.write_text('#!/bin/sh\ncase $1 in -lc) echo "PATH=/printed/by/profile"\n'
                     'export PATH="/login/bin:$PATH"; shift; set -- -c "$@";; esac\n'
                     'exec /bin/sh "$@"\n')
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    monkeypatch.setattr(T, "subprocess", subprocess)  # a real login invocation (conftest)
    r = TestClient(S.app).post("/api/sessions", json={"name": "login", "cwd": str(tmp_path)})
    assert r.status_code == 200, r.text
    assert T._run(["show-environment", "-g", "PATH"]).startswith("PATH=/login/bin:")


def test_a_window_argv_ending_in_a_semicolon_stays_one_command(sock, audits, tmp_path):
    """tmux ends a command at an argument ending in ';', even after `--`."""
    r = TestClient(S.app).post("/api/sessions", json={"name": "semi", "cwd": str(tmp_path)})
    assert r.status_code == 200, r.text
    out, hit = tmp_path / "argv", tmp_path / "injected"
    args = ["a;", ";", "b\\;", "run-shell", f"touch {hit}"]
    T.new_window("semi", "w", ["sh", "-c", f'printf "%s\\n" "$@" > {out}', "x", *args])
    for _ in range(50):
        if out.exists() and out.read_text():
            break
        time.sleep(0.1)
    assert out.read_text().splitlines() == args and not hit.exists()


def test_existing_name_is_a_conflict(sock, audits, tmp_path):
    client, body = TestClient(S.app), {"name": "dup", "cwd": str(tmp_path)}
    assert client.post("/api/sessions", json=body).status_code == 200
    r = client.post("/api/sessions", json=body)
    assert r.status_code == 409 and "already exists" in r.json()["detail"]
    assert audits[-1][2].startswith("rejected")


def test_launcher_runs_in_the_first_window(sock, audits, tmp_path):
    r = TestClient(S.app).post("/api/sessions",
                               json={"name": "agent", "cwd": str(tmp_path), "launcher": "Sleeper"})
    assert r.status_code == 200, r.text
    pane = r.json()["pane_id"]
    assert _fmt(pane, "#{window_name} #{pane_start_command}").startswith("Sleeper ")
    assert "sleep 30" in _fmt(pane, "#{pane_start_command}")


@pytest.mark.parametrize(("body", "status"), [
    ({"name": "x", "cwd": "/no/such/dir"}, 422),
    ({"name": "x", "cwd": "relative"}, 422),
    ({"name": "x", "launcher": "rm -rf /"}, 404),
    ({"name": "x", "launcher": "Ghost"}, 400),
    ({"name": "a:b"}, 422),
    ({"name": "a.b"}, 422),
    ({"name": ""}, 422),
])
def test_refusals_never_touch_tmux(sock, audits, body, status):
    r = TestClient(S.app).post("/api/sessions", json=body)
    assert r.status_code == status, r.text
    assert not T.server_running()
    assert audits and audits[-1][2].startswith("rejected")


def test_single_pane_mode_refuses(sock, audits, tmp_path, monkeypatch):
    """The watcher publishes only TMUXRC_TARGET, so a new session could never be shown."""
    monkeypatch.setenv("TMUXRC_TARGET", "%3")
    r = TestClient(S.app).post("/api/sessions", json={"name": "t", "cwd": str(tmp_path)})
    assert r.status_code == 409, r.text
    assert not T.server_running()
    assert audits[-1][2].startswith("rejected")


def test_no_server_preflight_ignores_the_daemons_own_path(sock, audits, tmp_path, monkeypatch):
    """A command only the daemon can see (its virtualenv's bin) is not on the PATH the
    server it starts will get, so the window would die at once: refuse up front."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    tool = venv / "bin" / "only-in-venv"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", f"{venv}/bin:/usr/bin:/bin")
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([{"label": "V", "command": "only-in-venv"}]))
    r = TestClient(S.app).post("/api/sessions", json={"name": "v", "launcher": "V"})
    assert r.status_code == 400, r.text
    assert "login shell" in r.json()["detail"]
    assert not T.server_running()


def test_dir_suggestions_open_panes_then_agent_history(tmp_path, monkeypatch):
    home, old, new = tmp_path / "home", tmp_path / "old", tmp_path / "home/new"
    for d in (old, new):
        d.mkdir(parents=True)
    index = tmp_path / "ah/index/claude"
    index.mkdir(parents=True)
    for sid, cwd, last in [("a", old, "2026-01-01"), ("b", new, "2026-02-01"),
                           ("c", tmp_path / "gone", "2026-03-01")]:
        (index / f"{sid}.md").write_text(
            f'---\ncwd: "{cwd}"\nlast_active: "{last}"\n---\ncwd: "/body/is/not/metadata"\n')
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "ah"))
    monkeypatch.setenv("HOME", str(home))

    watcher = type("W", (), {"states": [{"cwd": str(old)}, {"cwd": ""}]})
    monkeypatch.setitem(S.app.state._state, "watcher", watcher)
    got = S.session_dirs()["dirs"]
    assert got == [str(old), "~/new"]  # open pane first, deduped; vanished dir dropped


@pytest.mark.parametrize(("which", "scoped"), [("/usr/bin/systemd-run", True), (None, False)])
def test_under_systemd_the_server_gets_its_own_scope(monkeypatch, which, scoped):
    """In the daemon unit's cgroup, the next `systemctl --user restart tmux-rc` would kill
    the server and every session in it; a transient scope is what keeps it alive."""
    monkeypatch.setenv("INVOCATION_ID", "x")
    monkeypatch.setattr(T.shutil, "which", lambda _c: which)
    calls = []
    monkeypatch.setattr(T, "_run", lambda args, prefix=None, env=None: calls.append(prefix) or "%1")
    assert T.new_session("s", "/tmp", env={}) == "%1"
    assert calls == [[which, "--user", "--scope", "--quiet", "--collect"] if scoped else []]
