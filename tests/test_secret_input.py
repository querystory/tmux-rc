"""Password prompts, end to end against a private tmux server: detected from the tty's
echo flag and the cursor's row, answered through the composer's secret field, and never
put in argv or the audit trail."""

import logging
import os
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from openbus import server, tmux, watcher
from tests.helpers import until

AT_PROMPT = tmux.at_password_prompt  # the real one: conftest stubs it for unit tests
CAPTURE_PANES = tmux.capture_panes  # likewise

SECRET = "hunter2-correct-horse"


def test_password_prompts_are_detected_answered_and_never_logged(
        private_tmux, caplog, monkeypatch, tmp_path):
    argvs, run = [], tmux._run
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **kw: argvs.append(args)
                        or run(args, *a, **kw))
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: tmux.find_pane(pane_id).pid)
    monkeypatch.setattr(tmux, "at_password_prompt", AT_PROMPT)
    # Raw keys and bracketed paste left on by an earlier app, as sudo met them in the field:
    # a job of a job-control shell, so the foreground is not the shell.
    reader = tmp_path / "reader.sh"
    reader.write_text('read -s -p "Password: " x; echo; echo "got:${#x}:$x"')
    prompt = private_tmux(
        f"""bash -c 'set -m; printf "\\033[?2004h"; stty -icanon -isig; bash {reader}; sleep 30'""")
    # The prompt wraps over a dozen rows: the cursor's row alone has no "password" in it.
    user = "x" * 900
    canonical = private_tmux(f"""bash -c 'read -s -p "[sudo] password for {user}-x: " x'""")
    echoing = private_tmux("cat")
    # Idle readline with an empty PS1 after `printf "Password: "`: echo off, the cursor
    # row says "Password:", but the shell itself is reading, raw.
    shell = private_tmux("env PS1= bash --norc -i")
    tmux._run(["send-keys", "-t", shell, "printf 'Password: '", "Enter"])
    # A full-screen app runs with echo off too, like an agent TUI, vim or an idle shell:
    # a "password:" on the screen but not on the cursor's row is not a prompt.
    raw = private_tmux("""python3 -c 'import sys, tty; print("Password:", flush=True); \
tty.setraw(0); sys.stdin.read(1)'""")
    # An agent a script started, its input box holding a draft that reads like a prompt.
    boxes = []
    for folder in ("tools", "Agent Tools"):
        agent, start = tmp_path / folder / "codex", tmp_path / folder / "start.sh"
        agent.parent.mkdir()
        agent.write_text('import sys, tty; tty.setraw(0)\n'
                         'print("> the map pin: ", end="", flush=True); sys.stdin.read()')
        start.write_text(f"python3 '{agent}'\n:")
        boxes.append(private_tmux(f"""bash -c 'set -m; bash "{start}"; sleep 30'"""))
    box, spaced = boxes
    pane = lambda pane_id: tmux.find_pane(pane_id)  # noqa: E731 - fresh flags per read
    assert until(lambda: pane(prompt).secret and pane(canonical).secret)
    assert until(lambda: "Password:" in tmux.capture_pane(prompt))
    assert not pane(echoing).secret
    assert until(lambda: "Password:" in tmux.capture_pane(raw))
    time.sleep(0.2)  # let python reach setraw
    assert not pane(raw).secret
    assert until(lambda: tmux.capture_pane(shell).rstrip().endswith("Password:"))
    assert not pane(shell).secret
    assert until(lambda: all("map pin:" in tmux.capture_pane(b) for b in boxes))
    with monkeypatch.context() as m:  # macOS: ps alone names the agent
        m.setattr(tmux, "proc_read", lambda pid, name: "")
        assert not tmux._prompt_line("> the map pin: ", pane(box).tty)
    assert not pane(box).secret
    tmux.send_keys(box, "blue", enter=False)  # the rest of the draft still goes

    # Piggybacked capture_pane(mark_dim=True, pane=p) reads secret in the same single
    # tmux call on Linux (/proc) for every pane, and on macOS for echoing and idle-shell
    # panes; non-shell echo-off panes without a pre-capture foreground sample fall back
    # to a fresh Pane.secret check.
    has_proc = os.path.exists("/proc/self/stat")
    assert not (has_proc and pane(spaced).secret)
    for pane_id, expected in ((prompt, True), (canonical, True), (echoing, False),
                              (raw, False), (shell, False), (box, False)):
        fresh = pane(pane_id)
        argvs.clear()
        tmux.capture_pane(fresh.id, mark_dim=True, pane=fresh)
        assert len(argvs) == 1
        stamped = {}
        watcher._stamp_identity(stamped, fresh)
        assert stamped["secret"] is expected
        if has_proc or pane_id in (echoing, shell):
            assert len(argvs) == 1
        else:
            assert len(argvs) <= 2

    # A batch carries each pane's prompt check too, in the same one tmux call.
    fresh = [pane(p) for p in (prompt, canonical, echoing, raw, shell)]
    private_tmux.argvs.clear()
    assert set(CAPTURE_PANES(fresh, mark_dim=True)) == {p.id for p in fresh}
    assert [p.secret for p in fresh] == [True, True, False, False, False]
    if has_proc:
        assert len(private_tmux.argvs) == 1

    state = {}
    watcher._stamp_identity(state, pane(prompt))
    assert state["secret"] is True
    # A long-polling page must wake for it: the screen need not change with the tty.
    fp = watcher.Watcher._deck_fp
    assert fp([state]) != fp([{**state, "secret": False}])

    server.app.state.watcher = SimpleNamespace(request_reparse=lambda p: None)
    client = TestClient(server.app)
    caplog.set_level(logging.INFO)

    def compose(pane_id, **fields):
        files = [(name, (None, text)) for name, text in fields.items()]
        return client.post(f"/api/panes/{pane_id}/compose", files=files).status_code

    def send(**body):
        return client.post(f"/api/panes/{prompt}/send", json=body).status_code

    # A stale page cannot type a password into a pane that echoes.
    assert compose(echoing, secret=SECRET) == 409
    # Plain text is refused at the prompt: it would ride send-keys argv and the audit line.
    # So is a "key name" tmux would just type.
    assert send(keys=SECRET) == 409
    assert send(keys=SECRET, literal=False) == 409
    assert compose(prompt, secret="é" * 2049) == 413
    # One line only: the rest of a multi-line "password" would run as the shell's input.
    assert compose(prompt, secret=f"{SECRET}\nls") == 400
    assert compose(prompt, text=SECRET) == 409
    assert compose(prompt, secret=SECRET, text="x") == 400

    assert compose(prompt, secret=SECRET) == 200
    assert until(lambda: f"got:{len(SECRET)}:{SECRET}" in tmux.capture_pane(prompt))
    assert until(lambda: not pane(prompt).secret)  # `sleep` runs with echo back on

    assert not any(SECRET in " ".join(args) for args in argvs)
    assert SECRET not in caplog.text
    assert "AUDIT compose" in caplog.text and "secret" in caplog.text
    assert not tmux._run(["list-buffers"]).strip()  # the one-shot buffer is gone
