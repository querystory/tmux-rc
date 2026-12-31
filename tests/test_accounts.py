"""Agent accounts: discovery and naming from non-secret files, the profile store, the
add flow's dir and links, and launching a pane on an account. Every config dir here is a
fictional one under tmp_path; no credentials file is ever written or read."""
import contextlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.tmux as T
from openbus import accounts, animations, antigravity, expunge, google_quota, plan_usage
from openbus.watcher import Watcher
from tests.helpers import codex_signed_in, executable

STARTED = S._started  # before the moving fixture stubs it
CODEX_STATUS = accounts._codex_status  # before the home fixture stubs it


def _signed_in(path, uuid, **fields):
    """A Claude config dir whose .claude.json names its account (non-secret fields only)."""
    path.mkdir(parents=True, exist_ok=True)
    meta = path.parent / ".claude.json" if path.name == ".claude" else path / ".claude.json"
    meta.write_text(json.dumps({"oauthAccount": {"accountUuid": uuid, **fields}}))
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(accounts, "_codex_status", lambda config: False)  # no real codex
    monkeypatch.setattr(accounts, "_CODEX_SEEN", {})
    _signed_in(home / ".claude", "u-work", organizationName="Example Org",
               emailAddress="dev@example.com", organizationType="claude_team")
    _signed_in(home / ".claude-personal", "u-me", emailAddress="sam@example.net",
               organizationName="sam@example.net's Organization", organizationType="claude_max")
    (home / ".claude-old").mkdir()  # exists, nobody signed in: not an account
    (home / ".codex2").mkdir()
    (home / ".codex2" / "auth.json").touch()
    (home / ".codex" / "sessions").mkdir(parents=True)
    (home / ".codex" / "auth.json").touch()  # present, with no login id in it
    return home


def _by_dir(home):
    return {p["tilde"]: p for p in accounts.profiles()}


def test_discovery_names_each_account_from_its_non_secret_info(home):
    found = _by_dir(home)
    assert sorted(found) == ["~/.claude", "~/.claude-personal", "~/.codex", "~/.codex2"]
    assert (found["~/.claude"]["name"], found["~/.claude"]["plan"]) == ("Example Org", "Team")
    # A personal plan's organisation is named for its owner: the email alone, not "dev".
    assert found["~/.claude-personal"]["name"] == "sam@example.net"
    assert found["~/.codex"]["name"] == "Codex"
    assert found["~/.claude"]["default"] and not found["~/.claude-personal"]["default"]
    colors = [p["color"] for p in found.values()]
    assert len(set(colors)) == 4
    assert [p["color"] for p in accounts.profiles()] == colors  # kept, not recomputed


def test_a_label_names_the_account_and_forgetting_only_hides_it(home, monkeypatch):
    shown = {None: {"CLAUDE_CONFIG_DIR": str(home / ".claude-personal")}}
    monkeypatch.setattr(T, "list_panes", lambda: [T.Pane("work", "1", "w", "0", "%9", "bash", "t")])
    monkeypatch.setattr(T, "show_env", lambda session=None, **_: shown.get(session, {}))
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv, **_: calls.append(argv) or "")
    personal = str(home / ".claude-personal")
    accounts.edit(personal, "Personal")
    assert _by_dir(home)["~/.claude-personal"]["name"] == "Personal"
    accounts.edit(personal, forget=True)
    assert "~/.claude-personal" not in _by_dir(home)
    assert (home / ".claude-personal" / ".claude.json").exists()  # nothing deleted
    # A session that defaulted to it falls back to the default dir.
    assert calls == [["set-environment", "-g", "-u", "CLAUDE_CONFIG_DIR"],  # global too
                     ["set-environment", "-t", "=work", "-r", "CLAUDE_CONFIG_DIR"]]
    with pytest.raises(ValueError, match="default"):
        accounts.edit(str(home / ".claude"), forget=True)


def test_forgetting_preserves_a_newly_selected_account_past_cache(home, tmp_path, monkeypatch):
    """Forgetting an account must read live tmux defaults (fresh=True), not a warm cache:
    if a session switched to another account outside tmux-rc, forgetting the old one must
    not clear the new selection."""
    sock = tmp_path / "tmux.sock"
    sock.touch()
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{sock},4242,0")
    personal = str(home / ".claude-personal")
    team = str(home / ".claude-team")
    env_by_scope = {None: "", "work": f"CLAUDE_CONFIG_DIR={personal}\n"}
    set_calls = []

    def fake_run(argv):
        if argv[0] == "display-message":
            return f"4242\t{sock}\n"
        if argv[0] == "show-environment":
            scope = argv[2].lstrip("=") if argv[1] == "-t" else None
            return env_by_scope[scope]
        if argv[0] == "set-environment":
            set_calls.append(argv)
            return ""
        raise AssertionError(f"unexpected tmux call: {argv}")

    stat_line = f"4242 (tmux: server) S {' '.join(['0'] * 18)} 9001 0\n"
    monkeypatch.setattr(T, "proc_read", lambda pid, name: stat_line
                        if (pid, name) == ("4242", "stat") else "")
    monkeypatch.setattr(T, "_run", fake_run)
    monkeypatch.setattr(T, "list_panes", lambda: [T.Pane("work", "1", "w", "0", "%9", "bash", "t")])

    # Establish verified server and warm show_env cache with `personal` on "work".
    T.server_uid(strict=True)
    assert accounts.session_defaults(["work"])["work"]["claude"] == personal
    # Switch "work" externally (bypassing T.set_env so the cache stays warm with `personal`).
    env_by_scope["work"] = f"CLAUDE_CONFIG_DIR={team}\n"
    assert T.show_env("work") == {"CLAUDE_CONFIG_DIR": personal}  # cache is indeed stale

    accounts.edit(personal, forget=True)
    assert set_calls == []  # `team` stayed selected; `personal` was not cleared on "work"


def test_adding_creates_a_private_dir_and_links_only_shared_files(home):
    (home / ".claude" / "CLAUDE.md").write_text("instructions")
    (home / ".claude" / "skills").mkdir()
    added = accounts.add("claude", "~/.claude-side", "Side", ["CLAUDE.md", "skills", "hooks"])
    side = home / ".claude-side"
    assert added == {"dir": str(side), "existed": False, "linked": ["CLAUDE.md", "skills"]}
    assert stat.S_IMODE(side.stat().st_mode) == 0o700
    assert (side / "CLAUDE.md").resolve() == home / ".claude" / "CLAUDE.md"
    assert not (side / "hooks").exists()  # nothing to link
    pending = _by_dir(home)["~/.claude-side"]
    assert (pending["name"], pending["signed_in"]) == ("Side", False)
    for bad in ([".credentials.json"], [".claude.json"], ["projects"]):
        with pytest.raises(ValueError, match="not shareable"):
            accounts.add("claude", "~/.claude-other", "", bad)
    with pytest.raises(FileExistsError):
        accounts.add("claude", "~/.claude-personal", "", [])
    with pytest.raises(FileExistsError):  # the same dir, spelled another way
        accounts.add("claude", f"{home}//.claude-side/../.claude-personal/", "", [])
    # An old dir nobody signed in to is reused as it is.
    assert accounts.add("claude", "~/.claude-old", "Old", [])["existed"] is True


def test_a_removed_variable_reads_as_empty(monkeypatch):
    monkeypatch.setattr(T, "_run", lambda argv, **_: "-CLAUDE_CONFIG_DIR\nPATH=/bin\n")
    assert T.show_env("work") == {"CLAUDE_CONFIG_DIR": "", "PATH": "/bin"}


def test_only_a_personal_plans_own_organisation_is_shortened(home):
    _signed_in(home / ".claude-team", "u-team", organizationName="Jane's Organization",
               emailAddress="dev@example.org")
    names = {p["tilde"]: p["name"] for p in accounts.profiles()}
    assert names["~/.claude-team"] == "Jane's Organization"
    assert names["~/.claude-personal"] == "sam@example.net"


def test_a_panes_dir_in_another_spelling_is_one_account(home):
    alias = f"/{home}/.claude-personal/../.claude-personal"  # "//" leading too
    before = list(_by_dir(home))
    assert [p["tilde"] for p in accounts.profiles([("claude", alias)])] == before


def test_a_live_pane_says_its_dirs_provider(home):
    (home / ".claude-work").mkdir()
    (home / ".claude-work" / "auth.json").touch()  # a Codex home named like a Claude one
    listed = accounts.profiles([("codex", home / ".claude-work")])
    found = {p["tilde"]: p["provider"] for p in listed}
    assert found["~/.claude-work"] == "codex"


def test_an_added_dirs_provider_is_kept_whatever_its_name(home):
    accounts.add("codex", "~/.claude-work", "Work", [])
    (home / ".claude-work" / "auth.json").touch()
    work = _by_dir(home)["~/.claude-work"]
    assert (work["provider"], work["signed_in"]) == ("codex", True)


def test_a_codex_login_in_the_keyring_is_signed_in(home, monkeypatch):
    (home / ".codex-kr").mkdir()  # no auth.json: the login is where only codex can see it
    monkeypatch.setattr(accounts, "_codex_status", lambda config: config.name == ".codex-kr")
    assert _by_dir(home)["~/.codex-kr"]["signed_in"]


def test_codex_is_asked_about_that_dir_alone(tmp_path, monkeypatch):
    # A stand-in codex, found on the tmux server's PATH: signed in only for `login status`
    # run on the dir it was asked about, whatever CODEX_HOME the daemon itself has, and
    # never handed the daemon's secrets.
    bin_dir = tmp_path / "bin"
    executable(
        bin_dir / "codex", f'#!/bin/sh\n[ -z "$OPENAI_API_KEY" ] && [ "$*" = "login status" ] '
        f'&& [ "$CODEX_HOME" = "{tmp_path / "in"}" ]\n')
    monkeypatch.setattr(T, "server_path", lambda: str(bin_dir))
    monkeypatch.setattr(accounts, "_CODEX_SEEN", {})
    monkeypatch.setattr(accounts, "_codex_status", CODEX_STATUS)
    ask = lambda d: accounts.codex_logins([d])[d]  # noqa: E731
    monkeypatch.setenv("CODEX_HOME", "/elsewhere")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    assert ask(tmp_path / "in") and not ask(tmp_path / "out")  # exit 1: no
    monkeypatch.setattr(T, "server_path", lambda: str(tmp_path / "nowhere"))
    assert ask(tmp_path / "in")  # asked a moment ago: the answer is kept
    accounts._CODEX_SEEN.clear()
    assert not ask(tmp_path / "in")  # no codex at all


def test_every_codex_status_check_runs_at_once(home, monkeypatch):
    # Batched, slow dirs would wait two timeouts a pass: past the sheet's deadline. Eight
    # at once (the cap) is more keyring-only Codex accounts than anyone keeps.
    for i in range(8):
        (home / f".codex-{i}").mkdir()
    gate = threading.Barrier(8, timeout=5)
    monkeypatch.setattr(accounts, "_codex_status", lambda config: gate.wait() >= 0)
    assert sum(p["signed_in"] for p in accounts.profiles()) == 2 + 2 + 8


def test_past_the_cap_one_report_probes_each_dir_once(home, monkeypatch):
    # Nine probes as slow as the cache is long: two batches, and the first one's answers
    # would be stale by the report's second pass, had each its own timestamp.
    for i in range(9):
        (home / f".codex-{i}").mkdir()
    asked = []
    monkeypatch.setattr(accounts, "CODEX_FRESH", 0.5)
    monkeypatch.setattr(accounts, "_codex_status",
                        lambda config: asked.append(config) or time.sleep(0.5))
    accounts.profiles()
    accounts.profiles()
    assert len(asked) == 9


def test_two_people_of_one_organisation_are_told_apart(home):
    for name, who in (("a", "Sam"), ("b", "Alex"), ("c", "Sam"), ("d", "Alex")):
        _signed_in(home / f".claude-{name}", f"u-{name}", organizationName="Example Org",
                   displayName=who, emailAddress=f"{name}@example.com")
    accounts.edit(str(home / ".claude-c"), "Mine")
    names = {p["tilde"]: p["name"] for p in accounts.profiles()}
    assert names["~/.claude-a"] == "Example Org · Sam"  # c's label leaves Sam unique
    assert names["~/.claude-c"] == "Mine"
    assert names["~/.claude"] == "Example Org · dev"  # no display name: the email's local part
    # Two Alexes: the full email.
    assert (names["~/.claude-b"], names["~/.claude-d"]) == (
        "Example Org · b@example.com", "Example Org · d@example.com")
    assert "_more" not in accounts.profiles()[0]


def test_two_dirs_on_one_login_flag_each_other(home):
    # A /login in the wrong dir: ~/.claude-demo now holds ~/.claude's login, under a label.
    for d in (".claude", ".claude-demo"):
        _signed_in(home / d, "u-work", organizationName="Example Org", organizationUuid="o-x",
                   emailAddress="dev@example.com", organizationType="claude_team")
    # Without an organisation id, a match is never asserted: names may be shared.
    _signed_in(home / ".claude-side", "u-work", organizationName="Example Org",
               emailAddress="dev@example.com")
    # One email in another organisation is another login, even under the same name.
    for d, org in (("a", "o-1"), ("b", "o-2")):
        _signed_in(home / f".claude-{d}", "u-work", organizationName="Twin Org",
                   organizationUuid=org, emailAddress="dev@example.com")
    accounts.edit(str(home / ".claude-demo"), "Demo")
    found = _by_dir(home)
    assert found["~/.claude"]["same_as"] == [str(home / ".claude-demo")]
    assert found["~/.claude-demo"]["same_as"] == [str(home / ".claude")]
    assert found["~/.claude"]["login"] == "dev@example.com"
    assert [p for p, f in found.items() if f["same_as"]] == ["~/.claude", "~/.claude-demo"]
    # Codex too, by the ids in each home's auth.json.
    codex_signed_in(home / ".codex", "user-a", "ws-1")
    codex_signed_in(home / ".codex2", "user-a", "ws-1")
    codex_signed_in(home / ".codex3", "user-a", "ws-2")  # another workspace: another plan
    codex_signed_in(home / ".codex4", "user-b", "ws-1")  # a teammate: another login
    found = _by_dir(home)
    assert found["~/.codex"]["same_as"] == [str(home / ".codex2")]
    assert found["~/.codex3"]["same_as"] == found["~/.codex4"]["same_as"] == []


def test_a_forgotten_dir_comes_back_when_added_again(home):
    accounts.edit(str(home / ".claude-personal"), forget=True)
    accounts.add("claude", str(home / ".claude-personal"), "Personal", [])
    assert _by_dir(home)["~/.claude-personal"]["name"] == "Personal"


def test_a_command_is_pinned_to_its_account(home):
    assert accounts.command("claude", str(home / ".claude-personal"), "claude") == [
        "env", f"CLAUDE_CONFIG_DIR={home}/.claude-personal", "sh", "-c", "claude"]
    # The default dir's .claude.json lives beside it, so the variable is unset, not set.
    assert accounts.command("claude", str(home / ".claude"), ["claude", "--resume", "x"]) == [
        "env", "-u", "CLAUDE_CONFIG_DIR", "claude", "--resume", "x"]


def test_report_maps_panes_and_asks_session_defaults_only_with_several(home, monkeypatch):
    envs = {"1": {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude-personal")},
            "2": {"HOME": str(home)},
            "3": {"HOME": str(home.parent / "alice")}}  # another HOME's default: not ours
    alice = _signed_in(home.parent / "alice" / ".claude", "u-alice", displayName="Alice")
    (alice / ".claude.json").write_text((alice.parent / ".claude.json").read_text())  # both
    monkeypatch.setattr(plan_usage, "pane_env", lambda pid, tool: envs[pid])
    shown = {None: {"CLAUDE_CONFIG_DIR": str(home / ".claude-personal")}, "work": {}}
    monkeypatch.setattr(T, "show_env", lambda session=None, **_: shown.get(session, {}))
    states = [{"pane_id": "%1", "tool": "claude", "session": "work"},
              {"pane_id": "%2", "tool": "claude", "session": "work"},
              {"pane_id": "%3", "tool": "claude", "session": "work"}]
    report = accounts.report(states, lambda pane_id: pane_id[1:])
    panes = {p["tilde"]: p["panes"] for p in report["profiles"]}
    assert panes == {"~/.claude": ["%2"], "~/.claude-personal": ["%1"], "~/.codex": [],
                     "~/.codex2": []}
    # The global environment applies where the session sets nothing.
    assert report["sessions"]["work"]["claude"] == str(home / ".claude-personal")
    assert report["sessions"][""]["claude"] == str(home / ".claude-personal")  # a new session
    shown["work"] = {"CLAUDE_CONFIG_DIR": f"{home}/.claude//../.claude-personal/"}  # an alias
    work = accounts.report(states, lambda pane_id: pane_id[1:])["sessions"]["work"]
    assert work["claude"] == str(home / ".claude-personal")
    # A session that removed it (-CLAUDE_CONFIG_DIR) sets nothing, like one that never set it.
    shown["work"] = {"CLAUDE_CONFIG_DIR": ""}  # how show_env reads "-CLAUDE_CONFIG_DIR"
    assert accounts.report(states, lambda pane_id: pane_id[1:])["sessions"]["work"] == {
        "claude": None, "codex": None}
    for extra in (".claude-personal", ".codex2"):
        accounts.edit(str(home / extra), forget=True)
    assert accounts.report(states, lambda pane_id: pane_id[1:])["sessions"] == {}
    _agy(home, ".gemini-a", "a@example.org")  # two agy accounts alone ask too
    _agy(home, ".gemini-b", "b@example.org")
    assert "work" in accounts.report(states, lambda pane_id: pane_id[1:])["sessions"]


def test_an_omp_pane_wears_the_chip_of_the_claude_account_it_signs_in_to(home, monkeypatch):
    monkeypatch.setattr(plan_usage, "omp_launch", lambda pid: (["/bin/omp"], ()))
    monkeypatch.setattr(plan_usage, "_omp", {(): (0.0, {"u-me"})})  # as PlanUsage last read
    monkeypatch.setattr(plan_usage, "read_omp", pytest.fail)  # a request never waits on omp
    monkeypatch.setattr(T, "show_env", lambda session=None, **_: {})
    report = accounts.report([{"pane_id": "%1", "tool": "omp"}], lambda pane_id: pane_id[1:])
    assert {p["tilde"]: p["panes"] for p in report["profiles"]}["~/.claude-personal"] == ["%1"]
    assert sum(p["panes"] == ["%1"] for p in report["profiles"]) == 1


def test_plan_usage_meters_the_listed_accounts_not_the_daemons_env(home, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "elsewhere"))
    accounts.edit(str(home / ".claude-personal"), forget=True)
    usage = plan_usage.PlanUsage(None, profiles=accounts.metered)
    found = usage.discover([], lambda _: None)
    # .codex2 has logged nothing yet: listed all the same, as "no data yet"
    assert sorted(k for _, k in found) == [str(home / ".codex"), str(home / ".codex2"), "u-work"]


@pytest.fixture
def client(home, monkeypatch):
    monkeypatch.delenv("TMUXRC_LAUNCHERS", raising=False)
    monkeypatch.setattr(S.shutil, "which", lambda c, path=None: c)
    monkeypatch.setattr(T, "server_path", lambda: "/nonexistent")
    monkeypatch.setattr(T, "list_panes", lambda: [T.Pane("work", "1", "w", "0", "%9", "bash", "t")])
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv, **_: (calls.append(argv), "%42")[1])
    monkeypatch.setattr(S, "_SIGN_IN", {})
    c = TestClient(S.app)
    c.calls = calls
    return c


def test_a_new_window_launches_on_the_picked_account(client, home):
    r = client.post("/api/windows", json={"session": "work", "launcher": "Claude",
                                          "account": str(home / ".claude-personal")})
    assert r.status_code == 200
    argv = next(a for a in client.calls if a[0] == "new-window")
    assert argv[argv.index("--") + 1:] == [
        "env", f"CLAUDE_CONFIG_DIR={home}/.claude-personal", "sh", "-c", "claude"]
    for launcher, account in (("Claude", home / ".claude-old"), ("Claude", home / ".codex"),
                              ("Shell", home / ".claude")):  # no account of its provider
        assert client.post("/api/windows", json={"session": "work", "launcher": launcher,
                                                 "account": str(account)}).status_code == 404


def test_a_new_session_starts_on_the_picked_account(client, home, tmp_path, monkeypatch):
    monkeypatch.setattr(T, "server_env", dict)
    monkeypatch.setattr(T, "server_running", lambda: True)
    for account, pin in ((".claude-personal", [f"CLAUDE_CONFIG_DIR={home}/.claude-personal"]),
                         (".claude", ["-u", "CLAUDE_CONFIG_DIR"])):  # the default: unset
        client.calls.clear()
        body = {"name": "s", "cwd": str(tmp_path), "launcher": "Claude",
                "account": str(home / account)}
        r = client.post("/api/sessions", json=body)
        assert r.status_code == 200, r.text
        argv = next(a for a in client.calls if a[0] == "new-session")
        assert argv[argv.index("env"):] == ["env", *pin, "sh", "-c", "claude"]


def test_the_session_default_and_the_sign_in_window(client, home):
    personal = {"session": "work", "dir": str(home / ".claude-personal")}
    assert client.post("/api/accounts/default", json=personal).status_code == 200
    assert ["set-environment", "-t", "=work", "CLAUDE_CONFIG_DIR",
            str(home / ".claude-personal")] in client.calls
    client.post("/api/accounts/default", json={"session": "work", "dir": str(home / ".claude")})
    assert ["set-environment", "-t", "=work", "-r", "CLAUDE_CONFIG_DIR"] in client.calls
    client.calls.clear()  # "Not set": cleared even with no standard account listed
    assert client.post("/api/accounts/default", json={"session": "work", "dir": "",
                                                      "provider": "codex"}).status_code == 200
    assert ["set-environment", "-t", "=work", "-r", "CODEX_HOME"] in client.calls
    assert client.post("/api/accounts/default", json={"session": "nope", "dir": "",
                                                      "provider": "codex"}).status_code == 404
    added = client.post("/api/accounts", json={"provider": "codex", "dir": "~/.codex-work",
                                               "label": "Work"}).json()
    assert client.post("/api/accounts/login",
                       json={"session": "work", "dir": added["dir"]}).status_code == 200
    argv = next(a for a in client.calls if a[0] == "new-window")
    assert argv[argv.index("-n") + 1] == "sign in: Work"
    assert argv[argv.index("--") + 1:] == [
        "env", f"CODEX_HOME={home}/.codex-work", "codex", "login"]
    assert client.post("/api/accounts", json={"provider": "claude",
                                              "dir": "~/.claude-personal"}).status_code == 409


W = "CODEX_HOME=~/.codex-work"


@pytest.mark.parametrize("command,status,tail", [
    (f"{W} codex login --device-auth -c 'a=b c'", 200,
     ["codex", "login", "--device-auth", "-c", "a=b c"]),
    ("CODEX_HOME=$HOME/../home/./.codex-work/ codex login", 400, None),  # no shell: no $HOME
    ("CODEX_HOME=~/../home/./.codex-work/ codex login", 200, ["codex", "login"]),  # same dir
    ("  ", 400, None),  # erased is not the default: the line must say what it runs
    ("codex login", 400, None),  # the dir's variable is not optional
    ("CODEX_HOME=~/.codex codex login", 400, None),  # nor pointed at another account
    (f"{W} CLAUDE_CONFIG_DIR=/x codex login", 400, None),  # nor joined by another
    (f"{W} sh -c 'codex login'", 400, None),  # only the provider's own binary
    (f"{W} /tmp/codex login", 400, None),
    (W, 400, None),
    # argv, its ';' escaped for tmux's parser (test_new_session reads it back from real tmux)
    (f"{W} codex login -v; rm -rf ~", 200, ["codex", "login", "-v\\;", "rm", "-rf", "~"]),
    (f"{W} codex -c a=b login", 400, None),  # `codex login` itself, nothing else
    (f"{W} codex 'login", 400, None),  # unbalanced quote
])
def test_an_edited_sign_in_runs_the_providers_binary_as_argv(client, home, command, status, tail):
    added = client.post("/api/accounts", json={"provider": "codex", "dir": "~/.codex-work"}).json()
    r = client.post("/api/accounts/login",
                    json={"session": "work", "dir": added["dir"], "command": command})
    assert r.status_code == status
    calls = [a for a in client.calls if a[0] == "new-window"]
    assert [a[a.index("--") + 1:] for a in calls] == (
        [["env", f"CODEX_HOME={home}/.codex-work", *tail]] if tail else [])


CB = "http://localhost:1455/auth/callback?code=c-1&state=s-2"


@pytest.mark.parametrize("url,ok", [
    (CB, True), (f"  {CB}\n", True), (CB.replace("localhost", "127.0.0.1"), True),
    (CB.replace("localhost", "LOCALHOST"), True),
    (CB.replace("http:", "https:"), False), (CB.replace("1455", "1456"), False),
    ("http://localhost/auth/callback?code=c", False),  # no port: 80
    (CB.replace("localhost", "example.com"), False), (CB.replace("localhost", "[::1]"), False),
    (CB.replace("localhost", "localhost.example.com"), False),
    (CB.replace("//", "//u:p@"), False), (CB.replace("//", "//:@"), False),
    (CB.replace("//", "//@"), False), (CB + "#x", False), (CB.replace("1455", "x"), False),
    (CB.replace("/auth/callback", "/auth/callback/../x"), False), (CB.partition("?")[0], False),
    (CB.replace("c-1", "c 1"), False), (CB.replace("c-1", "c%0d%0aX:1"), True),  # still escaped
    ("javascript:alert(1)", False), ("", False),
])
def test_only_codex_s_own_callback_is_replayed(url, ok):
    assert accounts.codex_callback(url) == ("/auth/callback?" + url.strip().split("?", 1)[1]
                                            if ok else None)


def test_a_pasted_callback_reaches_the_waiting_login(client, home, monkeypatch):
    import http.server
    got, replies, location, page = [], [(302, "")], ["http://example.com/"], [200]

    class Login(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            got.append(self.path)
            status, text = replies[-1] if self.path.startswith("/auth/") else (page[0], "Page")
            self.send_response(status)
            self.send_header("Location", location[0])
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Login)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(accounts, "CODEX_CALLBACK_PORT", server.server_port)
    pids = {"%42": "4242"}
    monkeypatch.setattr(T, "pane_pid", pids.get)
    # As capture_pane hands a labelled terminal link over: its state ends before the `)`.
    screen = ["[Sign in](https://auth.openai.com/oauth/authorize?response_type=code&state=s-2)"]
    monkeypatch.setattr(T, "capture_pane", lambda pane_id: screen[0])
    added = client.post("/api/accounts", json={"provider": "codex", "dir": "~/.codex-x"}).json()
    client.post("/api/accounts/login", json={"session": "work", "dir": added["dir"]})
    url = CB.replace("1455", str(server.server_port))
    post = lambda **b: client.post("/api/accounts/login/callback",  # noqa: E731
                                   json={"pane_id": "%42", "url": url, **b})
    assert post(pane_id="%9").status_code == 404  # only a sign-in window this daemon opened
    pids["%42"] = "1"
    assert post().status_code == 404  # and only while its own process still runs there
    pids["%42"] = "4242"
    assert post(url=url.replace("/auth/callback", "/x")).status_code == 400
    older = post(url=url.replace("s-2", "s-1"))  # another window's link: caught here
    assert older.status_code == 409 and "older sign-in link" in older.json()["detail"]
    assert got == []  # refused before anything was requested
    assert post().json() == {"ok": True} and got == ["/auth/callback?code=c-1&state=s-2"]
    # A redirect to codex's own success page, on its own server, is loaded (codex exits
    # only then); the one to example.com above was not.
    location[0] = f"http://127.0.0.1:{server.server_port}/success?id=1"
    got.clear()
    assert post().json() == {"ok": True} and got == [CB[21:], "/success?id=1"]
    location[0] = "/success"
    got.clear()
    assert post().json() == {"ok": True} and got == [CB[21:], "/success"]
    page[0] = 500  # its success page failed: so did the sign-in, as far as anyone can tell
    assert post().status_code == 502
    screen[0] = ""  # the link scrolled away: codex's own answer says why
    replies.append((400, "State mismatch"))
    assert "older sign-in link" in post().json()["detail"]
    replies.append((500, "Token exchange failed"))
    assert "already used or expired" in post().json()["detail"]
    server.shutdown()
    server.server_close()
    assert post().status_code == 502  # nobody waiting any more


def test_a_slow_replay_does_not_hold_the_sign_in_lock(client, home, monkeypatch):
    monkeypatch.setattr(T, "pane_pid", lambda pane_id: "4242")
    monkeypatch.setattr(T, "capture_pane", lambda pane_id: "")
    free = []

    def take():  # what login, close and pruning do: take the lock, then let it go
        if S._SIGN_IN_LOCK.acquire(timeout=2):
            free.append(True)
            S._SIGN_IN_LOCK.release()

    def replay(path):  # a stalled codex: meanwhile another request takes the lock
        other = threading.Thread(target=take)
        other.start()
        other.join()
        return 200, ""
    monkeypatch.setattr(accounts, "replay_codex_callback", replay)
    added = client.post("/api/accounts", json={"provider": "codex", "dir": "~/.codex-x"}).json()
    client.post("/api/accounts/login", json={"session": "work", "dir": added["dir"]})
    assert client.post("/api/accounts/login/callback",
                       json={"pane_id": "%42", "url": CB}).json() == {"ok": True}
    assert free == [True]  # taken while the replay was still waiting


def test_the_open_sign_in_window_shows_its_link(client, home, monkeypatch):
    monkeypatch.setattr(T, "pane_pid", lambda pane_id: "4242")
    screen = ["Starting local login server on http://localhost:1455."]
    monkeypatch.setattr(T, "capture_pane", lambda pane_id: "\n".join(screen))
    added = client.post("/api/accounts", json={"provider": "codex", "dir": "~/.codex-x"}).json()
    get = lambda q: client.get(f"/api/accounts/login/window?{q}")  # noqa: E731
    assert get("dir=~/.codex-x").status_code == 404  # none opened yet
    client.post("/api/accounts/login", json={"session": "work", "dir": added["dir"],
                "command": "CODEX_HOME=~/.codex-x codex login --device-auth"})
    assert get("dir=~/.codex-x").json() == {"pane_id": "%42", "pid": "4242", "dir": added["dir"],
                                            "codex": True, "device": True, "session": "work",
                                            "url": "", "code": "",
                                            "others": []}
    screen += ["1. Open this link", "   https://auth.openai.com/codex/device", "2. Enter",
               "   AB12-CD34E"]
    window = get("pane_id=%2542").json()
    assert (window["url"], window["code"]) == ("https://auth.openai.com/codex/device", "AB12-CD34E")
    assert get("dir=~/.codex-y").status_code == 404
    gone = subprocess.CalledProcessError(1, "tmux")
    monkeypatch.setattr(T, "capture_pane", lambda pane_id: (_ for _ in ()).throw(gone))
    assert get("pane_id=%2542").status_code == 404  # closed between the check and the read
    monkeypatch.setattr(T, "capture_pane", lambda pane_id: "\n".join(screen))
    monkeypatch.setattr(T, "_run", lambda argv, **_: "%43")  # a second window, same account
    client.post("/api/accounts/login", json={"session": "work", "dir": added["dir"]})
    newest = get("dir=~/.codex-x").json()
    assert (newest["pane_id"], newest["others"]) == ("%43", [{"pane_id": "%42", "pid": "4242"}])
    assert get("pane_id=%2542").json()["others"] == []  # the newer one is not "older"
    # One browser sign-in at a time (it holds codex's one callback port); device codes may add.
    again = client.post("/api/accounts/login", json={"session": "work", "dir": added["dir"]})
    assert again.status_code == 409 and "already open" in again.json()["detail"]
    device = {"session": "work", "dir": added["dir"],
              "command": "CODEX_HOME=~/.codex-x codex login --device-auth"}
    assert client.post("/api/accounts/login", json=device).status_code == 200
    monkeypatch.setattr(T, "pane_dead", lambda pane_id: True)  # finished, kept on exit
    assert get("dir=~/.codex-x").status_code == 404 and "%43" in S._SIGN_IN  # still closable
    monkeypatch.setattr(T, "pane_dead", lambda pane_id: False)
    monkeypatch.setattr(T, "pane_pid", lambda pane_id: None)  # all gone: signed in, say
    assert get("dir=~/.codex-x").status_code == 404 and S._SIGN_IN == {}  # and forgotten


def test_an_unfinished_sign_in_is_resumed_not_refused(home):
    first = accounts.add("claude", "~/.claude-demo", "Demo", [])
    (home / ".claude-demo").rmdir()  # abandoned, and its dir gone since
    again = accounts.add("claude", "~/.claude-demo", "Demo", [])
    assert (again["dir"], again["existed"]) == (first["dir"], False)
    assert (home / ".claude-demo").is_dir()
    assert [p["name"] for p in accounts.profiles() if p["tilde"] == "~/.claude-demo"] == ["Demo"]


def test_only_the_sign_in_window_it_opened_can_be_closed(client, home, monkeypatch):
    monkeypatch.setattr(T, "pane_pid", lambda pane_id: "4242")
    added = client.post("/api/accounts", json={"provider": "claude", "dir": "~/.claude-demo",
                                               "label": "Demo"}).json()
    opened = client.post("/api/accounts/login",
                         json={"session": "work", "dir": added["dir"]}).json()
    assert (opened["pane_id"], opened["pid"]) == ("%42", "4242")
    client.calls.clear()
    for pane_id, pid in (("%9", "4242"), ("%42", "1"), ("%42", "")):  # not that window
        assert client.post("/api/accounts/login/close",
                           json={"pane_id": pane_id, "pid": pid}).status_code == 404
    assert "kill-window" not in str(client.calls)  # refused before any window is touched
    monkeypatch.setattr(T, "find_pane",
                        lambda pane_id: T.Pane("work", "3", "w", "0", pane_id, "claude", "t"))
    monkeypatch.setitem(S.app.state._state, "watcher", SimpleNamespace(drop_panes=lambda ids: None))
    monkeypatch.setattr(T, "_run", lambda argv, **_: (client.calls.append(argv), "%42 4242")[1])
    assert client.post("/api/accounts/login/close",
                       json={"pane_id": "%42", "pid": "4242"}).status_code == 200
    [kill] = [c for c in client.calls if c[0] == "if-shell"]
    assert kill[:4] == ["if-shell", "-F", "-t", "%42"] and "#{pane_pid},4242" in kill[4]
    assert "kill-session" not in str(kill) and "kill-server" not in str(kill)


def test_a_custom_launcher_names_its_provider(client, home, monkeypatch):
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        {"label": "Opus", "command": "claude --model opus", "icon": "/img/opus.png",
         "provider": "claude"}]))
    assert client.get("/api/launchers").json()["launchers"][0]["provider"] == "claude"
    r = client.post("/api/windows", json={"session": "work", "launcher": "Opus",
                                          "account": str(home / ".claude-personal")})
    assert r.status_code == 200
    argv = next(a for a in client.calls if a[0] == "new-window")
    assert argv[argv.index("--") + 1:][:2] == ["env", f"CLAUDE_CONFIG_DIR={home}/.claude-personal"]
    # A misspelt provider is malformed: the whole list falls back to the defaults.
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([
        {"label": "Opus", "command": "claude", "icon": "/img/opus.png", "provider": "claud"}]))
    assert "Opus" not in [e["label"] for e in client.get("/api/launchers").json()["launchers"]]


SID = "0f1e2d3c-4b5a-4968-8776-655443322110"


@pytest.fixture
def moving(client, home, monkeypatch):
    """A fictional Claude session on ~/.claude, as Expunge's identify would find it."""
    src = home / ".claude"
    (src / f"projects/-p/{SID}/subagents").mkdir(parents=True)
    (src / f"projects/-p/{SID}.jsonl").write_text('{"type": "user"}\n')
    (src / f"projects/-p/{SID}/subagents/agent-1.jsonl").write_text("{}\n")
    (src / f"file-history/{SID}").mkdir(parents=True)
    (src / f"session-env/{SID}").mkdir(parents=True)  # rebuilt on start: not copied
    session = expunge.Session("claude", SID, src, home / "agent-history", os.getpid(), "1")
    pane = T.Pane("work", "1", "w", "0", "%9", "claude", "t")
    def identify(_pane, _birth, expected):  # as Expunge's, bound to the session named
        if expected != SID:
            raise S.HTTPException(409, "the pane runs another session now")
        return pane, session, ([], [])
    monkeypatch.setattr(S, "_pane_session", identify)
    monkeypatch.setattr(S, "_started", lambda *_: True)  # no agent starts here
    return lambda account, **flags: client.post(
        "/api/panes/%9/move",
        json={"birth": "1", "session_id": SID, "dir": str(home / account), **flags})


def test_a_move_whose_agent_never_starts_fails_but_keeps_the_copy(home, moving, monkeypatch):
    monkeypatch.setattr(S, "MOVE_START_S", 0)
    monkeypatch.setattr(S, "_started", STARTED)  # the real wait: nothing ever runs here
    r = moving(".claude-personal")
    assert r.status_code == 500 and "did not start" in r.text
    assert (home / f".claude-personal/projects/-p/{SID}.jsonl").exists()


def test_move_copies_the_session_and_resumes_it_on_the_other_account(client, home, moving):
    r = moving(".claude-personal")
    assert r.status_code == 200, r.text
    dst = home / ".claude-personal"
    assert (dst / f"projects/-p/{SID}.jsonl").read_text() == '{"type": "user"}\n'
    assert (dst / f"projects/-p/{SID}/subagents/agent-1.jsonl").exists()
    assert (dst / f"file-history/{SID}").is_dir() and not (dst / "session-env").exists()
    assert (home / f".claude/projects/-p/{SID}.jsonl").exists()  # a copy: the original stays
    argv = next(a for a in client.calls if a[0] == "new-window")
    assert argv[argv.index("-c") + 1] == os.getcwd() and argv[argv.index("-t") + 1] == "work:"
    assert argv[argv.index("--") + 1:] == [
        "env", f"CLAUDE_CONFIG_DIR={dst}", "claude", "--resume", SID]
    assert "kill" not in str(client.calls)  # the source pane is never touched
    assert moving(".claude-personal").status_code == 409  # already there: nothing overwritten
    for account in (".claude-old", ".codex2"):  # signed out, another provider's
        assert moving(account).status_code == 404
    assert moving(".claude-personal", session_id="another").status_code == 409
    r = moving(".claude")  # its own account
    assert r.status_code == 409 and r.json()["detail"] == "the session is already on that account"


def test_an_older_copy_is_replaced_or_resumed_only_when_asked(client, home, moving):
    dst = home / ".claude-personal"
    (dst / f"projects/-p/{SID}/subagents").mkdir(parents=True)
    (dst / f"projects/-p/{SID}/subagents/stale.jsonl").write_text("{}\n")
    (dst / f"projects/-p/{SID}.jsonl").write_text("old\n")
    (dst / "projects/-p/other.jsonl").write_text("another session\n")
    r = moving(".claude-personal")
    assert r.status_code == 409 and r.json()["detail"]["copied"] > 0  # the sheet's choice
    assert r.json()["detail"]["resumable"]
    assert (dst / f"projects/-p/{SID}.jsonl").read_text() == "old\n"
    r = moving(".claude-personal", resume_existing=True)
    assert r.status_code == 200 and r.json()["copied"] == []
    assert (dst / f"projects/-p/{SID}.jsonl").read_text() == "old\n"
    assert moving(".claude-personal", replace=True).status_code == 200
    assert (dst / f"projects/-p/{SID}.jsonl").read_text() == '{"type": "user"}\n'
    assert not (dst / f"projects/-p/{SID}/subagents/stale.jsonl").exists()
    assert (dst / "projects/-p/other.jsonl").exists()  # only that session's files go
    argv = [a for a in client.calls if a[0] == "new-window"][-1]
    assert argv[-2:] == ["--resume", SID]
    _signed_in(home / ".claude-empty", "u-e")
    (home / f".claude-empty/file-history/{SID}").mkdir(parents=True)  # no transcript: no resume
    (home / ".claude-empty/projects/-p").mkdir(parents=True)
    (home / f".claude-empty/projects/-p/{SID}.jsonl").write_text('{"half')  # nor half a record
    assert moving(".claude-empty", resume_existing=True).status_code == 409
    assert moving(".claude-empty").json()["detail"]["resumable"] is False  # so it isn't offered


@pytest.mark.parametrize("sign", ["command line", "registration", "unreadable", "open file"])
def test_a_copy_running_on_the_target_is_never_replaced_or_resumed_twice(home, moving, sign):
    assert moving(".claude-personal").status_code == 200
    dst = home / ".claude-personal"
    held = dst / f"projects/-p/{SID}/subagents/agent-1.jsonl"  # under the session's folder
    code = {"command line": "import time; time.sleep(30)",
            "registration": "import time; time.sleep(30)",
            "unreadable": "import time; time.sleep(30)",
            "open file": f"import time; f = open({str(held)!r}); "
                         "print(flush=True); time.sleep(30)"}[sign]
    argv = [sys.executable, "-c", code, *([SID] if sign == "command line" else [])]
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(dst)}
    agent = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE)
    try:
        if sign == "registration":  # Claude's own record of the session, under the agent's pid
            start = T.proc_stat(agent.pid)[19]
            (dst / "sessions").mkdir()
            (dst / f"sessions/{agent.pid}.json").write_text(json.dumps(
                {"pid": agent.pid, "sessionId": SID, "procStart": start}))
        if sign == "unreadable":  # half written, or whatever: it could be this session's
            (dst / "sessions").mkdir()
            (dst / "sessions/1.json").write_text("{")
        if sign == "open file":
            agent.stdout.readline()  # open by now
        for flags in ({}, {"replace": True}, {"resume_existing": True}):
            r = moving(".claude-personal", **flags)  # the sheet's first tap included
            assert r.status_code == 409 and "running on that account" in r.json()["detail"]
    finally:
        agent.kill()
        agent.wait()
    (dst / "sessions/1.json").unlink(missing_ok=True)
    assert moving(".claude-personal", resume_existing=True).status_code == 200
    assert moving(".claude-personal", replace=True, resume_existing=True).status_code == 400


def test_a_move_closes_only_on_the_window_showing_its_session(monkeypatch):
    monkeypatch.setattr(S, "MOVE_START_S", 0)
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: 0))  # no time passes
    monkeypatch.setattr(T, "find_pane", lambda _id: T.Pane("work", "2", "w", "0", "%42", "codex",
                                                          "t", pid="7"))
    monkeypatch.setattr(T, "capture_pane", lambda _id: "screen")
    seen = []
    def identify(pid, screen, expected, title):  # as Expunge reads the new window
        seen.append((pid, screen, expected))
        if expected != "thread-1":
            raise expunge.Refused("this pane is running a different session now")
        return SimpleNamespace(session_id=expected)
    monkeypatch.setattr(expunge, "identify", identify)
    assert S._resumed("%42", "thread-1") and not S._resumed("%42", "thread-2")
    assert seen == [("7", "screen", "thread-1"), ("7", "screen", "thread-2")]
    monkeypatch.setattr(T, "capture_pane", lambda _id: (_ for _ in ()).throw(
        subprocess.CalledProcessError(1, "tmux")))
    assert not S._resumed("%42", "thread-1")  # tmux gone: not shown, never an error
    monkeypatch.setattr(T, "capture_pane", lambda _id: "screen")
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=iter([0, 6]).__next__))
    assert not S._resumed("%42", "thread-1")  # shown, but only after the deadline
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: 0))
    monkeypatch.setattr(expunge, "identify", lambda *_: {}.tui)  # an odd config: not shown
    assert not S._resumed("%42", "thread-1")


def test_a_bind_mounted_alias_of_its_own_dir_is_refused(home, moving, monkeypatch):
    monkeypatch.setattr(accounts.Path, "samefile", lambda *_: True)  # one dir, two mounts
    r = moving(".claude-personal", replace=True)
    assert r.status_code == 409 and "already on that account" in r.json()["detail"]
    session = expunge.Session("claude", SID, home / ".claude", home / "agent-history", 0, "")
    with pytest.raises(ValueError, match="inside"):
        accounts.copy_session(session, home / ".claude-personal", replace=True)
    assert (home / f".claude/projects/-p/{SID}.jsonl").exists()


def test_a_move_writes_nothing_through_a_link_out_of_the_account(home, moving, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (home / ".claude-personal/projects").symlink_to(tmp_path / "elsewhere")
    r = moving(".claude-personal")
    assert r.status_code == 409 and "links outside" in r.json()["detail"]
    assert not list((tmp_path / "elsewhere").iterdir())
    (tmp_path / "elsewhere/-p").mkdir()  # another account's copy, seen through the link
    (tmp_path / f"elsewhere/-p/{SID}.jsonl").write_text("theirs\n")
    for flags in ({"replace": True}, {"resume_existing": True}):
        r = moving(".claude-personal", **flags)
        assert r.status_code == 409 and "links outside" in r.json()["detail"]
    assert (tmp_path / f"elsewhere/-p/{SID}.jsonl").read_text() == "theirs\n"


def test_a_link_inside_an_older_copy_refuses_its_resume(home, moving, tmp_path):
    (tmp_path / "outside.jsonl").write_text("{}\n")
    dst = home / f".claude-personal/projects/-p/{SID}/subagents"
    dst.mkdir(parents=True)
    (dst.parent.parent / f"{SID}.jsonl").write_text("{}\n")
    (dst / "x.jsonl").symlink_to(tmp_path / "outside.jsonl")
    r = moving(".claude-personal", resume_existing=True)
    assert r.status_code == 409 and "links outside" in r.json()["detail"]


def test_a_link_inside_the_session_refuses_the_move(home, moving, tmp_path):
    (tmp_path / "outside.jsonl").write_text('{"keep": 1')
    (home / f".claude/projects/-p/{SID}/subagents/x.jsonl").symlink_to(tmp_path / "outside.jsonl")
    assert moving(".claude-personal").status_code == 409
    assert (tmp_path / "outside.jsonl").read_text() == '{"keep": 1'
    assert not (home / ".claude-personal/projects").exists()


def test_a_move_whose_agent_cannot_start_copies_nothing(home, moving, monkeypatch):
    # Nowhere on the PATH the window would get, which the install folders follow.
    monkeypatch.setattr(S.shutil, "which",
                        lambda c, path=None: c if (path or "").split(":")[0] == "/s" else None)
    assert moving(".claude-personal").status_code == 400
    assert not (home / ".claude-personal/projects").exists()
    # A session's own PATH, which the window inherits, wins over the server's.
    monkeypatch.setattr(T, "show_env", lambda session=None, **_: {"PATH": "/s"} if session else {})
    assert moving(".claude-personal").status_code == 200


def test_exit_types_the_agents_own_exit_into_that_pane_only(client, moving, monkeypatch):
    sent = []
    monkeypatch.setattr(T, "send_keys", lambda *a, **k: sent.append((a, k)))
    def exit_():
        return client.post("/api/panes/%9/exit", json={"birth": "1", "session_id": SID})
    assert exit_().status_code == 200
    (args, kw), = sent
    assert args == ("%9", "/exit") and kw["expected_pid"] == ""
    def broken(*_a, **_k):
        raise OSError("no tmux")
    monkeypatch.setattr(T, "send_keys", broken)
    assert exit_().status_code == 500
    def gone(*_a):
        raise S.HTTPException(409, "the agent exited")
    def changed(*_a, **k):  # the agent exited while the send waited for the pane's lock
        monkeypatch.setattr(S, "_pane_session", gone)
        k["guard"]()
    monkeypatch.setattr(T, "send_keys", changed)
    assert exit_().status_code == 409
    assert "kill" not in str(client.calls)


def test_a_move_refuses_nested_dirs_and_a_session_with_no_transcript(home, moving):
    nested = _signed_in(home / ".claude/inner", "u-in")
    accounts.add("claude", str(nested), "Inner", [])
    assert moving(".claude/inner").status_code == 409  # copytree would chase its own copy
    (home / f".claude/projects/-p/{SID}.jsonl").write_text('{"first rec')  # mid first write
    assert moving(".claude-personal").status_code == 409
    (home / f".claude/projects/-p/{SID}.jsonl").unlink()  # registered, nothing written yet
    assert moving(".claude-personal").status_code == 409
    assert not (home / ".claude-personal/projects").exists()


def test_a_record_still_being_written_is_left_out_of_the_copy(home, moving):
    (home / f".claude/projects/-p/{SID}.jsonl").write_text('{"type": "user"}\n{"type": "assi')
    (home / f".claude/projects/-p/{SID}/subagents/agent-1.jsonl").write_text(
        "{}\n" + "x" * 70000)  # a cut record longer than the chunk read back
    assert moving(".claude-personal").status_code == 200
    dst = home / ".claude-personal/projects/-p"
    assert (dst / f"{SID}.jsonl").read_text() == '{"type": "user"}\n'
    assert (dst / f"{SID}/subagents/agent-1.jsonl").read_text() == "{}\n"


def test_a_move_that_fails_partway_leaves_nothing_behind(home, moving, monkeypatch):
    def broken(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(accounts.shutil, "copytree", broken)
    assert moving(".claude-personal").status_code == 500
    assert not list((home / ".claude-personal").glob(f"**/{SID}*"))


def test_a_codex_thread_moves_with_its_resumed_segments(home):
    day = home / ".codex/sessions/2026/10/09"
    day.mkdir(parents=True)
    for name in (f"T09-00-00-{SID}.jsonl", f"T10-00-00-{SID}_2.jsonl"):
        (day / f"rollout-2026-10-09{name}").write_text("{}\n")
    session = expunge.Session("codex", SID, home / ".codex", home / "agent-history", 0, "")
    assert len(accounts.copy_session(session, home / ".codex2")) == 2
    assert len(list((home / ".codex2/sessions/2026/10/09").iterdir())) == 2


def test_a_session_moves_to_the_other_agent_in_a_new_window(client, home, moving, monkeypatch):
    carried = []
    monkeypatch.setattr(S.agent_move, "move", lambda *a: carried.append(a) or "thread-1")
    r = moving(".codex2", agent="codex")
    assert r.status_code == 200, r.text
    assert [(a[1], a[2], a[3]) for a in carried] == [("codex", home / ".codex2", os.getcwd())]
    argv = next(a for a in client.calls if a[0] == "new-window")
    assert argv[argv.index("--") + 1:] == [
        "env", f"CODEX_HOME={home}/.codex2", "codex", "resume", "thread-1",
        S.agent_move.note(carried[0][0], os.getcwd(), T.server_path())]
    assert "kill" not in str(client.calls)  # the source pane is never touched
    assert moving(".claude-personal", agent="codex").status_code == 404  # not a Codex account
    monkeypatch.setattr(S.agent_move, "move", lambda *_: (_ for _ in ()).throw(
        LookupError("this session has no transcript to move yet")))
    r = moving(".codex2", agent="codex")
    assert r.status_code == 409 and "no transcript" in r.json()["detail"]


def test_a_send_closes_its_window_only_once_the_new_agent_started(client, home, moving,
                                                                  monkeypatch):
    kills, pane, session = [], *S._pane_session("%9", "1", SID)[:2]
    shown = []  # the sheet's binding, rechecked before closing: a raise is a changed pane
    monkeypatch.setattr(S, "_handoff_source", lambda *_: shown.pop(0)() or (pane, 0, session, ""))
    monkeypatch.setattr(T, "kill_window", lambda p, pid: kills.append((p, pid)) or [(p, pid)])
    monkeypatch.setattr(S.app.state, "watcher", SimpleNamespace(
        drop_panes=lambda _: None, carry_prs=lambda *_: None, request_reparse=lambda _: None),
        raising=False)
    monkeypatch.setattr(S.agent_move, "move", lambda *_: "thread-1")
    monkeypatch.setattr(S, "_resumed", lambda *_: True)
    monkeypatch.setattr(S, "_shows", lambda *_: True)
    def send(*binding, **flags):
        shown[:] = binding or [lambda: None] * 2
        return moving(".codex2", agent="codex", agent_token="claude:1:1", **flags)
    assert send().json()["closed"] is False and kills == []  # not asked
    r = send(ask="Rewrite the copy", close=True)
    assert r.status_code == 200 and r.json()["closed"] and kills == [("%9", "1")]
    argv = [a for a in client.calls if a[0] == "new-window"][-1]
    assert argv[-1].endswith("wrote for you:\nRewrite the copy")  # its first message
    def changed():
        raise S.HTTPException(409, "the pane runs another session now")
    assert send(lambda: None, changed, close=True).json()["closed"] is False  # another chat
    for ask in ("a\0b", "x" * 1001):  # never reaches the command line
        assert send(ask=ask).status_code in (400, 422)
    assert moving(".codex2", agent="codex", close=True).status_code == 400  # no binding to recheck
    monkeypatch.setattr(T, "kill_window", lambda *_: [])  # a newer pane under the id: kept
    assert send(close=True).json()["closed"] is False
    monkeypatch.setattr(T, "kill_window", lambda p, pid: kills.append((p, pid)) or [(p, pid)])
    monkeypatch.setattr(S, "_shows", lambda *_: False)  # gone by the last check: not started
    def outcome():  # one send's
        r = send(close=True).json()
        return r["closed"], r["started"]
    assert outcome() == (False, False)
    looks = [True]  # shown at first, gone by the recheck: not started either
    monkeypatch.setattr(S, "_shows", lambda *_: bool(looks and looks.pop()))
    assert outcome() == (False, False)
    monkeypatch.setattr(S, "_shows", lambda *_: True)
    log = home / f".claude/projects/-p/{SID}.jsonl"
    whole = log.read_text()
    log.write_text(whole + '{"type": "assistant"')  # a message still being written: not copied
    assert outcome() == (False, True)
    log.write_text(whole)  # then the source takes a turn mid-send
    monkeypatch.setattr(S.agent_move, "move", lambda *_: log.open("a").write("{}\n") and "thread-1")
    assert outcome() == (False, True)
    monkeypatch.setattr(S, "_resumed", lambda *_: False)  # the window never shows the session
    assert send(close=True).json() == {"ok": True, "pane_id": "%42", "copied": [],
                                       "closed": False, "started": False}
    assert moving(".claude-personal", ask="Rewrite the copy").status_code == 400  # no note
    monkeypatch.setattr(S, "_started", lambda *_: False)  # the agent never shows as running
    assert send(close=True).status_code == 500 and kills == [("%9", "1")]


@pytest.mark.parametrize(("source", "account", "agent", "moved"), [
    ("claude", ".claude-personal", None, SID), ("claude", ".codex2", "codex", "thread-1"),
    ("codex", ".claude-personal", "claude", "thread-1")])
def test_a_move_brings_the_sessions_prs_under_its_new_id(
        home, moving, monkeypatch, source, account, agent, moved):
    pane, session, files = S._pane_session("%9", "1", SID)
    monkeypatch.setattr(S, "_pane_session", lambda *_: (
        pane, replace(session, harness=source, root=home / f".{source}"), files))
    monkeypatch.setattr(S.agent_move, "move", lambda *_: "thread-1")
    w = Watcher(None, use_llm=False)
    monkeypatch.setattr(w._pr_titles, "enrich", list)
    monkeypatch.setitem(S.app.state._state, "watcher", w)
    w._prs["%9"] = [{"repo": "example-org/garden", "number": 4, "session": SID}]
    assert moving(account, **({"agent": agent} if agent else {})).status_code == 200
    card = w._finish({"pane_id": "%42"}, T.Pane("work", "2", "w", "0", "%42", source, "t"))
    assert [p["number"] for p in card["prs"]] == [4]
    assert w.session_prs("%42", moved)[0]["session"] == moved


def _agy(home, name, email, token=antigravity.TOKEN):
    """An agy account dir whose invented token file names its login (antigravity.py)."""
    token = home / name / token
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(json.dumps({"id_token_email": email, "token": {
        "access_token": "fake", "expiry": "2099-01-01T00:00:00Z"}}))
    return home / name


def test_an_antigravity_account_is_a_dir_its_flag_runs_on(client, home):
    work = str(_agy(home, ".gemini-work", "kay@example.org",
                    "antigravity-cli/antigravity-oauth-token-unified"))
    _agy(home, ".gemini-work", "old@example.org")  # an older build's, left behind: agy 1.6.3's wins
    (home / ".gemini-notes").mkdir()  # no antigravity-cli: Gemini CLI's, say
    found = _by_dir(home)
    assert (found["~/.gemini-work"]["provider"], found["~/.gemini-work"]["name"]) == (
        "antigravity", "kay@example.org")
    assert "~/.gemini" not in found and "~/.gemini-notes" not in found
    bin_dir = home / "bin"  # an agy that says what it was given
    executable(bin_dir / "agy", '#!/bin/sh\necho "$SSH_TTY $*"\n')
    path = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}
    out = subprocess.run(accounts.command("antigravity", work, "agy --model m"), check=True,
                         text=True, capture_output=True, env=path).stdout
    assert out == f"1 --model m --gemini_dir={work}\n"
    assert accounts.command("antigravity", str(home / ".gemini"), ["agy", "-r", SID]) == [
        "env", "-u", "SSH_TTY", "agy", "-r", SID]  # the default, on the keyring's login
    source = f"{work}/antigravity-cli/brain/{SID}/.system_generated/logs/transcript.jsonl"
    assert accounts.resume_command({"harness": "antigravity", "source": source,
                                    "resume_argv": ["agy", "--conversation", SID]}) == [
        "env", "SSH_TTY=1", "agy", f"--gemini_dir={work}", "--conversation", SID]
    assert [antigravity.flag(a) for a in (["agy", f"--gemini_dir={work}"], ["agy"])] == [work, None]
    for fixed in ("AGY_ADC_AUTH=true agy", "sh -c agy", "'agy"):  # it keeps its own account
        assert S._launcher({"label": "x", "command": fixed, "icon": "antigravity",
                            "provider": "antigravity"})["provider"] == ""
    assert antigravity.pinnable("~/bin/agy --model m")
    r = client.post("/api/windows", json={"session": "work", "launcher": "Antigravity",
                                          "account": work})
    assert r.status_code == 200, r.text
    argv = next(a for a in client.calls if a[0] == "new-window")
    assert argv[argv.index("--") + 1:] == [
        "env", "SSH_TTY=1", "sh", "-c", 'agy "$@"', "sh", f"--gemini_dir={work}"]
    client.calls.clear()
    # Its one signed-in account, not ~/.gemini: no session default to fall back on, so it goes.
    r = client.post("/api/windows", json={"session": "work", "launcher": "Antigravity"})
    assert r.status_code == 200, r.text
    assert next(a for a in client.calls if a[0] == "new-window")[-1] == f"--gemini_dir={work}"


def test_an_antigravity_conversation_moves_with_what_its_database_has_not_saved(home, monkeypatch):
    src, dst = _agy(home, ".gemini", "me@example.org"), _agy(home, ".gemini-w", "kay@example.org")
    data = src / antigravity.DATA
    (data / f"brain/{SID}/.system_generated/logs").mkdir(parents=True)
    (data / f"brain/{SID}/.system_generated/logs/transcript.jsonl").write_text("{}\n")
    for made in ("notes.jsonl", ".system_generated/logs/steps.jsonl"):  # the agent's: no newline
        (data / f"brain/{SID}/{made}").write_text('{"made by": "the agent"}')
    (data / "conversations").mkdir()
    live = sqlite3.connect(data / f"conversations/{SID}.db")  # agy's, still writing
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("CREATE TABLE steps (said TEXT)")
    live.execute("INSERT INTO steps VALUES ('plan a bird feeder')")
    live.commit()  # in the write-ahead log alone, while it stays open
    try:
        session = expunge.Session("antigravity", SID, src, home / "agent-history", 0, "")
        accounts.copy_session(session, dst)
    finally:
        live.close()
    copied = dst / antigravity.DATA
    assert [p.name for p in (copied / "conversations").iterdir()] == [f"{SID}.db"]  # no log
    assert (copied / f"conversations/{SID}.db").stat().st_mode & 0o077 == 0  # private
    with contextlib.closing(sqlite3.connect(copied / f"conversations/{SID}.db")) as db:
        assert db.execute("SELECT said FROM steps").fetchall() == [("plan a bird feeder",)]
    assert (copied / f"brain/{SID}/.system_generated/logs/transcript.jsonl").exists()
    for made in ("notes.jsonl", ".system_generated/logs/steps.jsonl"):
        assert (copied / f"brain/{SID}/{made}").read_text() == '{"made by": "the agent"}'
    assert accounts.holds("antigravity", SID, str(dst))
    assert sorted(p["dir"] for p in accounts.holders("antigravity", SID)) == [str(src), str(dst)]
    # A copy that can't be made whole replaces nothing: a file that can't be read, or a
    # database, corrupt or locked past SNAPSHOT_S (a slow one that finishes is kept).
    (copied / f"brain/{SID}/only-here.txt").write_text("kept")
    unreadable = data / f"brain/{SID}/notes.jsonl"
    unreadable.chmod(0)
    with pytest.raises(OSError):  # shutil.Error, from copytree
        accounts.copy_session(session, dst, replace=True)
    unreadable.chmod(0o600)
    assert (copied / f"brain/{SID}/only-here.txt").read_text() == "kept"
    real = Path.replace
    def full(path, to):  # the disk fills as the new copy goes in, the older one moved aside
        if "new" in path.parts and path.name == SID:
            raise OSError(28, "No space left on device")
        return real(path, to)
    monkeypatch.setattr(Path, "replace", full)
    with pytest.raises(OSError, match="No space"):
        accounts.copy_session(session, dst, replace=True)
    monkeypatch.setattr(Path, "replace", real)
    assert (copied / f"brain/{SID}/only-here.txt").read_text() == "kept"  # put back
    with contextlib.closing(sqlite3.connect(copied / f"conversations/{SID}.db")) as db:
        assert db.execute("SELECT said FROM steps").fetchall() == [("plan a bird feeder",)]
    assert [p.name for p in dst.iterdir()] == [antigravity.DATA]  # no staging left behind
    monkeypatch.setattr(accounts, "SNAPSHOT_S", -1)
    assert accounts.copy_session(session, dst, replace=True)
    assert not (copied / f"brain/{SID}/only-here.txt").exists()  # the older copy, replaced
    (data / f"conversations/{SID}.db").unlink()
    with contextlib.closing(sqlite3.connect(data / f"conversations/{SID}.db")) as held:
        held.execute("CREATE TABLE steps (said TEXT)")
        held.execute("BEGIN EXCLUSIVE")
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            accounts.copy_session(session, dst, replace=True)
        assert time.monotonic() - began < 4  # by SNAPSHOT_S, not sqlite's 5s busy timeout
        held.rollback()
    (data / f"conversations/{SID}.db").write_bytes(b"not a database, but not empty either")
    with pytest.raises(OSError, match="database"):
        accounts.copy_session(session, dst, replace=True)
    with contextlib.closing(sqlite3.connect(copied / f"conversations/{SID}.db")) as db:
        assert db.execute("SELECT said FROM steps").fetchall() == [("plan a bird feeder",)]
    assert (copied / f"brain/{SID}/notes.jsonl").exists()
    assert [p.name for p in dst.iterdir()] == [antigravity.DATA]  # no staging left behind


def test_each_antigravity_account_meters_and_badges_its_own_login(home, monkeypatch):
    work = _agy(home, ".gemini-work", "kay@example.org")
    (work / antigravity.DATA / "settings.json").write_text("{}")  # its credits off
    quota = google_quota.GoogleQuota(read=lambda item: json.dumps({
        "token": {"access_token": "k", "expiry": "2099-01-01T00:00:00Z"},
        "id_token_email": "me@example.org"}).encode())
    (home / ".gemini" / antigravity.DATA).mkdir(parents=True)
    envs = [("antigravity", {antigravity.FLAG: str(work)}, "%1"),
            ("antigravity", {antigravity.FLAG: str(home / ".gemini")}, "%2")]
    found = quota.accounts(envs, [work])
    assert {k: (a["homes"], a["panes"]) for (t, k), a in found.items() if t == "antigravity"} == {
        "me@example.org": ([home / ".gemini"], ["%2"]),  # the keyring's, for the default
        "kay@example.org": ([work], ["%1"])}
    quota.hidden = lambda: [str(work)]  # a removed dir is not metered, even with a pane on it
    assert list(quota.accounts(envs)) == [("antigravity", "me@example.org")]
    monkeypatch.setattr(plan_usage, "google_envs", lambda *_: envs)
    agy = [p for p in accounts.report([], str)["profiles"] if p["provider"] == "antigravity"]
    assert {p["tilde"]: (p["panes"], "credits_off" in p) for p in agy} == {
        "~/.gemini-work": (["%1"], True)}


def test_an_antigravity_conversation_holding_only_its_lock_is_open(home, monkeypatch):
    work = _agy(home, ".gemini-work", "kay@example.org")
    lock = work / antigravity.PRESENCE / f"{SID}.lock"
    lock.parent.mkdir()
    lock.touch()
    session = expunge.Session("antigravity", SID, home / ".gemini", home / "agent-history", 0, "")
    assert not accounts.running(session, work)
    with subprocess.Popen(["sh", "-c", 'exec 3<"$0"; echo; read -r _', lock],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as p:
        p.stdout.readline()  # opened by /resume: no id on its command line
        try:
            readlink = os.readlink
            def first_closed(path):  # a descriptor closed between the listing and its read
                if str(path).endswith("/fd/0"):
                    raise FileNotFoundError(path)
                return readlink(path)
            monkeypatch.setattr(accounts.os, "readlink", first_closed)
            assert accounts.running(session, work, [str(p.pid)])
        finally:
            p.stdin.close()


def test_an_expired_login_keeps_its_pane_and_meter(home):
    """A headless host: no keyring, the default's token file expired, its one pane open."""
    token = _agy(home, ".gemini", "me@example.org") / antigravity.TOKEN
    token.write_text(token.read_text().replace("2099", "2001"))
    quota = google_quota.GoogleQuota(read=lambda item: None)
    found = quota.accounts([("antigravity", {antigravity.FLAG: str(home / ".gemini")}, "%1")])
    account = found["antigravity", "me@example.org"]
    assert account["panes"] == ["%1"]
    with pytest.raises(PermissionError):  # PlanUsage reads it as "unavailable"
        quota.fetch("antigravity", account, time.time(), {})


def test_animations_are_named_and_turned_off_only_on_a_listed_account(client, home, monkeypatch):
    monkeypatch.setattr(animations, "SETTINGS", {
        p: (name, home / "none", *rest) for p, (name, _, *rest) in animations.SETTINGS.items()})
    settings, codex = home / ".claude/settings.json", home / ".codex/config.toml"
    settings.write_text('{"model": "opus"}')
    codex.write_text("[tui]\nanimations = false\nwhimsy = false\n")
    assert {d for d, p in _by_dir(home).items() if p.get("animated")} == {
        "~/.claude", "~/.claude-personal", "~/.codex2"}
    assert json.loads(settings.read_text()) == {"model": "opus"}  # looking writes nothing

    def still(path):
        return client.put("/api/accounts", json={"dir": str(path), "still": True})
    assert still(home / ".claude").status_code == 200
    assert json.loads(settings.read_text()) == {"model": "opus", "prefersReducedMotion": True}
    assert "animated" not in _by_dir(home)["~/.claude"]
    assert still(home / ".claude-old").status_code == 404
    assert not (home / ".claude-old/settings.json").exists()
    (home / ".codex2/config.toml").write_text("[tui")
    refused = still(home / ".codex2")
    assert refused.status_code == 422 and "left as it is" in refused.json()["detail"]
