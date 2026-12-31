"""The guard refuses the AGENTS.md mistakes, and install/check agree with each other."""
import importlib.util
import io
import json
import os
import subprocess
import sys
from functools import partial
from pathlib import Path
from unittest import mock

import pytest

from openbus import accounts, animations
from scripts import agent_hooks as hooks
from tests.helpers import executable

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


spec = importlib.util.spec_from_file_location("agent_guard", SCRIPTS / "agent_guard.py")
agent_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_guard)


def guard(event, root):
    """The hook's exit code, run in this process: a Python start per case was most of the file."""
    with mock.patch.dict(os.environ, TMUXRC_LIVE_ROOT=str(root)), \
            mock.patch("sys.stdin", io.StringIO(json.dumps(event))):
        return agent_guard.main()


def test_the_installed_guard_blocks_with_its_exit_code():
    event = {"tool_name": "Bash", "tool_input": {"command": "tmux kill-server"}, "cwd": "/"}
    assert subprocess.run([sys.executable, SCRIPTS / "agent_guard.py"], input=json.dumps(event),
                          text=True, capture_output=True).returncode == 2


@pytest.mark.parametrize(("cmd", "code"), [
    ("tmux kill-server", 2),
    ("TMUX_TMPDIR=/tmp/x tmux kill-server", 2),
    ("ls && tmux kill-session -t demo", 2),
    (r"tmux list-sessions \; kill-server", 2),
    ("tmux list-sessions ';' kill-server", 2),
    ("env -u TMUX tmux -L t1 ls; tmux kill-server", 2),
    ("env -u TMUX tmux -L t1 kill-server", 0),
    ("env -u TMUX tmux -L t1 ls & tmux kill-server", 2),
    ("env -u TMUX tmux -L t1 kill-server >/dev/null 2>&1", 0),
    ("env -u TMUX tmux -L t1 kill-server &>/dev/null &", 0),
    ("tmux \\\nkill-server", 2),
    ('tmux "kill-\\\nserver"', 2),
    ("env -u TMUX \\\ntmux -L t1 kill-server", 0),
    ("echo 'tmux \\\nkill-server'", 0),
    ("env -u TMUX tmux -S /tmp/sock kill-session -t a", 0),
    ("tmux kill-pane -t %42", 0),
    ("git status", 0),
])
def test_tmux_kill(tmp_path, cmd, code):
    event = {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/"}
    assert guard(event, tmp_path) == code


@pytest.mark.parametrize(("start", "cmd", "code"), [
    ("root", "git checkout some-pr", 2),
    ("root", "git fetch && git reset --hard origin/main", 2),
    ("root", "git fetch && git checkout --detach origin/integration", 0),
    ("root", "git log --oneline -3", 0),
    ("root/openbus", "git reset --hard origin/main", 2),
    ("/", "cd {root} && git reset --hard origin/main", 2),
    ("/", "git -C {root} checkout some-pr", 2),
    ("/", "git -C {root} checkout --detach origin/integration", 0),
    ("root", "git -c advice.detachedHead=false checkout some-pr", 2),
    ("root", "git --no-pager reset --hard origin/main", 2),
    ("/", "git --no-pager -C {root} -c a=b checkout some-pr", 2),
    ("root", "git -c advice.detachedHead=false checkout --detach origin/integration", 0),
    ("root", "cd /tmp/wt && git commit -m x", 0),
    ("root", "git -C /tmp/wt commit -m x", 0),
    ("root", "cd .claude/worktrees/x && git commit -m x", 0),
])
def test_live_root_git(tmp_path, start, cmd, code):
    root = tmp_path / "root"
    cwd = root / start.removeprefix("root").lstrip("/") if start.startswith("root") else start
    event = {"tool_name": "Bash", "tool_input": {"command": cmd.format(root=root)}, "cwd": str(cwd)}
    assert guard(event, root) == code


@pytest.mark.parametrize(("rel", "code"), [
    ("openbus/server.py", 2),
    (".env", 0),
    (".claude/worktrees/x/openbus/server.py", 0),
])
def test_live_root_edits(tmp_path, rel, code):
    event = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / rel)}, "cwd": "/"}
    assert guard(event, tmp_path) == code


def test_edit_elsewhere_passes(tmp_path):
    event = {"tool_name": "Write", "tool_input": {"file_path": "/tmp/elsewhere.py"}, "cwd": "/"}
    assert guard(event, tmp_path / "root") == 0


def agent_hooks(cmd, home, path=None, freehand_home=None, xdg_config_home=None, **extra):
    moved = {"FREEHAND_HOME": freehand_home, "XDG_CONFIG_HOME": xdg_config_home}
    unset = {"CLAUDE_CONFIG_DIR", "XDG_STATE_HOME", "CODEX_HOME", *moved}
    env = {k: v for k, v in os.environ.items()
           if k not in unset and not k.startswith("OPENCODE_DISABLE")}
    env.update({k: str(v) for k, v in {**moved, **extra}.items() if v is not None})
    path = str(home / "bin") if path is None else path
    return subprocess.run([sys.executable, SCRIPTS / "agent_hooks.py", cmd], capture_output=True,
                          text=True, env={**env, "HOME": str(home), "PATH": path})


def test_install_is_idempotent_and_check_sees_it(tmp_path):
    run = partial(agent_hooks, home=tmp_path)
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    existing = {"type": "command", "command": "agent-history hook"}  # another host's spelling
    settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [existing]}]}}))

    before = run("check")
    assert before.returncode == 1
    assert "no PreToolUse hook" in before.stdout
    assert "no Stop hook" not in before.stdout  # an existing spelling counts
    run("install")
    run("install")
    hooks = json.loads(settings.read_text())["hooks"]
    assert {e: len(g) for e, g in hooks.items()} == {"Stop": 1, "PreToolUse": 1, "SessionEnd": 1,
                                                     "SubagentStop": 1}
    after = run("check").stdout
    assert "settings.json" not in after
    assert "tmux-rc-agent-guard is not installed" not in after


def test_bash_only_guard_gets_the_edit_tools(tmp_path):
    run = partial(agent_hooks, home=tmp_path)
    settings = tmp_path / ".claude/settings.json"
    settings.parent.mkdir()
    guard_hook = {"type": "command", "command": "tmux-rc-agent-guard"}
    settings.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash",
                                                              "hooks": [guard_hook]}]}}))

    assert "no PreToolUse hook (tmux-rc-agent-guard) for Edit, Write" in run("check").stdout
    run("install")
    run("install")
    groups = json.loads(settings.read_text())["hooks"]["PreToolUse"]
    assert [g["matcher"] for g in groups] == ["Bash", "Edit|Write|MultiEdit|NotebookEdit"]
    assert "PreToolUse" not in run("check").stdout


@pytest.mark.parametrize("timer", [0, 1, 4])  # systemctl is-enabled: enabled, disabled, no unit
def test_check_reports_the_digest_timer(tmp_path, timer):
    log = tmp_path / "systemctl.log"
    stub = executable(tmp_path / "bin/systemctl", f'#!/bin/sh\necho "$@" >> {log}\n'
                      f'case "$*" in *.timer) exit {timer};; esac\n')
    # Never run: asking gh can refresh, and so rotate, its login.
    executable(stub.with_name("gh"), f"#!/bin/sh\necho gh ran >> {log}\n")
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/agent-history").touch()
    path = str(stub.parent)
    agent_hooks("install", tmp_path, path)
    out = agent_hooks("check", tmp_path, path)
    assert "--user is-enabled --quiet tmux-rc-digest.timer" in log.read_text()
    assert "gh ran" not in log.read_text()
    # Said but never a failure: the digest needs GitHub, which is optional.
    assert ("optional: tmux-rc-digest.timer is not enabled" in out.stdout) == bool(timer)
    assert out.returncode == 0 and "MISSING" not in out.stdout


@pytest.mark.parametrize(("settings", "warned"), [(None, False), ({}, True),
                                                  ({"useG1Credits": False}, True),
                                                  ({"useG1Credits": True}, False)])
def test_check_warns_while_agy_credits_are_off(tmp_path, settings, warned):
    if settings is not None:
        agy = tmp_path / ".gemini/antigravity-cli"
        agy.mkdir(parents=True)
        (agy / "settings.json").write_text(json.dumps(settings))
    out = agent_hooks("check", tmp_path)
    assert ("useG1Credits" in out.stdout) == warned
    assert "Traceback" not in out.stderr


@pytest.mark.parametrize("still", [False, True])
def test_check_warns_while_an_account_animates(tmp_path, monkeypatch, capsys, still):
    for var, value in {"HOME": tmp_path, "XDG_STATE_HOME": tmp_path / "state", "PATH": ""}.items():
        monkeypatch.setenv(var, str(value))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for agent, (name, _, *rest) in list(animations.SETTINGS.items()):  # never this machine's own
        monkeypatch.setitem(animations.SETTINGS, agent, (name, tmp_path / "none", *rest))
    config = tmp_path / ".claude-side"
    config.mkdir()
    (config / ".claude.json").write_text('{"oauthAccount": {"accountUuid": "u-side"}}')
    (config / "settings.json").write_text(json.dumps({"prefersReducedMotion": still}))
    # .codex: the OS keyring; .codex-out: signed out, so never named
    codex, filed, out_ = tmp_path / ".codex", tmp_path / ".codex-file", tmp_path / ".codex-out"
    for d in (codex, filed, out_):
        d.mkdir()
        (d / "config.toml").write_text("[tui]\nanimations = false\nwhimsy = false\n" * still)
    (filed / "auth.json").write_text("{}")
    asked = []
    monkeypatch.setattr(accounts, "_codex_status",
                        lambda config: asked.append(config) or config == codex)
    hooks.check()
    out = capsys.readouterr().out
    for config in (".claude-side", ".codex", ".codex-file"):
        assert (f"WARN     ~/{config} has animations on" in out) != still
    assert "~/.codex-out" not in out
    assert sorted(asked) == ([] if still else [codex, out_])  # auth.json already says signed in
    assert not (tmp_path / "state").exists()  # it only looks


@pytest.mark.parametrize("harness", ["opencode", "freehand"])
@pytest.mark.parametrize(("installed", "configured"), [(False, False), (True, False), (True, True)])
def test_other_history_hooks(tmp_path, harness, installed, configured):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if installed:
        executable(bin_dir / harness, "#!/bin/sh\nexit 0\n")
    custom, xdg = tmp_path / "custom-freehand", tmp_path / "custom-config"
    # A stale default-home hook must not satisfy a custom home's check.
    if harness == "freehand":
        default = tmp_path / ".freehand/config.json"
        default.parent.mkdir()
        default.write_text('{"hooks":{"post_turn":["agent-history hook freehand"]}}')
        target = custom / "config.json"
    else:
        default = tmp_path / ".config/opencode/plugins/history.js"
        default.parent.mkdir(parents=True)
        default.write_text("const command = 'agent-history hook opencode';\n")
        target = xdg / "opencode/plugins/history.js"
    if configured:
        target.parent.mkdir(parents=True, exist_ok=True)
        hook = f"agent-history hook {harness}"
        target.write_text(json.dumps({"hooks": {"post_turn": [hook]}}) if harness == "freehand"
                          else f"// synthetic plugin\nconst command = '{hook}';\n")
    out = agent_hooks("check", tmp_path, freehand_home=custom, xdg_config_home=xdg)
    assert (f"{harness} never runs" in out.stdout) == (installed and not configured)
    if harness == "opencode" and installed:  # unset, the default ~/.config is searched
        assert "opencode never runs" not in agent_hooks("check", tmp_path).stdout


def test_link_instructions_never_overwrites_and_check_agrees(tmp_path):
    for cli in ("codex", "opencode", "gemini", "agy", "claude"):
        executable(tmp_path / "bin" / cli, "#!/bin/sh\nexit 0\n")
    shared, claude = tmp_path / ".config/agents/AGENTS.md", tmp_path / ".claude/CLAUDE.md"
    mine = tmp_path / ".config/opencode/AGENTS.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own rules\n")
    claude.parent.mkdir()
    claude.write_text("# mine\n@~/.config/agents/AGENTS.md.bak\n")
    (tmp_path / ".gemini").mkdir()
    (tmp_path / ".gemini/GEMINI.md").symlink_to(shared)  # the old setup: memories hit everyone
    before = agent_hooks("check", tmp_path).stdout
    assert before.count("(make link-instructions)") == 4 and "opencode/AGENTS.md: move" in before
    agent_hooks("link", tmp_path)
    out = agent_hooks("link", tmp_path).stdout
    assert "skipped  " in out and "opencode/AGENTS.md: move" in out and "done" not in out
    assert (tmp_path / ".codex/AGENTS.md").resolve() == shared.resolve()
    assert not (tmp_path / ".gemini/AGENTS.md").exists()  # not while GEMINI.md is the shared file
    assert mine.read_text() == "my own rules\n"
    assert claude.read_text().endswith(".bak\n\n@~/.config/agents/AGENTS.md\n")
    gemini = json.loads((tmp_path / ".gemini/settings.json").read_text())
    assert gemini["context"]["fileName"] == ["GEMINI.md", "AGENTS.md"]
    check = agent_hooks("check", tmp_path).stdout
    assert "make link-instructions)" not in check and "Gemini may save memories into" in check
    gemini_md = tmp_path / ".gemini/GEMINI.md"  # memories through a link yet to be made
    gemini_md.unlink()
    gemini_md.symlink_to(tmp_path / ".gemini/AGENTS.md")
    assert "GEMINI.md: Gemini may save" in agent_hooks("check", tmp_path).stdout
    gemini_md.unlink()
    mine.unlink()  # opencode falls back to ~/.claude/CLAUDE.md, so its rules move first
    assert "opencode reads" in agent_hooks("link", tmp_path).stdout
    for off in ("", "_PROMPT"):  # as opencode parses its switches
        for value in ("0", "true"):
            out = agent_hooks("check", tmp_path, **{f"OPENCODE_DISABLE_CLAUDE_CODE{off}": value})
            assert ("opencode reads" in out.stdout) == (value == "0")
            assert ("opencode/AGENTS.md: link to" in out.stdout) == (value == "true")
    claude.write_text("@~/.config/agents/AGENTS.md\n")
    agent_hooks("link", tmp_path)
    for link in (".gemini/AGENTS.md", ".config/opencode/AGENTS.md"):
        assert (tmp_path / link).resolve() == shared.resolve()
    (tmp_path / ".gemini/AGENTS.md").unlink()  # a regular memory file is never named
    gemini_md.write_text("saved\n")
    (tmp_path / ".gemini/AGENTS.md").symlink_to(gemini_md)
    assert "GEMINI.md: Gemini may save" not in agent_hooks("check", tmp_path).stdout
    for name in ("AGENTS.md", "GEMINI.md"):  # nor are both linked to one missing file
        (tmp_path / ".gemini" / name).unlink()
        (tmp_path / ".gemini" / name).symlink_to(tmp_path / "dotfiles/GEMINI.md")
    assert "GEMINI.md: Gemini may save" not in agent_hooks("check", tmp_path).stdout
    claude.unlink()  # a CLAUDE.md that is the shared file never imports itself
    claude.symlink_to(shared)
    assert "import" not in agent_hooks("check", tmp_path).stdout
    shared.unlink()
    assert "AGENTS.md: create (make" in agent_hooks("check", tmp_path).stdout


@pytest.mark.parametrize(("names", "linked"), [
    (None, True), (["\ufeffGEMINI.md ", "AGENTS.md"], True), (3, False), ("unreadable", False),
    ("./AGENTS.md", False), ([" ", "AGENTS.md"], False), (["/AGENTS.md", "AGENTS.md"], False),
    (["../.gemini/AGENTS.md"], False), (["/GEMINI.md"], False), ("locked", False),
    ("dangling", False), ("not utf-8", False), (0, False), (["GEMINI.md", 5, "AGENTS.md"], False),
    ("context list", False)])
def test_link_instructions_keeps_gemini_memories_out(tmp_path, names, linked):
    """Only a first context.fileName of GEMINI.md keeps Gemini's memories out of AGENTS.md."""
    executable(tmp_path / "bin/gemini", "#!/bin/sh\nexit 0\n")
    settings = tmp_path / ".gemini/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"context": None if names is None else {"fileName": names}}))
    if names == "unreadable":
        settings.chmod(0)
    if names in ("locked", "dangling"):  # a link to a directory that can't be entered, or none
        settings.unlink()
        settings.symlink_to(tmp_path / "dotfiles/settings.json")
        if names == "locked":
            (tmp_path / "dotfiles").mkdir(mode=0)
    if names == "not utf-8":
        settings.write_bytes(b"\xff")
    if names == "context list":
        settings.write_text('{"context": []}')
    setup = agent_hooks("link", tmp_path)
    assert setup.returncode == 0 and (f"skipped  {settings}" in setup.stdout) == (not linked)
    assert (tmp_path / ".gemini/AGENTS.md").is_symlink() == linked
    if names == "context list":  # malformed settings are left as they are
        assert settings.read_text() == '{"context": []}'
    if not linked:  # links made by hand are reported
        for name in ("AGENTS.md", "GEMINI.md"):
            (tmp_path / ".gemini" / name).symlink_to(tmp_path / ".config/agents/AGENTS.md")
    check = agent_hooks("check", tmp_path).stdout
    assert ("settings.json: context.fileName" in check) == (not linked) and "MISSING" in check
    for name in ("AGENTS.md", "GEMINI.md"):
        assert (f"{name}: Gemini may save" in check) == (not linked)
