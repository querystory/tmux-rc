"""classify() is now a raw-JSON pipe: it returns the LLM's dict (plus pane_id/label),
with a waiting-override for question/rewind and a no-LLM heuristic fallback."""

import textwrap

import pytest

from openbus import classify as classify_mod
from openbus import tmux
from openbus.classify import VISIBLE_SCREEN, _unsuggested, bootstrap, classify
from openbus.tmux import Pane


def test_opaque_session_identifiers_are_not_titles():
    for name in ("00000000-0000-7000-8000-000000000001", " ABCDEF0123456789 "):
        result = classify(_pane(), "text", _llm({"session": name, "activity": "idle"}))
        assert "session" not in result
    for name in ("gpt-5 migration", "csv-export-retry", "Review 4955", "deadbeef"):
        capture = f"› input\n{name} · gpt-6-sol · ~/src/app"
        result = classify(_pane("node"), capture, _llm({
            "tool": "codex", "session": name, "activity": "idle",
        }))
        assert result["session"] == name


def test_reset_time_rides_only_on_a_quota_blocked_pane():
    blocked = {"tool": "claude", "activity": "quota_blocked", "resets": "2:10pm"}
    assert classify(_pane("node"), "text", _llm(blocked))["resets"] == "2:10pm"
    assert "resets" not in classify(_pane("node"), "text", _llm({**blocked, "activity": "idle"}))
    worker = {"label": "Resize photos", "state": "running"}
    r = classify(_pane("node"), "text", _llm({**blocked, "subagents": [worker]}))
    assert (r["subagents"][0]["state"], r["agents"]) == ("quota_blocked", 0)  # it shares the limit


def test_a_quota_blocked_pane_keeps_nothing_from_the_turn_before():
    # The limit hit after a closing question: the notice sits under the empty input box, so
    # the finished turn still reads as asking. The model's quota read stands, reset time kept.
    notice = "\n  Usage limit reached · continuing automatically at 2:10pm"
    screen = _auto_screen("Want me to merge it?") + notice
    read = {"tool": "claude", "activity": "quota_blocked", "resets": "2:10pm",
            "offers": ["merge it"]}
    for extra in ({}, {"question": {"prompt": "Want me to merge it?", "answer_style": "text"}}):
        r = classify(_pane("claude"), screen, _llm({**read, **extra}))
        assert (r["activity"], r.get("resets"), r.get("question"), r.get("offers")) == (
            "quota_blocked", "2:10pm", None, None)
    # A misquoted question would send the re-read a viewport cut above the notice: the quota
    # read drops its ask first, so nothing is re-read and nothing overwrites it.
    calls = []
    def llm(system, screen, **_):
        calls.append(screen)
        return {**read, "question": {"prompt": "Merge now?", "answer_style": "text"}}
    r = classify(_pane("claude"), screen, llm)
    assert (r["activity"], r.get("resets"), r.get("question"), len(calls)) == (
        "quota_blocked", "2:10pm", None, 1)
    # A first read that misquotes the ask is re-read; a re-read that says quota_blocked and
    # quotes any ask still waits on nothing.
    for ask in ("Want me to merge it?", "Merge right now?"):  # supported or not
        answers = [{"tool": "claude", "activity": "waiting", "waiting_on": "user",
                    "question": {"prompt": "Merge now?", "answer_style": "text"}},
                   {**read, "question": {"prompt": ask, "answer_style": "text"}}]
        r = classify(_pane("claude"), screen, lambda *_a, _q=answers, **_k: _q.pop(0))
        assert (r["activity"], r.get("resets"), r.get("question"), answers) == (
            "quota_blocked", "2:10pm", None, [])


def test_a_signed_out_pane_offers_only_the_command_its_notice_names():
    screen = "❯ keep going\n  ⎿  Login reached its time limit · Please run /login\n\n❯ "
    read = {"tool": "claude", "activity": "quota_blocked", "block": "signed_out",
            "offers": ["/login", "Run /login now"],
            "question": {"prompt": "Please run /login", "answer_style": "text"}}
    replies = []
    r = classify(_pane("claude"), screen, _llm(read), replies_fn=lambda *a: replies.append(a))
    assert (r["block"], r.get("offers"), r.get("question"), replies) == (
        "signed_out", ["/login"], None, [])
    # A command the screen does not show is no offer; a kind the prompt does not list is dropped.
    no_credit = {**read, "block": "no_credit", "offers": ["/billing"]}
    r = classify(_pane("claude"), screen, _llm(no_credit))
    assert (r["block"], r.get("offers")) == ("no_credit", None)
    r = classify(_pane("claude"), screen, _llm({**read, "block": None}))  # a usage limit
    assert (r.get("offers"), r.get("question")) == (None, None)
    assert "block" not in classify(_pane("claude"), screen, _llm({**read, "block": "banned"}))
    assert "block" not in classify(_pane("claude"), screen, _llm({**read, "activity": "idle"}))
    # Only the tool's own command, as the screen shows it: not an older reply or `! command`.
    older = "● Done. Run it yourself:\n\n  ! make tea\n\n" + screen
    for offers in (["Please run /login", "/login"], ["! make tea"]):
        r = classify(_pane("claude"), older, _llm({**read, "offers": offers}),
                     reply="Then:\n```\n/login old-instructions\n```")
        assert r.get("offers") == (["/login"] if "/login" in offers else None)
    # omp's idle title says the turn ended, not that the next message can get through.
    r = classify(_pane("omp", "π > notes"), screen, _llm({**read, "tool": "omp"}))
    assert (r["activity"], r["block"]) == ("quota_blocked", "signed_out")


def test_offers_are_the_models_text_held_to_the_screen():
    screen = "● Run it yourself:\n\n  ! gh pr merge 7 --squash\n\n❯ "
    offered = classify_mod.screen_offers(["! gh pr merge 7 --squash", "ship it"], screen)
    assert offered == ["! gh pr merge 7 --squash"]  # "ship it" is not on the screen
    assert classify_mod.screen_offers(["no"], "● Should I publish it now?\n\n❯ ") == []
    # What to send is the model's: an offer without "! " is sent as it gave it.
    assert classify_mod.screen_offers(["gh pr merge 7 --squash"], screen) == [
        "gh pr merge 7 --squash"]
    sep = "! printf %s 'a\u2028b'"  # a Unicode line separator inside a quote is no row break
    assert classify_mod.screen_offers([sep], f"● Run:\n\n  {sep}\n\n❯ ") == [sep]
    nbsp = "! echo a\u00a0\nb"  # a no-break space at a wrap is the command's, not padding
    assert classify_mod.screen_offers([nbsp], "● Run:\n\n  ! echo a\u00a0\n  b\n\n❯ ") == [
        "! echo a\u00a0 b"]
    # A no-break space ending the command is the filename's, so it is kept too.
    stat = "● Run:\n\n  ! stat -- draft\u00a0\n\n❯ "
    assert classify_mod.screen_offers(["! stat -- draft\u00a0"], stat) == [
        "! stat -- draft\u00a0"]
    # A command bash cannot read whole, or one ending in a continuation, is no offer.
    for row in ("! for k in a b", "! make deploy \\"):
        assert classify_mod.screen_offers([row], f"● Then:\n\n  {row}\n\n❯ ") == []
    # A command only a notice above the final message names is no offer.
    notice = "  ⎿  1 action blocked · /permissions to review\n\n● Allow it and I'll finish.\n\n❯ "
    assert classify_mod.screen_offers(["! /permissions"], notice) == []
    # A bare command alone on its rows is handed over, notes on background agents below
    # included; the same command in an older turn is not.
    final = '● Ready:\n\n  make tea\n\n● Agent "brew" finished · 1m\n\n❯ '
    assert classify_mod.screen_offers(["! make tea"], f"❯ go\n\n{final}") == ["! make tea"]
    assert classify_mod.screen_offers(["! make tea"], f"{final}ok\n\n● Done.\n\n❯ ") == []


def test_a_copyable_the_model_sends_is_offered():
    # Live: a numbered item hands over a wrapped `! command`, notes follow; the model gives
    # the copyable its `send`, which leads the offers (_fold_sends).
    name = "155_claude_handoff_mid_list_before_notes"
    command = _sample(name, "expected")["offers"][0]
    copyable = {"label": "Command", "text": command[2:], "send": command}
    result = classify(_pane("claude"), _sample(name),
                      _llm({"tool": "claude", "activity": "idle", "copyables": [copyable]}))
    assert result["offers"] == [command] and result["waiting_on"] == "user"
    # A copyable with no `send` is only copied.
    del copyable["send"]
    result = classify(_pane("claude"), _sample(name),
                      _llm({"tool": "claude", "activity": "idle", "copyables": [copyable]}))
    assert "offers" not in result


def _pane(cmd="bash", title="t"):
    return Pane("work", "0", "bash", "0", "%0", cmd, title, "/home/x/proj")


def _llm(payload):
    return lambda system, text: payload


def test_bootstrap_shapes_result_and_flags_history():
    r = bootstrap(
        _pane(),
        "…",
        _llm(
            {
                "name": "  tmux-rc overhaul  ",
                "summary": " shipping PRs #24 and #26 ",
                "working_prs": [{"repo": "querystory/tmux-rc", "number": 245}],
                "events": [{"text": "Merged PR #24"}, {"junk": 1}, "nope"],
            }
        ),
        repository="querystory/tmux-rc",
    )
    assert r["name"] == "tmux-rc overhaul"
    assert r["summary"] == "shipping PRs #24 and #26"
    assert r["events"] == [{"text": "Merged PR #24", "historical": True}]
    assert r["working_prs"] == [{"repo": "querystory/tmux-rc", "number": 245}]


def test_bootstrap_rejects_junk():
    assert bootstrap(_pane(), "…", _llm(["not a dict"])) is None
    assert bootstrap(_pane(), "…", _llm({"summary": 3})) is None
    assert bootstrap(_pane(), "…", lambda s, t: None) is None


def test_bootstrap_rejects_non_title_names():
    for name in ("~/src/app", "/src/app", "docs/metadata-design",
                 "00000000-0000-7000-8000-000000000001"):
        result = bootstrap(_pane("node"), "ordinary history", _llm({
            "summary": "Working on parser behavior", "name": name,
        }))
        assert result["name"] is None


def test_bootstrap_prompt_explains_opencode_model_identity():
    seen = {}

    def llm(system, text):
        seen["prompt"] = system
        return {"summary": "OpenCode session"}

    bootstrap(_pane(cmd="opencode"), "Claude Opus 5.5\nOpenCode 1.18.32", llm)
    assert "OpenCode, omp, and Freehand can run Claude, GPT, or Gemini models" in seen["prompt"]


def test_payload_leads_with_foreground_process():
    seen = {}

    def llm(system, text):
        seen["text"] = text
        return {"tool": "shell", "activity": "idle"}

    classify(_pane(cmd="python3"), "some screen", llm)
    first_line = seen["text"].splitlines()[0]
    assert "foreground process" in first_line and "python3" in first_line


def test_payload_leaves_out_the_input_box_suggestion():
    # The greyed suggestion is nobody's words: the model sees that one is shown, not what
    # it says, in the current frame and the earlier ones alike.
    seen = {}
    box = f"● Done.\n{VISIBLE_SCREEN}\n❯ ⟪placeholder⟫restart the jobs⟪/placeholder⟫"
    classify(_pane("claude"), box, lambda _s, text: seen.update(text=text) or {},
             prior=[box])
    assert "restart the jobs" not in seen["text"] and seen["text"].count("● Done.") == 2
    assert seen["text"].count("❯ ⟪placeholder⟫⟪/placeholder⟫") == 2


def test_an_unmatched_placeholder_marker_keeps_the_rest_of_the_capture():
    # A literal opener printed by a program is no suggestion: the frames after it stay.
    text = f'PLACEHOLDER_OPEN = "⟪placeholder⟫"\n{VISIBLE_SCREEN}\n● Ship it?'
    assert _unsuggested(text) == text
    # An opener among a suggestion's words is one of them: none of the words survive.
    assert _unsuggested("❯ ⟪placeholder⟫explain the ⟪placeholder⟫ mark⟪/placeholder⟫") == "❯ "


def test_no_llm_skips_prompt_composition(monkeypatch):
    def fail():
        raise AssertionError("no-LLM mode must not compose the parser prompt")
    monkeypatch.setattr("openbus.classify.parser_prompt", fail)
    assert classify(_pane("node"), "plain output")["tool"] == "unknown"


def test_foreground_agent_process_beats_selected_model_identity():
    r = classify(
        _pane(cmd="opencode"),
        "Build · Claude Opus 5.5 · Amazon Bedrock\nOpenCode 1.18.32",
        _llm({"tool": "claude", "activity": "idle", "model": "Claude Opus 5.5",
              "tasks": [{"text": "A conversational bullet", "done": False}]}),
    )
    assert r["tool"] == "opencode"
    assert r["model"] == "Claude Opus 5.5"  # backend metadata remains intact
    assert "tasks" not in r


def test_opencode_keeps_an_explicit_task_plan():
    tasks = [{"text": "Add the regression test", "done": False}]
    r = classify(
        _pane(cmd="opencode"),
        "Plan\n☐ Add the regression test\n\nOpenCode 1.18.32",
        _llm({"tool": "opencode", "activity": "running", "tasks": tasks}),
    )
    assert r["tasks"] == tasks


def test_opencode_stale_checklist_does_not_validate_current_bullets():
    r = classify(
        _pane(cmd="opencode"),
        (
            "Plan\n☐ Old implementation step\n\n"
            "Review complete:\n- Logs still use HTTP\nOpenCode 1.18.32"
        ),
        _llm({"tool": "opencode", "activity": "idle",
              "tasks": [{"text": "Logs still use HTTP", "done": False}]}),
    )
    assert "tasks" not in r


def test_opencode_standalone_checkboxes_own_their_line_and_done_state():
    tasks = [{"text": t, "done": False} for t in ("Ship it", "Test it", "Drop it", "Prose")]
    r = classify(
        _pane(cmd="opencode"),
        "Plan\n[✓] Ship it\n[•] Test it\n~[ ] Drop it~\n[ ]\nProse\n\nOpenCode 1.18.32",
        _llm({"tool": "opencode", "activity": "running", "tasks": tasks}),
    )
    assert r["tasks"] == [{"text": "Ship it", "done": True}, tasks[1]]




@pytest.mark.parametrize(("cmd", "title", "tool"), [
    ("omp", "t", "omp"),  # the native binary names itself
    ("bun", "π ⠋ Fix the parser", "omp"),  # a bun install is proven by omp's title
    ("bun", "π: titles off", "omp"),
    ("bun", "π", "omp"),  # titles off and no session label yet
    ("bun", "π calculator", "opencode"),  # a word after π is not a state separator
    ("bun", "πr² calculator", "opencode"),  # no omp separator: the model's read stands
    ("bash", "π > stale title", "opencode"),  # omp has exited; its title lingers
])
def test_omp_identity_comes_from_process_or_title(cmd, title, tool):
    r = classify(_pane(cmd, title), "…", _llm({"tool": "opencode", "activity": "running"}))
    assert r["tool"] == tool


@pytest.mark.parametrize(("spend", "cost"), [
    ("S0.09 (+0.18)", "$0.09 (+$0.18) (sub)"),  # subscription spend plus subagent spend
    ("$0.05", "$0.05"),  # metered
    ("(sub)", "$9"),  # subscription with no spend yet: the row says nothing, model stands
])
@pytest.mark.parametrize("bar", ["▶────4%────╎──272K─", "▶4%────╎──272K─"])  # low %: no dashes
def test_omp_status_row_sets_cost_and_context(spend, cost, bar):
    row = f" ⠋ 1m 3s > ◒ GPT-5.5 > 📁 ~/src > {spend} {bar}◀ 👥 2"
    parsed = {"tool": "omp", "cost": "$9", "working": {"verb": "Delegating"}}
    r = classify(_pane("bun", "π ⠋ x"), f"↻ Delegating\n{row}", _llm(parsed))
    assert (r["cost"], r["context_pct"], r["agents"]) == (cost, 4, 2)
    assert r["working"] == {"verb": "Delegating", "elapsed": "1m 3s"}


@pytest.mark.parametrize(("command", "title", "child", "tool"), [
    # omp behind a shell is proven by its title plus a live omp process
    ("bash", "π ⠧ x", "bun\0/home/x/.bun/bin/omp\0--model\0x\0", "omp"),  # `omp …; exec bash`
    ("bash", "π ⠧ x", "/usr/local/bin/omp\0", "omp"),
    ("bash", "π ⠧ x", "vim\0notes.txt\0", "opencode"),  # omp has exited; its title lingers
    # any agent behind a wrapper (side-by-side's `sh -c 'agy …'`) shares the shell's group
    ("sh", "x", "/home/x/.local/bin/agy\0--sandbox\0", "antigravity"),
    # an npm-installed agent's foreground is `node`; the script it runs names the agent
    ("node", "x", "node\0/opt/nvm/bin/codex\0", "codex"),
    ("node", "x", "node\0/opt/nvm/bin/claude\0--resume\0", "claude"),
    ("node", "x", "node\0server.js\0", "opencode"),  # not an agent: the model decides
    ("node", "x", "node\0--eval=setInterval(()=>{},1000)\0freehand\0", "opencode"),  # not walked
    # a pip/uv-installed Python agent runs as python/python3; the script or -m module names it
    ("python3", "x", "python3\0/opt/venv/bin/freehand\0", "freehand"),
    ("python3.13", "x", "python3.13\0-m\0freehand\0", "freehand"),
    ("python3", "x", "python3\0-u\0/opt/venv/bin/freehand\0", "freehand"),  # switches first
    ("python3", "x", "python3\0-I\0-W\0ignore\0-m\0freehand\0", "freehand"),
    ("python3", "x", "python3\0-mfreehand\0", "freehand"),  # a switch's value attached
    ("python3", "x", "python3\0-W\0\0freehand\0", "freehand"),  # an empty value is one
    ("python3", "x", "python3\0-umfreehand\0", "freehand"),  # switches sharing one dash
    ("python3", "x", "python3\0-c\0import freehand\0", "opencode"),  # inline code: no program
    ("python3", "x", "python3\0-\0freehand\0", "opencode"),  # a script on stdin
    ("python3", "x", "python3\0--\0-m\0freehand\0", "opencode"),  # runs a file named -m
    ("python3", "x", "python3\0--check-hash-based-pycs\0always\0/opt/venv/bin/freehand\0",
     "freehand"),
    ("python3", "x", "python3\0--check-hash-based-pycs\0always\0-m\0freehand\0", "freehand"),
    ("python3", "x", "python3\0server.py\0", "opencode"),  # not an agent: the model decides
    ("python3", "π ⠧ x", "python3\0server.py\0", "opencode"),  # omp title only applies to bun/node
])
def test_host_tool_from_the_process_tree(monkeypatch, command, title, child, tool):
    proc = {("10", "cmdline"): "bash\0", ("10", "task/10/children"): "11 ",
            ("10", "stat"): "10 (bash) S 1 10 10 0 10",
            ("11", "stat"): "11 (x) S 10 10 10 0 10", ("11", "cmdline"): child}
    monkeypatch.setattr(tmux, "proc_read", lambda pid, name: proc.get((pid, name), ""))
    monkeypatch.setattr(classify_mod, "proc_stdin", lambda _pid: "/dev/pts/1")
    pane = Pane("work", "0", "bash", "0", "%0", command, title, "/x", pid="10")
    sent = []
    r = classify(pane, "…", lambda _system, text: sent.append(text) or {"tool": "opencode"})
    assert r["tool"] == tool
    # a wrapper shell's agent is what the model is told runs here, not the shell
    named = tool if command in tmux.SHELLS and tool != "opencode" else command
    assert sent[0].startswith(f"[tmux: this pane's foreground process is '{named}'")


TTY, NULL = "/dev/pts/1", "/dev/null"


@pytest.mark.parametrize(("command", "title", "foreground", "tree", "tool"), [
    # a Freehand job stopped under the shell (group 11), beside a foreground server (group
    # 12) or with the shell itself at its prompt (group 10)
    ("python3", "x", "12", {"11": ("freehand", "11", TTY, "10"),
                            "12": ("python3 server.py", "12", TTY, "10")}, "opencode"),
    ("bash", "x", "10", {"11": ("freehand", "11", TTY, "10"),
                         "12": ("python3 server.py", "12", TTY, "10")}, "opencode"),
    # no job control: a background job shares the shell's group but reads /dev/null
    ("sh", "x", "10", {"11": ("codex exec x", "10", NULL, "10")}, "opencode"),
    ("sh", "x", "10", {"10": ("sh", "10", NULL, "1"), "11": ("codex exec x", "10", NULL, "10")},
     "opencode"),  # ...even when the wrapper's own stdin is /dev/null too
    # an interpreter in front is the foreground job: its agent may read a pipe
    ("node", "x", "10", {"11": ("node /opt/bin/claude -p", "10", "pipe:[7]", "10")}, "claude"),
    # the outermost agent wins: omp running `codex exec` is still omp
    ("sh", "π ⠧ x", "10", {"11": ("omp", "10", TTY, "10"),
                            "12": ("codex exec x", "10", TTY, "11")}, "omp"),
    # agents side by side under one wrapper prove neither: the model decides
    ("sh", "x", "10", {"11": ("claude", "10", TTY, "10"),
                       "12": ("codex", "10", TTY, "10")}, "opencode"),
])
def test_host_tool_walks_only_the_foreground_group(monkeypatch, command, title, foreground,
                                                   tree, tool):
    tree = {"10": ("bash", "10", TTY, "1"), **tree}
    proc = {}
    for pid, (argv, group, _stdin, parent) in tree.items():
        proc[pid, "stat"] = f"{pid} (x) S {parent} {group} 10 0 {foreground}"
        proc[pid, "cmdline"] = argv.replace(" ", "\0")
        kids = parent, f"task/{parent}/children"
        proc[kids] = f"{proc.get(kids, '')} {pid}"
    monkeypatch.setattr(tmux, "proc_read", lambda pid, name: proc.get((pid, name), ""))
    monkeypatch.setattr(classify_mod, "proc_stdin", lambda pid: tree[pid][2])
    pane = Pane("work", "0", "bash", "0", "%0", command, title, "/x", pid="10")
    r = classify(pane, "…", _llm({"tool": "opencode", "activity": "running"}))
    assert r["tool"] == tool


@pytest.mark.parametrize("parsed", [
    {"tool": "omp", "activity": "waiting", "waiting_on": "external"},
    {"tool": "omp", "activity": "idle", "subagents": [{"label": "a", "state": "running"}]},
    None,  # failed parse: the title alone is the read
])
def test_omp_idle_title_retires_stale_job_rows(parsed):
    r = classify(
        _pane("bun", "π > omp-play"),
        "ⓘ waiting on 1 of 2 jobs 1 done\n π > ◒ GPT-5.5 > 🌳 tmux-rc",
        _llm(parsed),
    )
    assert (r["activity"], r.get("waiting_on"), r.get("parse_ok"), r["agents"]) == (
        "idle", None, None, 0)


@pytest.mark.parametrize(("command", "front", "child", "stopped", "running"), [
    ("pi", "", "", "", False),
    ("node", "", "", "", False),  # under its runtime's name
    ("bash", "pi\0", "", "", False),  # `pi; exec bash`
    ("bash", "", "", "", False),  # nothing readable: the screen decides
    ("bash", "vim\0", "", "omp\0", False),  # a suspended omp is not what shows
    ("bash", "node\0/opt/bin/pi\0", "bun\0helper.js\0", "", False),  # pi's own helper
    ("bash", "bun\0helper.js\0", "node\0/opt/bin/pi\0", "", False),  # whichever came first
    ("bun", "bun\0/opt/bin/pi\0", "", "", False),
    ("bun", "", "", "", True),
    ("bun", "bun\0/opt/bin/omp\0pi\0", "", "", True),  # "pi" is its prompt
    ("bash", "omp\0", "", "", True),  # `omp; exec bash`
    ("bash", "bun\0--no-env-file\0/opt/omp/cli.js\0", "", "", True),
    ("node", "node\0launch.js\0", "bun\0/opt/bin/omp\0", "", True),
    ("omp", "omp\0", "", "", True),
    ("omp", "omp\0", "node\0/opt/bin/pi\0", "", False),  # pi that omp started
])
def test_pi_title_is_not_an_omp_spinner_frame(
        monkeypatch, command, front, child, stopped, running):
    """pi's "π - folder" never changes; omp's ASCII spinner passes through the same "-"."""
    proc = {("10", "stat"): "10 (bash) S 1 12 10 0 12", ("10", "cmdline"): "bash\0",
            ("10", "task/10/children"): "12 11",
            ("11", "stat"): "11 (x) T 10 11 10 0 12", ("11", "cmdline"): stopped,
            ("12", "stat"): "12 (x) S 10 12 10 0 12", ("12", "cmdline"): front,
            ("12", "task/12/children"): "13",
            ("13", "stat"): "13 (x) S 12 12 10 0 12", ("13", "cmdline"): child}
    monkeypatch.setattr(tmux, "proc_read", lambda pid, name: proc.get((pid, name), ""))
    pane = Pane("work", "0", "w", "0", "%0", command, "π - seed-list", "/x", pid="10")
    screen = "\x1e[visible screen]\x1f\nDelete the old labels?\n → Yes\n   No\n"
    r = classify(pane, screen, _llm({
        "tool": "omp", "activity": "waiting", "waiting_on": "user",
        "question": {"prompt": "Delete the old labels?", "options": ["Yes", "No"],
                     "answer_style": "cursor"}}))
    assert r["activity"] == ("running" if running else "waiting")
    assert bool(r.get("question")) is not running


@pytest.mark.parametrize("parsed", [
    {"tool": "omp", "activity": "idle"},
    {"tool": "omp", "activity": "waiting", "waiting_on": "external"},  # its own jobs
    None,  # failed parse
])
def test_omp_working_title_is_running(parsed):
    r = classify(_pane("bun", "π ⠋ Fix the parser"), "…", _llm(parsed))
    assert (r["activity"], r.get("parse_ok")) == ("running", None)


@pytest.mark.parametrize(("parsed", "prev", "accepted"), [
    ({"tool": "omp"}, None, True),  # the parse missed the question
    (None, "running", True),  # failed parse: surface the new wait
    (None, "waiting", False),  # failed parse: keep the card that has the answer controls
])
def test_omp_attention_title_is_a_user_wait(parsed, prev, accepted):
    r = classify(_pane("bun", "π ! Pick a color"), "…", _llm(parsed), prev_activity=prev)
    assert (r["activity"], r["waiting_on"]) == ("waiting", "user")
    assert r.get("parse_ok", True) is accepted


def test_omp_idle_title_keeps_a_closing_question():
    question = {"prompt": "Should I merge this?", "answer_style": "text"}
    r = classify(
        _pane("bun", "π > omp-play"),
        "Done. Should I merge this?\n π > ◒ GPT-5.5 > 🌳 tmux-rc",
        _llm({"tool": "omp", "activity": "idle", "question": question,
              "subagents": [{"label": "a", "state": "running"}]}),
    )
    assert (r["activity"], r["waiting_on"], r["question"]["prompt"], r["agents"]) == (
        "waiting", "user", "Should I merge this?", 0)


@pytest.mark.parametrize(("state", "activity", "active"), [
    ("⠋", "running", False),
    (">", "idle", False),
    ("!", "waiting", True),
])
def test_omp_old_ask_cannot_override_current_input_state(state, activity, active):
    prompt = "Which color do you prefer?"
    screen = (
        f"\x1e[visible screen]\x1f\n? Ask\n{prompt}\n○ Red\n● Green\n\n"
        "Read web/m/app.js\nTable rendering uses headers and rows.\n\n"
        "  ⎋ Reading table renderer\n ⠋ 2m > ◒ GPT-5.5 > 🌳 tmux-rc\n╰─\n"
    )
    if active:
        screen = _sample("62_omp_ask_picker")
    # The provider repeats the same wrong receipt on a bounded retry.
    result = classify(_pane("bun", f"π {state} Table renderer"), screen, _llm({
        "tool": "omp", "activity": "waiting", "waiting_on": "user",
        "question": {"prompt": prompt, "answer_style": "cursor", "options": ["Red", "Green"]},
        "tables": [{"headers": ["Option"], "rows": [["Red"], ["Green"]]}],
    }))
    assert result["activity"] == activity
    assert result.get("parse_ok", True) is True
    if active:
        assert result["waiting_on"] == "user" and result["question"]["prompt"] == prompt
    else:
        assert not any(result.get(key) for key in ("question", "waiting_on", "tables"))


@pytest.mark.parametrize("state", ["⠋", ">"])
@pytest.mark.parametrize("question", [{"answer_style": "cursor"}, {"prompt": None}, "Pick one?"])
def test_omp_malformed_question_is_rejected_without_raising(state, question):
    screen = "\x1e[visible screen]\x1f\n? Ask\nPick one?\n● Red\n\nRead web/m/app.js\n"
    result = classify(_pane("bun", f"π {state} Table renderer"), screen, _llm({
        "tool": "omp", "activity": "waiting", "waiting_on": "user", "question": question,
    }))
    assert not result.get("question")


_RECEIPT = "? Ask\nWhich color do you prefer?\n○ Red\n● Green\n\nRead web/m/app.js\n\n"
_LIVE_ASK = "╭─ Ask ──╮\n│ Which shade? │\n├──┤\n│ ❯ ○ Light │\n╰──╯\n"


@pytest.mark.parametrize("style", ["text", None])
@pytest.mark.parametrize(("title", "screen", "prompt"), [
    ("π > Colors", _RECEIPT + " π > ◒ GPT-5.5\n", "Which color do you prefer?"),
    ("π > Colors", "61_omp_running_subagents", "Which color do you prefer?"),  # boxed
    ("t", "67_omp_queued_messages_with_ask", "Are the regressions passing?"),  # no omp title
    ("π ! Ask Preferred Color Choice", "67_omp_queued_messages_with_ask",
     "Ask Preferred Color Choice"),  # the ⎋ activity row's session label
    ("π ! Ask Shade", _RECEIPT + _LIVE_ASK, "Which color do you prefer?"),
    ("π ! Ask Preferred Color Choice", "67_omp_queued_messages_with_ask",
     "Are the regressions passing?"),
    ("π > Colors", "67_omp_queued_messages_with_ask", "Are the regressions passing?"),
])
def test_omp_receipts_and_queued_input_are_not_questions(title, screen, prompt, style):
    if screen[:3] in ("61_", "67_"):
        screen = _sample(screen)
    result = classify(_pane("omp", title), f"\x1e[visible screen]\x1f\n{screen}", _llm({
        "tool": "omp", "activity": "waiting", "waiting_on": "user",
        "question": {"prompt": prompt, "answer_style": style},
    }))
    assert (result.get("question") or {}).get("prompt") != prompt


def test_omp_rejected_queue_text_keeps_the_whole_viewport_for_the_retry():
    seen = []
    classify(_pane("bun", "π ⠦ Follow PR293 Copilot Review"),
             _sample("66_omp_queued_user_question"),
             lambda system, text: seen.append(text) or {
                 "tool": "omp", "activity": "waiting", "waiting_on": "user",
                 "question": {"prompt": "Did you test the omp history search stuff"}})
    retry = seen[-1]
    assert "Completed Ask receipt" not in retry and "Reviewing the documentation" in retry


@pytest.mark.parametrize(("closing", "kept"), [
    ("", False), ("\nDone. Should I merge this?\n", True),
])
def test_omp_receipt_header_above_the_visible_boundary(closing, kept):
    capture = _sample("61_omp_running_subagents")
    cut = capture.index("\n", capture.index("? Ask"))  # the header scrolled into history
    screen = f"{capture[:cut]}\n\x1e[visible screen]\x1f{capture[cut:]}{closing}"
    prompt = "Should I merge this?" if kept else "Which color do you prefer?"
    result = classify(_pane("omp", "π > Colors"), screen, _llm({
        "tool": "omp", "activity": "waiting",
        "question": {"prompt": prompt, "answer_style": "text"},
    }))
    assert ((result.get("question") or {}).get("prompt") == prompt) is kept


@pytest.mark.parametrize(("prompt", "kept"), [
    ("Are the regressions passing?", False), ("Which color do you prefer?", True),
])
def test_omp_queue_heading_above_the_visible_boundary(prompt, kept):
    capture = _sample("67_omp_queued_messages_with_ask").replace("\x1e[visible screen]\x1f\n", "")
    cut = capture.index("\n", capture.index("After yield"))  # the heading scrolled off
    screen = f"{capture[:cut]}\n\x1e[visible screen]\x1f{capture[cut:]}"
    result = classify(_pane("omp", "π ! Ask Preferred Color Choice"), screen, _llm({
        "tool": "omp", "activity": "waiting",
        "question": {"prompt": prompt, "answer_style": "text"},
    }))
    assert ((result.get("question") or {}).get("prompt") == prompt) is kept


def test_screen_inferred_omp_drops_a_rejected_questions_tables():
    screen = "\x1e[visible screen]\x1f\n" + _sample("61_omp_running_subagents")
    result = classify(_pane("bash", "t"), screen, _llm({
        "tool": "omp", "activity": "waiting", "waiting_on": "user",
        "question": {"prompt": "Which color do you prefer?", "answer_style": "text"},
        "tables": [{"headers": ["Option"], "rows": [["Red"], ["Green"]]}],
    }))
    assert not result.get("question") and not result.get("tables")


def test_omp_idle_session_label_is_not_a_question():
    label = "Ask Preferred Color Choice"
    result = classify(
        _pane("bun", "π > omp-play"), _sample("60_omp_bun_idle"),
        _llm({"tool": "omp", "activity": "waiting", "waiting_on": "user",
              "question": {"prompt": label, "answer_style": "text"}}),
    )
    assert result["activity"] == "idle"
    assert not any(result.get(key) for key in ("question", "waiting_on"))


@pytest.mark.parametrize(
    ("checked", "unchecked"), [("☑", "☐"), ("[x]", "[ ]"), ("\uf14a", "\uf096")],
)
def test_omp_ask_radios_do_not_become_tasks(checked, unchecked):
    screen = (
        "Ask\n○ Keep the fix scoped\n● Also fix table extraction\n\nTodo\n"
        f"├─ {checked} Inspect parser\n└─ {unchecked} Fix table extraction\n"
        " ⠋ 2m > ◒ GPT-5.5 > 🌳 tmux-rc\n"
    )
    tasks = [
        {"text": text, "done": done} for text, done in (
            ("Keep the fix scoped", False), ("Also fix table extraction", True),
            ("Inspect parser", False), ("Fix table extraction", True),
        )
    ]
    result = classify(_pane("bun", "π ⠋ Fix extraction"), screen, _llm({
        "tool": "omp", "activity": "running", "tasks": tasks,
    }))
    assert result["tasks"] == [
        {"text": "Inspect parser", "done": True},
        {"text": "Fix table extraction", "done": False},
    ]


@pytest.mark.parametrize("bar", ["", "│ "])  # a barred prompt above unbarred options
@pytest.mark.parametrize("rule", ["─", "▔"])
@pytest.mark.parametrize(("tabs", "label"), [
    (" ☐ Fruit ", "Fruit"), ("←  ☒ Beds  ☐ Fruit  ✔ Submit  →", "Fruit"),
    (" ☐ API → UI", "API → UI"), (" ☐ API  →  UI", "API → UI"),
    (" ☐ Fruit →", "Fruit →"),  # a lone tab keeps its trailing arrow
])
def test_claude_picker_header_tabs_are_not_tasks(tabs, label, rule, bar):
    screen = (
        "  ⎿  ☐ Plant the seedlings\n" + rule * 40 + f"\n{tabs}\n\n{bar}Which fruit should "
        "we plant?\n\n❯ 1. Apple\n  2. Pear\n\nEnter to select · ↑/↓ to navigate · Esc to cancel\n"
    )
    tasks = [{"text": text, "done": False} for text in ("Plant the seedlings", label)]

    def read(tasks, tool="claude"):
        return _llm({"tool": tool, "activity": "waiting", "tasks": tasks, "question": {
            "prompt": "Which fruit should we plant?", "answer_style": "menu",
            "options": ["1. Apple", "2. Pear"]}})
    assert classify(_pane("claude"), screen, read(tasks))["tasks"] == tasks[:1]
    assert "tasks" not in classify(_pane("claude"), screen, read(tasks[1:]))
    # A real task with the tab's label stays, barred (│ … │) or not.
    for row in [f"  ⎿  {box} {label}" for box in ("☐", "☒", "☑", "✓", "•", "[x]", "[X]", "[ ]")] + [
            f"│ ⎿  ☐ {label}      │", f"  ⎿  ☐ {label.replace(' ', '  ')}"]:
        assert classify(_pane("claude"), f"{row}\n" + screen, read(tasks[1:]))["tasks"] == tasks[1:]
    # Codex draws no frame, so a rule above its menu may be output's: every task stays.
    assert classify(_pane("codex"), screen, read(tasks[1:], "codex"))["tasks"] == tasks[1:]
    top = screen.split("\n", 1)[1]  # the widget's edge opens the capture
    assert classify(_pane("claude"), top, read(tasks[1:])).get("tasks") is None
    # Claude's own plan under a rule, no picker: a checklist, every row kept.
    plan = rule * 40 + f"\n☐ Water the beds\n☐ {label}"
    assert classify(_pane("claude"), plan, _llm({
        "tool": "claude", "activity": "running", "tasks": tasks[1:],
    }))["tasks"] == tasks[1:]
    # The same plan above the open picker: only the picker's own header is chrome.
    rows = [{"text": "Water the beds", "done": False}, *tasks[1:]]
    assert classify(_pane("claude"), f"  {plan}\n\n" + screen, read(rows))["tasks"] == rows


def test_opencode_stale_interrupt_row_does_not_override_idle_footer():
    r = classify(
        _pane(cmd="opencode"),
        "▰▰▰▰ esc interrupt\nPrevious turn complete\nOpenCode 1.18.32",
        _llm({"tool": "opencode", "activity": "idle"}),
    )
    assert r["activity"] == "idle"


def test_payload_supplies_repository_for_semantic_pr_classification():
    seen = {}

    def llm(_system, text):
        seen["text"] = text
        return {"tool": "codex", "activity": "running"}

    classify(_pane(cmd="codex"), "working", llm, repository="querystory/tmux-rc")
    assert "GitHub repository is 'querystory/tmux-rc'" in seen["text"].splitlines()[0]
    assert "other local checkouts" not in seen["text"]
    classify(_pane(cmd="codex"), "working", llm, repository="querystory/tmux-rc",
             known=("example-org/widgets", "querystory/tmux-rc", "example-org/gears"))
    assert ("other local checkouts' GitHub repositories are example-org/gears, "
            "example-org/widgets]") in seen["text"].splitlines()[0]


def test_working_prs_are_validated_bounded_and_deduped():
    raw = [
        *[{"repo": repo, "number": 1} for repo in ("../bad", "./repo", "org/.", "org/..")],
        {"repo": "org/" + "a" * 257, "number": 1},
        {"repo": "example-org/example-app", "number": "1" * 5000},
        {"repo": "example-org/example-app", "number": "²"},
        {"repo": "example-org/example-app", "number": 2**53},
        {"repo": "example-org/example-app", "number": str(2**53)},
        {"repo": "example-org/example-app", "number": 4955},
        {"repo": "EXAMPLE-ORG/example-app", "number": "4955"},
        {"repo": "no-owner", "number": 2},
        {"repo": "example-org/example-app", "number": True},
        {"repo": "example-org/example-app", "number": 0},
        "junk",
    ] + [{"repo": "querystory/tmux-rc", "number": n} for n in range(1, 12)]
    r = classify(_pane(), "shipped example-org/example-app#4955", _llm(
        {"activity": "running", "working_prs": raw}), repository="querystory/tmux-rc")
    assert r["working_prs"][0] == {"repo": "example-org/example-app", "number": 4955}
    assert len(r["working_prs"]) == 8
    assert len({(p["repo"].lower(), p["number"]) for p in r["working_prs"]}) == 8
    assert "working_prs" not in classify(
        _pane(), "…", _llm({"activity": "idle", "working_prs": "all PRs"})
    )


def test_a_questions_prs_are_grounded_as_working_prs_are():
    asked = [{"repo": "acme/shop-app", "number": 7}, {"repo": "acme/guessed", "number": 8},
             {"repo": "acme/ops", "number": 9}]
    r = classify(_pane(), "Merge #7 and close acme/ops#9?", _llm(
        {"activity": "waiting", "question": {"prompt": "Merge #7 and close acme/ops#9?",
                                             "prs": asked}}), repository="acme/shop-app")
    assert r["question"]["prs"] == [asked[0], asked[2]]
    r = classify(_pane(), "Merge it?", _llm(
        {"activity": "waiting", "question": {"prompt": "Merge it?", "prs": "#7"}}))
    assert "prs" not in r["question"]


def test_working_pr_repo_is_the_panes_origin_or_written_with_its_number():
    # A pane in a plain folder "demo" (no origin) whose agent opened acme/shop-app#215,
    # with other repos named elsewhere: the model guessed acme/demo from the folder and
    # paired the bare numbers with every repo on screen.
    screen = ("Opened HTTPS://GitHub.com/acme/shop-app/pull/215\n"
              "Also see acme/ops-scripts README. Fixed #212, #213.\n"
              "Mirrors: https://codeberg.org/acme/ops-scripts/pull/212 /tmp/acme/demo#213\n"
              "https://codeberg.org/github.com/acme/demo/pull/212\n"
              "/tmp/github.com/acme/demo/pull/213\n"
              "Next: acme/⟪dim⟫ops-scripts⟪/dim⟫#216")
    guessed = [{"repo": r, "number": n} for n in (215, 212, 213)
               for r in ("acme/shop-app", "acme/demo", "acme/ops-scripts")]
    guessed.append({"repo": "acme/ops-scripts", "number": 216})  # cited through dim styling
    r = classify(_pane(), screen, _llm({"activity": "idle", "working_prs": guessed}))
    assert r["working_prs"] == [{"repo": "acme/shop-app", "number": 215},
                                {"repo": "acme/ops-scripts", "number": 216}]
    # In a checkout, a bare number belongs to its origin, and to no other repo.
    r = classify(_pane(), screen, _llm({"activity": "idle", "working_prs": guessed}),
                 repository="acme/shop-app")
    assert r["working_prs"] == [
        *({"repo": "acme/shop-app", "number": n} for n in (215, 212, 213)),
        {"repo": "acme/ops-scripts", "number": 216}]
    # Another local checkout's repository is the model's to pick for a bare number.
    r = classify(_pane(), screen, _llm({"activity": "idle", "working_prs": guessed}),
                 repository="acme/shop-app", known=("acme/Demo",))
    assert {"repo": "acme/demo", "number": 212} in r["working_prs"]
    assert {"repo": "acme/ops-scripts", "number": 212} not in r["working_prs"]


def test_gh_hint_url_grounds_no_working_pr():
    # gh prints an event-listen hint naming the PR after every `gh pr view`: a PR the
    # agent only looked at is not grounded by it; one it opened, or ran that command on
    # itself, still is.
    screen = ("● Bash(gh pr view 41 -R acme/shop-app --json state)\n"
              "  ⎿ hint: if you need to wait for this pull request to be reviewed, use:\n"
              "    gh event listen --resource https://github.com/acme/shop-app/pull/41 --event e\n"
              '    {"state":"OPEN"}\n'
              "● Bash(cd shop-app &&\n"
              "      gh event listen --resource https://github.com/acme/shop-app/pull/59)\n"
              "● Bash(gh pr create --fill)\n  ⎿ https://github.com/acme/shop-app/pull/57\n"
              "● #41 is still open; opened #57 for the fix.\n"
              "● Bash(gh event listen --resource https://github.com/acme/shop-app/pull/58)")
    guessed = [{"repo": "acme/shop-app", "number": n} for n in (41, 57, 58, 59)]
    r = classify(_pane(), screen, _llm({"activity": "idle", "working_prs": guessed}))
    assert r["working_prs"] == [{"repo": "acme/shop-app", "number": n} for n in (57, 58, 59)]


def test_gh_hint_leaves_a_created_prs_url_beside_it():
    # The PR an agent opens right under a hint (its own `hint:` row clipped away, or git's
    # hint) is still grounded: only a bare `gh event listen` row is gh's hint.
    screen = ("  ⎿ hint: if you need to wait for this pull request to be reviewed, use:\n"
              "● Bash(gh pr create --fill)\n  ⎿ https://github.com/acme/shop-app/pull/57\n"
              "  ⎿ hint: Updates were rejected because the tip is behind\n"
              "    acme/shop-app#58 opened from the retry")
    guessed = [{"repo": "acme/shop-app", "number": n} for n in (57, 58)]
    r = classify(_pane(), screen, _llm({"activity": "idle", "working_prs": guessed}))
    assert r["working_prs"] == guessed


def test_pipes_llm_json_through():
    r = classify(
        _pane(),
        "…",
        _llm(
            {
                "tool": "claude",
                "activity": "running",
                "headline": "Editing models.py",
                "model": "Opus 4.8",
                "notable": ["ran tests", "8 passed"],
            }
        ),
    )
    assert r["tool"] == "claude" and r["headline"] == "Editing models.py"
    assert r["notable"] == ["ran tests", "8 passed"]  # passed straight through
    assert r["pane_id"] == "%0" and r["label"] == "work:0"  # merged in (session:window)


@pytest.mark.parametrize("status, model", [
    ("~/src/demo on feature/a-long-branch-na…\n  session: 9% ctx · 2h · $1…", None),
    ("~/src/demo on main | Opus 5.5 | you@example.com\n  session: 9% ctx", None),
    ("~/src/demo on main | Opus 4.8 | you@example.com\n  session: 9% ctx", "Opus 4.8"),
])
def test_model_only_as_the_screen_shows_it(status, model):
    # A narrow pane cuts its status line before the model slot; the parser then guesses
    # a model. A name the screen doesn't show is dropped.
    r = classify(_pane(), f"╭───╮\n│ > │\n╰───╯\n  {status}",
                 _llm({"tool": "claude", "activity": "idle", "model": "Opus 4.8",
                       "status_entries": ["Opus 4.8", "2h"]}))
    assert r.get("model") == model and r["status_entries"] == ["2h"]


def test_question_forces_waiting():
    r = classify(
        _pane(),
        "…",
        _llm(
            {
                "activity": "running",
                "question": {"prompt": "Proceed?", "options": ["yes", "no"]},
            }
        ),
    )
    assert r["activity"] == "waiting"
    assert r["waiting_on"] == "user"  # a question is a user-facing affordance


def test_rewind_forces_waiting():
    r = classify(
        _pane(),
        "…",
        _llm(
            {
                "activity": "running",
                "rewind": {"entries": [{"text": "x", "selected": True}]},
            }
        ),
    )
    assert r["activity"] == "waiting"
    assert r["waiting_on"] == "user"


def test_waiting_defaults_to_user():
    # Model says "waiting" with no waiting_on → default to the safe actionable "user".
    r = classify(_pane(), "…", _llm({"activity": "waiting"}))
    assert r["waiting_on"] == "user"


def test_waiting_on_external_passes_through():
    r = classify(_pane(), "…", _llm({"activity": "waiting", "waiting_on": "external"}))
    assert r["activity"] == "waiting" and r["waiting_on"] == "external"


def test_question_overrides_stray_external():
    # A question is unambiguously a user-wait even if the model mislabels waiting_on.
    r = classify(
        _pane(),
        "…",
        _llm(
            {
                "activity": "running",
                "waiting_on": "external",
                "question": {"prompt": "Proceed?", "options": []},
            }
        ),
    )
    assert r["activity"] == "waiting" and r["waiting_on"] == "user"


def test_non_waiting_gets_no_waiting_on():
    r = classify(_pane(), "…", _llm({"activity": "running"}))
    assert "waiting_on" not in r  # only meaningful for waiting panes


def test_stray_waiting_on_dropped_when_not_waiting():
    # The model may emit waiting_on on a non-waiting pane; classify must drop it so a
    # stale value never leaks to the UI (contract: meaningful only when activity==waiting).
    r = classify(_pane(), "…", _llm({"activity": "running", "waiting_on": "external"}))
    assert "waiting_on" not in r


def test_agents_count_only_observed_busy_workers():
    subs = [{"state": state} for state in
            ("running", "done", "waiting", "idle", "compacting", "unknown")]
    subs.extend([{}, {"state": "Running"}, "malformed"])
    r = classify(_pane(), "…", _llm({"activity": "running", "subagents": subs}))
    assert r["agents"] == 2


def test_workflow_row_is_read_from_the_agent_list():
    # The row is chrome, read in code: it replaces the model's mangled read of it (the bar
    # as a label) and counts as one running worker beside the agent rows.
    screen = _sample("91_claude_workflow_row_in_agent_list")
    subs = [{"label": "Review docs-sweep output", "state": "running"},
            {"label": "▰▰▰▱▱ 1/2", "state": "running"}, {"label": "docs-sweep"}]
    r = classify(_pane(), screen, _llm({"tool": "claude", "subagents": subs}))
    assert r["subagents"] == [subs[0], {"label": "docs-sweep", "state": "running",
                                        "progress": "1/2", "elapsed": "3m37s", "tokens": "109.1k"}]
    assert r["agents"] == 2
    empty = screen.replace("▰", "▱").replace("1/2 ·", "0/2 ·")  # a 0/N bar is all ▱
    subs[1] = {"label": "▱▱▱▱▱ 0/2", "state": "running"}
    assert classify(_pane(), empty, _llm({"tool": "claude", "subagents": subs}))["agents"] == 2
    done = screen.replace("1/2 ·", "2/2 ·").replace("○", "◯") + "\n  ↓ 2 more"  # either circle
    assert classify(_pane(), done, _llm({"tool": "claude"}))["subagents"][0]["state"] == "done"
    # Only Claude's own agent list: a quoted row, or a shell printing one, gains no worker.
    quoted = screen.replace(" ●  main\n", "")
    assert "subagents" not in classify(_pane(), quoted, _llm({"tool": "claude"}))
    head, sep, block = screen.partition(" ●  main\n")  # the whole list quoted above the box
    assert "subagents" not in classify(_pane(), sep + block + "\n" + head, _llm({"tool": "claude"}))
    assert "subagents" not in classify(_pane(), screen, _llm({"tool": "shell"}))
    # Under a quota-blocked parent the bar is frozen too: no worker of it counts as busy.
    r = classify(_pane(), screen, _llm({"tool": "claude", "activity": "quota_blocked"}))
    assert r["agents"] == 0 and {a["state"] for a in r["subagents"]} == {"quota_blocked"}


def test_agents_count_defaults_zero_without_subagents():
    assert classify(_pane(), "…", _llm({"activity": "running"}))["agents"] == 0
    # A non-list subagents (model glitch) must not leak through as a count.
    assert classify(_pane(), "…", _llm({"subagents": "oops"}))["agents"] == 0


def test_no_llm_fallback_idle_shell():
    r = classify(_pane("bash"), "user@host:~/proj$ ", llm_fn=None)
    assert r["tool"] == "shell" and r["activity"] == "idle"


def test_failed_parse_holds_the_last_known_activity_instead_of_guessing():
    """A failed parse read NOTHING off the screen, so it must not invent a state. The
    old fallback said "running" for anything that wasn't a bare shell prompt — which on
    an agent TUI is everything — so a silent 429 stamped a finished agent "Running", and
    the watcher's fingerprint retired the screen so it never re-parsed. A pane whose
    screen never changes again wore that badge forever."""
    pane = _pane("node")
    # Nothing known yet: "unknown" (reads as stale in the UI), never a fabricated "running".
    assert classify(pane, "streaming output...\nmore", llm_fn=None)["activity"] == "unknown"
    # Known state carries forward, in both directions — the last thing we actually read.
    for prev in ("running", "idle", "waiting"):
        r = classify(pane, "streaming output...\nmore", llm_fn=None, prev_activity=prev)
        assert r["activity"] == prev
    # A bare shell prompt is still readable without the model, so it still wins.
    assert classify(_pane(), "user@host:~$ ", llm_fn=None, prev_activity="running")[
        "activity"
    ] == "idle"


def test_failed_parse_is_flagged_so_the_watcher_can_retry_the_screen():
    """The watcher retires a screen by advancing its fingerprint, and never re-parses an
    unchanged one. So a failed parse has to say so, or the failure is committed as if it
    were a reading."""
    assert classify(_pane("node"), "x", llm_fn=None)["parse_ok"] is False
    assert "parse_ok" not in classify(_pane("node"), "x", _llm({"activity": "idle"}))


def test_copyables_capped_and_malformed_dropped():
    # copyables ride EVERY state poll, so classify caps count/size and drops junk
    # rather than repairing it — a clipped paste is worse than no paste.
    r = classify(
        _pane(),
        f"fix: unwrap the thing\n{'x' * 12_001}\npast the malformed ones",
        _llm(
            {
                "activity": "idle",
                "copyables": [
                    {"label": "Commit message", "text": "fix: unwrap the thing"},
                    {"label": "no text field"},
                    {"label": "too long", "text": "x" * 12_001},
                    {"label": "empty", "text": ""},
                    {"label": "blank", "text": "   \n  "},
                    "not a dict",
                    {"label": "fourth", "text": "past the malformed ones"},
                ],
            }
        ),
    )
    # Only the two well-formed entries survive. The trailing one is KEPT: validation runs
    # before the cap, so the malformed entries above it don't consume slots.
    assert r["copyables"] == [
        {"label": "Commit message", "text": "fix: unwrap the thing"},
        {"label": "fourth", "text": "past the malformed ones"},
    ]


def test_copyables_reemitted_minimally():
    # The model's dict is not passed through: an invented key would ride every poll for
    # free, and an enormous label is payload too (the client's 60 cap is only display).
    r = classify(
        _pane(),
        "paste me\nno label at all",
        _llm(
            {
                "activity": "idle",
                "copyables": [
                    {"label": "L" * 500, "text": "paste me", "junk": "x" * 9000},
                    {"text": "no label at all"},
                ],
            }
        ),
    )
    assert r["copyables"] == [
        {"label": "L" * 200, "text": "paste me"},
        {"label": "Text: no label at all", "text": "no label at all"},
    ]


def test_copyables_validated_before_capping():
    # Malformed entries must not burn one of the slots: the prompt orders copyables
    # most-pasteable-first, so capping the raw list would drop a good trailing entry.
    r = classify(
        _pane(),
        "first\nsecond\nthird",
        _llm(
            {
                "activity": "idle",
                "copyables": [
                    *["junk", {"label": "no text"}] * 12,  # more than the cap alone
                    {"label": "a", "text": "first"},
                    {"label": "b", "text": "second"},
                    {"label": "c", "text": "third"},
                ],
            }
        ),
    )
    assert [c["text"] for c in r["copyables"]] == ["first", "second", "third"]


def test_copyables_all_malformed_omits_field():
    # Nothing survived — omit the field rather than shipping an empty list (the prompt
    # says omit when there's nothing, and the UI keys off presence).
    r = classify(
        _pane(),
        "…",
        _llm({"activity": "idle", "copyables": [{"label": "x"}, "junk"]}),
    )
    assert "copyables" not in r


def test_copyables_non_list_dropped():
    r = classify(_pane(), "…", _llm({"activity": "idle", "copyables": "nope"}))
    assert "copyables" not in r


def test_copyable_duplicating_a_link_is_dropped():
    # A copy row holding a URL the card already renders as a tap-to-open link chip is a
    # duplicate affordance. Text that merely CONTAINS a URL still copies.
    r = classify(
        _pane(),
        "https://github.com/o/r/pull/5\ncurl https://github.com/o/r/pull/5 -H accept:json",
        _llm(
            {
                "activity": "idle",
                "links": [{"href": "https://github.com/o/r/pull/5", "text": "PR #5"}],
                "copyables": [
                    {"label": "PR URL", "text": "https://github.com/o/r/pull/5"},
                    {"label": "PR URL padded", "text": "  https://github.com/o/r/pull/5  "},
                    {
                        "label": "curl using it",
                        "text": "curl https://github.com/o/r/pull/5 -H accept:json",
                    },
                ],
            }
        ),
    )
    assert r["copyables"] == [
        {"label": "curl using it", "text": "curl https://github.com/o/r/pull/5 -H accept:json"}
    ]


def test_codex_title_requires_current_ui_evidence():
    capture = ("› Ask Codex to do anything\n\n"
               "00000000-0000-7000-8000-000000000001 · gpt-6-astra medium · "
               "Context 52% left · ~/src/tmux-rc · Ready")
    result = classify(_pane("node"), capture, _llm({
        "tool": "codex", "session": "Track PRs per live session",
    }))
    assert "session" not in result
    assert result["label"] == _pane("node").label


def test_status_fields_are_not_session_title_evidence():
    for name in ("gpt-5.5", "xhigh fast", "fast", "~/src/app"):
        result = classify(_pane("node"), "gpt-5.5 xhigh fast · ~/src/app", _llm({
            "tool": "codex", "session": name, "activity": "idle",
        }))
        assert "session" not in result


def test_session_grounding_preserves_footer_and_rename_titles():
    for capture in (
        "old output\n\n› input\n\nReview 4955 · gpt-6-sol · ~/src/app",
        "• Thread renamed to Review 4955\n" + "output\n" * 10,
    ):
        result = classify(_pane("node"), capture, _llm({"tool": "codex", "session": "Review 4955"}))
        assert result["session"] == "Review 4955"


def test_only_latest_rename_is_session_evidence():
    capture = ("• Thread renamed to Old task\n• Thread renamed to New task\n"
               "\x1e[visible screen]\x1f\n› Ask Codex to do anything\n"
               "gpt-6-sol · ~/src/app · Ready")
    old = classify(_pane("node"), capture, _llm({"tool": "codex", "session": "Old task"}))
    new = classify(_pane("node"), capture, _llm({"tool": "codex", "session": "New task"}))
    assert "session" not in old
    assert new["session"] == "New task"


def test_session_grounding_preserves_bracketed_footer_title():
    capture = "› input\n\n[PR 123] Fix login · gpt-6-sol · ~/src/app"
    result = classify(_pane("node"), capture, _llm({
        "tool": "codex", "session": "PR 123",
    }))
    assert result["session"] == "[PR 123] Fix login"


def test_null_session_does_not_trigger_retry():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        return {"tool": "codex", "session": None, "activity": "idle"}
    result = classify(_pane("node"), "gpt-6-sol · ~/src/app", read)
    assert result["session"] is None
    assert len(calls) == 1


def test_session_without_status_chrome_skips_retry():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        return {"tool": "claude", "session": "Unrelated title", "activity": "idle"}
    result = classify(_pane("claude"), "\x1e[visible screen]\x1f\n> Ready", read)
    assert "session" not in result and result["activity"] == "idle"
    assert len(calls) == 1


def test_failed_identity_retry_preserves_valid_current_state():
    for retry in (None, {}, {"session": "Still another title"}):
        replies = iter([{"tool": "codex", "session": "Other title", "activity": "idle",
                         "headline": "Review complete", "model": "gpt-6-sol"}, retry])
        result = classify(_pane("codex"), "› input\nReview 4955 · gpt-6-sol · ~/src/app",
                          lambda _prompt, _text, replies=replies: next(replies))
        assert "session" not in result
        assert result.get("parse_ok") is not False
        assert result["activity"] == "idle"
        assert result["headline"] == "Review complete"
        assert result["model"] == "gpt-6-sol"


def test_uuid_footer_does_not_freeze_completed_model_selection():
    uuid = "00000000-0000-7000-8000-000000000001"
    capture = ("Select Model and Effort\n1. GPT-6-Sol\n2. GPT-6-Astra\n"
               "\x1e[visible screen]\x1f\nWorked for 8m 32s · 5:16 PM\n"
               f"› Ask Codex to do anything\n{uuid} · GPT-6.1-Sol medium · ~/src/tmux-rc")
    result = classify(_pane("codex"), capture, _llm({
        "tool": "codex", "session": uuid, "activity": "idle", "model": "GPT-6.1-Sol",
    }))
    assert "session" not in result
    assert "question" not in result
    assert result.get("parse_ok") is not False
    assert result["activity"] == "idle"
    assert result["model"] == "GPT-6.1-Sol"


def test_shell_drops_scrolled_agent_title_without_retry():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        return {"tool": "shell", "session": "Fix login redirects", "activity": "idle"}
    result = classify(_pane(), "Thread renamed to Fix login redirects\nuser@host:~$ ", read)
    assert "session" not in result
    assert len(calls) == 1


def test_returned_shell_prompt_overrides_old_agent_identity_and_actions():
    result = classify(_pane("bash"), "Thread renamed to Fix login redirects\nuser@host:~$ ", _llm({
        "tool": "codex", "session": "Fix login redirects", "activity": "waiting",
        "question": {"prompt": "Old approval?"}, "rewind": {"rows": ["old"]},
    }))
    assert result["tool"] == "shell" and result["activity"] == "idle"
    assert not any(key in result for key in ("session", "question", "rewind", "waiting_on"))




def test_failed_question_retry_does_not_retire_the_screen():
    for retry in (None, {}, {"question": {"prompt": "Still an old question?"}}):
        replies = iter([{"tool": "codex", "question": {"prompt": "Old approval?"},
                         "rewind": {"rows": ["old turn"]}, "headline": "Old menu"}, retry])
        result = classify(_pane("codex"), "Old approval?\n\x1e[visible screen]\x1f\n› Ready",
                          lambda _prompt, _text, replies=replies: next(replies))
        assert "question" not in result
        assert not any(key in result for key in ("rewind", "waiting_on", "headline"))
        assert result["activity"] == "unknown"
        assert result["parse_ok"] is False


def test_a_list_quoted_whole_is_reread_and_its_heading_kept():
    # A list quoted whole with a row abridged is on no row of the screen: the gate sends
    # it back, and the heading the re-read quotes is on screen, so it stands.
    screen = ("\x1e[visible screen]\x1f\n● Decisions for you:\n  1. Plant the beans?\n"
              "  2. Water twice a day? Dry soil cracks.\n  3. Net the berries?\n")
    whole = "Decisions for you: 1. Plant the beans? 2. Water twice a day? 3. Net the berries?"
    calls = []
    def read(_prompt, text):
        calls.append(text)
        return {"tool": "claude",
                "question": {"prompt": "Decisions for you:" if len(calls) > 1 else whole}}
    result = classify(_pane("claude"), screen, read)
    assert len(calls) == 2 and result["question"]["prompt"] == "Decisions for you:"


def test_failed_question_retry_keeps_only_the_viewport_links():
    now, old = {"href": "https://auth.example.com/now"}, {"href": "https://example.com/old"}
    for retry_links, want in (([now], [now]), (None, None), (3, None)):
        replies = iter([{"tool": "codex", "question": {"prompt": "Old approval?"},
                         "links": [old, now]},
                        {"question": {"prompt": "Still old?"}, "links": retry_links}])
        result = classify(_pane("codex"), "Old approval?\n\x1e[visible screen]\x1f\n› Ready",
                          lambda _prompt, _text, replies=replies: next(replies))
        assert result["parse_ok"] is False and result.get("links") == want


def test_question_retry_cannot_resurrect_stale_rewind():
    replies = iter([
        {"tool": "codex", "question": {"prompt": "Old approval?"}},
        {"tool": "codex", "activity": "idle",
         "rewind": {"entries": [{"text": "old turn"}]}},
    ])
    result = classify(
        _pane("node"), "Old approval?\n\x1e[visible screen]\x1f\n› Ready",
        lambda _prompt, _text: next(replies),
    )
    assert not any(key in result for key in ("question", "rewind", "waiting_on"))
    assert result["activity"] == "unknown" and result["parse_ok"] is False


def test_non_codex_session_requires_visible_evidence():
    for tool in ("opencode", "gemini"):
        capture = ("\x1e[visible screen]\x1f\n› Ready\n"
                   "{'session': 'Unrelated title'}")
        result = classify(_pane(tool), capture, _llm({
            "tool": tool, "session": "Unrelated title", "activity": "idle",
        }))
        assert "session" not in result


def test_session_grounding_rejects_paths_and_quoted_output():
    for name in ("~/src/app", "/src/app", "app", "other-pane"):
        capture = "{'session': 'other-pane'}\n\noutput\n\n› input\n\n~/src/app · gpt-6-sol"
        result = classify(_pane("node"), capture, _llm({"tool": "codex", "session": name}))
        assert "session" not in result
    capture = ("› input\n\ncsv-export-retry · gpt-5.6-sol medium · "
               "docs/order-sync-design · ~/src/app · Ready")
    result = classify(_pane("node"), capture, _llm({
        "tool": "codex", "session": "docs/order-sync-design",
    }))
    assert "session" not in result


def test_short_capture_does_not_promote_tool_output_to_status_evidence():
    for capture in (
        "{'session': 'other-pane'}\noutput\n› input\n~/src/app · gpt-6-sol",
        "{'session': 'other-pane'}\noutput\n~/src/app · gpt-6-sol",
        "log: Thread renamed to other-pane\n› input\n~/src/app · gpt-6-sol",
        ("› old input\n\x1e[visible screen]\x1f\n{'session': 'other-pane'}\n"
         "Inspecting parser\nWorking\n~/src/app · gpt-6-sol"),
        ("\x1e[visible screen]\x1f\nDone\n"
         "{'footer': 'other-pane · gpt-6-sol · Ready'}"),
        ("\x1e[visible screen]\x1f\n› Ask Codex to do anything\n"
         "{'session': 'other-pane'}\ngpt-6-sol · ~/src/app"),
        ("Thread renamed to other-pane\n\x1e[visible screen]\x1f\n"
         "› Ask Codex to do anything\ngpt-6-sol · ~/src/app"),
        ("\x1e[visible screen]\x1f\n› Ask Codex to do anything\n"
         "other-pane · gpt-6-sol · Ready\ngpt-6-sol · ~/src/app · Ready"),
    ):
        result = classify(_pane("node"), capture, _llm({"tool": "codex", "session": "other-pane"}))
        assert "session" not in result


def test_prose_with_model_and_ready_is_not_status_evidence():
    capture = "› Ask Codex to do anything\noutput: other-pane · gpt-6-sol · ~/src/app · Ready"
    result = classify(_pane("node"), capture, _llm({
        "tool": "codex", "session": "other-pane", "activity": "idle",
    }))
    assert "session" not in result

    title = "Fix: login redirects"
    result = classify(_pane("node"), f"› input\n{title} · gpt-6-sol · ~/src/app", _llm({
        "tool": "codex", "session": title, "activity": "idle",
    }))
    assert result["session"] == title


def test_claude_title_above_status_bar_is_preserved():
    capture = ("› input\n──────────────────── Fix login redirects\n"
               "~/src/app · Opus 5.5 · 30% context")
    result = classify(_pane("claude"), capture, _llm({
        "tool": "claude", "session": "Fix login redirects",
    }))
    assert result["session"] == "Fix login redirects"
    # Today's Claude Code puts it on the input box's top border instead.
    capture = "● Done.\n──────────── demo ─\n❯ \n─────────────\n  ~/src/app | Opus 5.5"
    result = classify(_pane("claude"), capture, _llm({"tool": "claude", "session": "demo"}))
    assert result["session"] == "demo"


def test_stale_question_is_reread_from_visible_screen_only():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        if len(calls) == 1:
            return {"tool": "codex", "activity": "waiting", "question": {"prompt": "Update now?"}}
        assert "Update now?" not in text
        return {"tool": "codex", "activity": "idle", "headline": "Ready for a request"}
    capture = "Update now?\n\x1e[visible screen]\x1f\n› Ask Codex to do anything"
    result = classify(_pane("node"), capture, read)
    assert len(calls) == 2
    assert "question" not in result and "waiting_on" not in result
    assert result["activity"] == "idle"


def _kiln_screen(*messages, draft="go green"):
    rows = "".join(f"● {m}\n\n" for m in messages)
    return (f"\x1e[visible screen]\x1f\n{rows}" + "─" * 20 + f"\n❯ {draft}\n  ● and glaze it\n"
            + "─" * 20 + "\n  ~/pots | Opus 5 | 4% ctx\n")


def _rereads(capture, asked, reply):
    """The payloads classify() sends for a screen the model first reads as asking `asked`."""
    calls = []
    def read(_prompt, text):
        calls.append(text)
        if len(calls) == 1:
            return {"tool": "claude", "activity": "waiting", "waiting_on": "user",
                    "question": {"prompt": asked}}
        return {"tool": "claude", "activity": "idle", "headline": "The kiln is still firing"}
    return calls, classify(_pane("claude"), capture, read, reply=reply)


def test_an_ask_the_agent_wrote_past_is_history():
    """Claude asked, then replied to a background task's notice: its transcript's last
    message no longer holds the ask, so it is rejected though the viewport shows it, and
    the re-read reads from that last message, above the unsent draft."""
    ask, notice = "Paint it blue? Say if you'd rather have green.", (
        'Agent "Fire the kiln" is waiting on its own background work · 3m')
    newest = "Nothing new: the kiln is still firing."
    calls, result = _rereads(_kiln_screen(ask, notice, newest), ask, newest)
    assert len(calls) == 2
    assert "Paint it blue" not in calls[1] and "go green" not in calls[1] and newest in calls[1]
    assert "question" not in result and result["activity"] == "idle"
    # Nor does an unsent draft quoting the old ask keep it.
    calls, _ = _rereads(_kiln_screen(ask, notice, newest, draft=ask), ask, newest)
    assert len(calls) == 2
    # A newer ask above a notice is what the re-read reads from.
    green = "Should I switch to green?"
    calls, _ = _rereads(_kiln_screen(ask, green, notice), ask, green)
    assert len(calls) == 2 and green in calls[1] and "Paint it blue" not in calls[1]
    # Even when that message quotes the notice printed below it: it begins on its own row.
    quoting = f'{green} The "Fire the kiln" note said: {notice}'
    calls, _ = _rereads(_kiln_screen(ask, quoting, notice), ask, quoting)
    assert len(calls) == 2 and green in calls[1]
    # When a reply and a later notice share the same opening row, neither is unambiguously
    # the reply's start, so the gate treats it as inconclusive instead of dropping a newer ask.
    shared = f"{notice}\n  {green}"
    calls, result = _rereads(_kiln_screen(ask, shared, notice), ask, shared)
    assert len(calls) == 1 and result["activity"] == "waiting"
    # Nor when that opening row is above the viewport and only the notice repeats it below:
    # the re-read still sees the newer ask.
    mark = "\x1e[visible screen]\x1f\n"
    split = f"● {ask}\n\n● {notice}\n{mark}  {green}\n\n" + _kiln_screen(notice).removeprefix(mark)
    calls, _ = _rereads(split, ask, shared)
    assert green in calls[-1]
    # Nor when the last message is not drawn yet and a notice's words merely open it.
    sweep = 'Task "Sweep" completed'
    calls, result = _rereads(_kiln_screen(ask, sweep), ask, f"{sweep}. {green}")
    assert len(calls) == 1 and result["activity"] == "waiting"
    # Nor when two notices' rows only read as that message joined across their bullets.
    glaze = 'Task "Glaze" completed'
    calls, result = _rereads(_kiln_screen(ask, sweep, glaze), ask, f"{sweep}. {glaze}.")
    assert len(calls) == 1 and result["activity"] == "waiting"


def test_a_reread_repeating_the_superseded_ask_is_not_a_question():
    ask, newest = "Paint it blue?", "Nothing new: the kiln is still firing."
    asking = {"tool": "claude", "activity": "waiting", "question": {"prompt": ask}}
    result = classify(_pane("claude"), _kiln_screen(ask, newest), lambda *_: dict(asking),
                      reply=newest)
    assert "question" not in result and result["parse_ok"] is False


def test_a_reread_sent_for_another_reason_still_drops_a_superseded_ask():
    """A rewind menu that is not on screen sends the re-read; it quotes the old ask the
    agent has since written past, which is no question either."""
    ask, newest = "Paint it blue?", "Nothing new: the kiln is still firing."
    reads = [{"tool": "claude", "activity": "waiting", "rewind": {"options": ["Undo"]}},
             {"tool": "claude", "activity": "waiting", "question": {"prompt": ask}}]
    result = classify(_pane("claude"), _kiln_screen(ask, newest),
                      lambda *_: dict(reads.pop(0)), reply=newest)
    assert "question" not in result and result["parse_ok"] is False


def test_an_ask_matched_inside_a_longer_word_is_still_superseded():
    ask, newest = "Ship it?", "The ship itinerary is finalized."
    calls, result = _rereads(_kiln_screen(ask, newest), ask, newest)
    assert len(calls) == 2 and "question" not in result


@pytest.mark.parametrize("shown, said", [
    ("Paint it blue? Say if you'd rather have green.",  # notices under the asking message
     "**Paint it blue?** Say if you'd rather have green."),
    ("Merge [#42](https://example.com/42) now?", "Merge [#42](https://example.com/42) now?"),
    ("Fire the stonewareglazeb\n  atch now?", "Fire the stonewareglazebatch now?"),  # wrapped
    ("Paint it blue?", "Nothing new: the kiln is still firing."),  # last message not on screen
])
def test_an_ask_the_last_message_holds_stands(shown, said):
    notice = 'Agent "Fire the kiln" finished · 3m'
    calls, result = _rereads(_kiln_screen(shown, notice, 'Task "Sweep" completed'),
                             " ".join(shown.split()), said)
    assert len(calls) == 1 and result["activity"] == "waiting"


@pytest.mark.parametrize("row", [
    '│+246│····prompt = "Which color?"', " ├─   *65│Which color?", "  12│Which color?",
])
def test_question_behind_line_number_gutter_is_file_content(row):
    replies = iter([{"tool": "omp", "activity": "waiting", "question": {"prompt": "Which color?"}},
                    {"tool": "omp", "activity": "running"}])
    capture = f"\x1e[visible screen]\x1f\n{row}\n ⠙ 3m > ◒ GPT-5.5"
    result = classify(_pane("bun"), capture, lambda *_: next(replies))
    assert "question" not in result and result["activity"] == "running"


def test_visible_question_is_preserved_without_retry():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        return {"tool": "codex", "question": {"prompt": "Allow this command?"}}
    capture = ("history\n\x1e[visible screen]\x1f\nAllow this command?\n"
               "› 1. Yes\n  2. No\n[visible screen]")
    result = classify(_pane("node"), capture, read)
    assert len(calls) == 1
    assert result["question"]["prompt"] == "Allow this command?"
    assert result["activity"] == "waiting"


def test_question_the_program_wrapped_at_a_hyphen_is_on_screen():
    # The agent hard-wraps its own prose inside a word ("--dry-" / "run"); the model
    # rejoins it, and the question must still be found rather than fail the parse.
    prompt = "Should I rerun the seed import with --dry-run first?"
    capture = ("history\n\x1e[visible screen]\x1f\n  Should I rerun the seed import with --dry-\n"
               "  run first?\n\n> \n")
    result = classify(_pane("agy"), capture, _llm({
        "tool": "antigravity", "question": {"prompt": prompt, "answer_style": "text"}}))
    assert result["question"]["prompt"] == prompt
    assert result.get("parse_ok", True)


def test_copyable_table_rows_are_not_duplicated():
    for payload in (
        "PR  State\n12  Open\n13  Merged",
        "12  Open\n13  Merged",
        "12 Open",
        "13 Merged",
    ):
        result = classify(_pane(), "PR State\n12 Open\n13 Merged", _llm({
            "tables": [{"headers": ["PR", "State"], "rows": [["12", "Open"], ["13", "Merged"]]}],
            "copyables": [{"label": "PR list", "text": payload}],
        }))
        assert "copyables" not in result
        assert len(result["tables"]) == 1


def test_copyables_require_payload_in_current_viewport():
    for capture, expected in (
        ("git commit -m stale\n\x1e[visible screen]\x1f\nUnrelated output", False),
        ("history\n\x1e[visible screen]\x1f\ngit commit -m stale", True),
    ):
        result = classify(_pane(), capture, _llm({
            "copyables": [{"label": "Command", "text": "git commit -m stale"}],
        }))
        assert bool(result.get("copyables")) is expected


def test_scrolled_rename_is_evidence_for_initial_read_and_retry():
    capture = ("• Thread renamed to Fix login redirects\n\x1e[visible screen]\x1f\n"
               "Done\n\n› Ask Codex to do anything\n\ngpt-6-sol · ~/src/app")
    for initial in ("Fix login redirects", "wrong quoted name"):
        calls = []
        def read(_prompt, text, calls=calls, initial=initial):
            calls.append(text)
            if len(calls) == 1:
                assert "• Thread renamed to Fix login redirects" in text
            else:
                assert text.endswith("• Thread renamed to Fix login redirects")
            return {"tool": "codex", "session": initial if len(calls) == 1
                    else "Fix login redirects", "activity": "idle"}
        result = classify(_pane("node"), capture, read)
        assert result["session"] == "Fix login redirects"
        assert len(calls) == (1 if initial == "Fix login redirects" else 2)


def test_action_and_identity_retry_keeps_scrolled_rename_evidence():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        if len(calls) == 1:
            return {"tool": "codex", "session": "Wrong title", "activity": "waiting",
                    "question": {"prompt": "Old approval?"}}
        assert "› Ready" in text and "• Thread renamed to Fix login redirects" in text
        return {"tool": "codex", "session": "Fix login redirects", "activity": "idle"}
    capture = ("Old approval?\n• Thread renamed to Fix login redirects\n"
               "\x1e[visible screen]\x1f\n› Ready\ngpt-6-sol · ~/src/app")
    result = classify(_pane("node"), capture, read)
    assert result["session"] == "Fix login redirects" and result["activity"] == "idle"
    assert "question" not in result and len(calls) == 2


def test_menu_without_a_digit_row_is_answered_as_text():
    for capture, prompt in (("Continue? [y/N] ", "Continue?"),
                            ("1. Built\n2. Tested\nContinue? [y/N] ", "Continue?"),
                            ("1. Continue? [y/N] ", "1. Continue?")):  # its own row: none below
        result = classify(_pane(), capture, _llm({"question": {
            "prompt": prompt, "answer_style": "menu", "options": ["Yes", "No"]}}))
        assert result["question"]["answer_style"] == "text"
        assert "options" not in result["question"]  # "Yes" + Enter is no answer to [y/N]
    # An older copy of the prompt, or none at all, vouches for nothing.
    for screen, prompt in (("Continue?\n1. Yes\n2. No\n1. Built\nContinue? [y/N] ", "Continue?"),
                           ("1. Built\nReally? [y/N] ", "Continue?")):
        result = classify(_pane(), screen, _llm({"question": {
            "prompt": prompt, "answer_style": "menu", "options": ["Yes", "No"]}}))
        assert result["question"]["answer_style"] == "text"
    # An option that repeats the question, on its row or wrapped below it, is no prompt.
    for screen in ("1. Repeat “Which action?”\n2. Stop", "1. Repeat\n   Which action?\n2. Stop",
                   "1. Stop\n2. Repeat\n   Which action?",
                   "│ 1. Stop\n│ 2. Repeat\n│    Which action?"):  # boxed
        result = classify(_pane(), f"Which action?\n{screen}", _llm({"question": {
            "prompt": "Which action?", "answer_style": "menu", "options": ["Repeat", "Stop"]}}))
        assert result["question"]["answer_style"] == "menu"


def test_menu_command_becomes_context_not_paste_action():
    # A cursor picker: a numbered menu would read the command as its widget's context.
    result = classify(_pane(), "Allow?\ngit apply patch.diff\n❯ Yes\n  No", _llm({
        "question": {"prompt": "Allow?", "answer_style": "cursor", "options": ["Yes", "No"]},
        "copyables": [{"label": "Command", "text": "git apply patch.diff"}],
    }))
    assert "copyables" not in result
    assert result["tables"][0]["rows"] == [["git apply patch.diff"]]
    assert result["question"]["options"] == ["Yes", "No"]


def test_copyable_keeps_line_continuations_as_shown():
    shown = "  grep -n caps \\\n    /etc/keyd 2>/dev/null"
    for text in ("grep -n caps \\\n  /etc/keyd 2>/dev/null", "grep -n caps /etc/keyd 2>/dev/null"):
        result = classify(_pane(), shown, _llm({"copyables": [{"text": text}]}))
        assert result["copyables"][0]["text"] == text


def test_copyable_survives_a_url_the_program_hard_wrapped(caplog):
    # A 50-column pane's program broke the URL with its own newline, which capture-pane -J
    # cannot rejoin; the model offers it whole, as the prompt asks.
    shown = ("● Reply for the thread:\n\n  Shipped. Notes:\n"
             "  https://github.com/example/jev-sentinel\n    /blob/main/docs/NOTES.md\n")
    text = "Shipped. Notes:\nhttps://github.com/example/jev-sentinel/blob/main/docs/NOTES.md"
    result = classify(_pane(), shown, _llm({"copyables": [{"label": "Reply", "text": text}]}))
    assert result["copyables"][0]["text"] == text
    # A token the screen never showed is still no copy, and the journal says so.
    with caplog.at_level("INFO", logger="openbus.classify"):
        result = classify(_pane(), shown, _llm({"copyables": [
            {"label": "Reply", "text": text.replace("NOTES", "PLAN")}]}))
    assert "copyables" not in result
    assert any("%0: copyable 'Reply'" in r.getMessage() for r in caplog.records)


def test_copyable_cannot_cut_a_summary_out_of_prose():
    result = classify(_pane(), "• Tests reject malformed input. No PR was opened.", _llm({
        "copyables": [{"label": "Summary", "text": "Tests reject malformed input."}],
    }))
    assert "copyables" not in result


def test_copyable_can_quote_inline_code_and_wrapped_box():
    result = classify(_pane(), "Run `git status` first.\n│ A wrapped │\n│ message.  │", _llm({
        "copyables": [{"text": "git status"}, {"text": "A wrapped message."}],
    }))
    assert [c["text"] for c in result["copyables"]] == ["git status", "A wrapped message."]


def _sample(name, field="capture"):
    import json
    from pathlib import Path
    path = Path(__file__).parents[1] / "research/eval/samples" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))[field]


def test_menu_context_is_read_off_its_own_widget():
    """The bare "Do you want to proceed?" gets the widget's rows (tool, description,
    command, blocking notice); the samples pin each layout's exact string end to end."""
    def ask(capture, prompt, style="menu", **extra):
        if style == "menu" and not classify_mod._FIRST_OPTION_RE.search(capture):  # digits
            last = capture.rsplit("\n", 1)[-1]
            capture += "\n" + last[:len(last) - len(last.lstrip())] + "1. Yes"
        return classify(_pane("node"), capture, _llm({"tool": "claude", "question": {
            "prompt": prompt, "answer_style": style, "options": ["Yes", "No"], **extra}}))
    proceed, run = "Do you want to proceed?", "Would you like to run the following command?"
    for name, prompt in (("69_claude_permission_context", proceed),
                         ("05_claude_permission_box", proceed), ("06_codex_permission_box", run),
                         ("75_codex_permission_prompt_in_command", run),
                         ("76_codex_numbered_rows_in_command", run),
                         ("78_claude_box_row_ends_in_glyph", proceed),
                         ("79_codex_unframed_rows_keep_glyphs", run),
                         ("80_codex_numbered_row_then_prompt_in_command", run)):
        got = ask(_sample(name), prompt)["question"].get("context")
        assert got == _sample(name, "expected")["question"]["context"]
    # Unframed (no edge), a command's own "│" or "━━━" row is content, not frame.
    unframed = _sample("79_codex_unframed_rows_keep_glyphs")
    for row in ("    │ build report\n", "    ━━━━━━━━━━━━\n"):
        assert ask(unframed.replace(row, ""), run)["question"]["context"] != (
            ask(unframed, run)["question"]["context"])
    # A command's own "1." row is not option 1: commands sharing that prefix stay distinct.
    numbered = _sample("76_codex_numbered_rows_in_command")
    assert ask(numbered.replace("rm -rf build", "rm -rf src"), run)["question"]["context"] != (
        ask(numbered, run)["question"]["context"])
    # A cursor picker is a plain choice: its prompt boxed earlier in the transcript is no
    # widget to read, nor an approval to restate.
    picker = ask(_sample("62_omp_ask_picker"), "Which color do you prefer?", style="cursor")
    assert "context" not in picker["question"]
    # Indentation inside the command is content; only the widget's margin goes.
    nested = ("\x1e[visible screen]\x1f\n───\n │ python - <<EOF\n │ if x:\n │     go()\n"
              " │ EOF\n\n Go?")
    assert ask(nested, "Go?")["question"]["context"] == "python - <<EOF\nif x:\n    go()\nEOF"
    spaced = nested.replace("if x:\n", "if x:\n │\n │ ━━━\n")  # blank rows and rule text too
    want = "python - <<EOF\nif x:\n\n━━━\n    go()\nEOF"
    assert ask(spaced, "Go?")["question"]["context"] == want
    # Only a ╭ box's own right border goes: a row's trailing "│" is content, so commands
    # differing by one never share an identity.
    box = "\x1e[visible screen]\x1f\n╭────╮\n│ echo a │ │\n│ Go?      │\n│ 1. Yes   │\n╰────╯"
    assert ask(box, "Go?")["question"]["context"] == "echo a │"
    assert ask(nested.replace(" EOF\n", " EOF │\n"), "Go?")["question"]["context"].endswith("EOF │")
    # A prompt sentence opening a longer row keeps the rest of that row as context.
    runon = "\x1e[visible screen]\x1f\n───\n Bash command\n\n Go? This deletes /srv/data\n 1. Yes"
    assert ask(runon, "Go?")["question"]["context"] == "Bash command\n\nThis deletes /srv/data"
    # The edge may sit a full 16 rows above the prompt's own row.
    edge = "\x1e[visible screen]\x1f\n───\n Bash command\n" + "\n" * 14 + " Do you want to proceed?"
    assert ask(edge, "Do you want to proceed?")["question"]["context"] == "Bash command"
    # No widget edge close above: those rows are the conversation, and the model's own
    # context/ask are never passed through.
    plain = "\x1e[visible screen]\x1f\n● Ran the build.\nDo you want to proceed?\n❯ 1. Yes\n  2. No"
    q = ask(plain, "Do you want to proceed?", context="made up", ask="made up")
    q = q["question"]
    assert not {"context", "ask"} & q.keys()
    # A command the model also offered as a copyable shows once, in the widget's own rows.
    held = classify(_pane("node"), _sample("69_claude_permission_context"), _llm({
        "tool": "claude", "copyables": [{"label": "Command", "text": "for p in 4100 4200; do "
                                         "kill $(ss -ltnp | grep \":$p \" | grep -o 'pid=[0-9]*'"
                                         " | cut -d= -f2); done"}],
        "question": {"prompt": "Do you want to proceed?", "answer_style": "menu"}}))
    assert "tables" not in held and "copyables" not in held
    assert "context" not in ask(_sample("69_claude_permission_context"),
                                "Do you want to proceed?", style="text")["question"]


def test_widget_ask_is_restated_once_per_widget():
    classify_mod._asks.clear()
    capture, calls = _sample("69_claude_permission_context"), []
    def restate(reply):
        return lambda system, text: calls.append(text) or reply
    def ask(capture, replies_fn):
        return classify(_pane("node"), capture, _llm({"tool": "claude", "question": {
            "prompt": "Do you want to proceed?", "answer_style": "menu",
            "options": ["Yes", "No"]}}), replies_fn=replies_fn)["question"]
    good = restate({"ask": "The agent wants to kill what listens on 4100 and 4200. Continue?"})
    q = ask(capture, good)
    assert q["ask"].startswith("The agent wants to kill")
    # "Latest blocked action: [Git Destructive]" names an EARLIER action: no tag from it.
    assert "flag" not in q
    assert "cut -d= -f2); done" in calls[0] and "Options: Yes / No" in calls[0]  # uncut
    ask(capture, good)
    assert len(calls) == 1  # cached per widget...
    ask(capture.replace("4200", "4300"), good)
    ask(capture.replace("ss -ltnp", "ss  -ltnp"), good)
    assert len(calls) == 3  # ...so a new command, even by whitespace, is a new ask
    # A failed call, or one off the asked-for shape, leaves the bare prompt (never the
    # raw rows) and is retried next time.
    assert "ask" not in ask(capture.replace("4100", "3"), restate({"ask": "Sure, kill them."}))
    off_shape = restate({"ask": "The agent is unable to summarize this?"})
    assert "ask" not in ask(capture.replace("4100", "4"), off_shape)
    # A numbered choice that is no approval keeps its own question, with no call made.
    choice = classify(_pane("node"), _sample("77_claude_numbered_choice_not_approval"),
                      _llm({"tool": "claude", "question": {
                          "prompt": "Which environment should I deploy to?",
                          "answer_style": "menu", "options": ["Staging", "Production"]}}),
                      replies_fn=good)["question"]
    assert choice["context"] == "Deploy target" and "ask" not in choice
    assert len(calls) == 5  # unchanged
    bad = classify(_pane("node"), capture, _llm({"tool": "claude", "question": {
        "prompt": "Do you want to proceed?", "answer_style": "menu", "options": 1}}),
        replies_fn=good)["question"]  # malformed options: no restatement, no crash
    assert bad["context"] and "ask" not in bad and len(calls) == 5
    failed = capture.replace("4100", "2")
    assert "ask" not in ask(failed, restate(None))
    ask(failed, restate(None))
    assert len(calls) == 7


def test_users_own_turn_is_not_a_question():
    capture = _sample("54_claude_user_turn_is_not_question")
    user_turn = "should we do that yet or wait a bit longer?"
    calls = []
    def read(_prompt, _text):
        calls.append(1)
        return {"tool": "claude", "activity": "waiting", "question": {"prompt": user_turn}}
    result = classify(_pane("claude"), capture, read)
    assert len(calls) == 2  # rejected, then re-read once
    assert "question" not in result and "waiting_on" not in result
    result = classify(_pane("claude"), capture.split("· Befuddling")[0], _llm({
        "tool": "claude", "activity": "idle", "question": {"prompt": user_turn}}))
    assert "question" not in result


def test_wrapped_handoff_is_offered_whole():
    # A narrow pane wraps a handed-over `! command` over several rows: offered, it is one
    # Send it.
    command = ("! u=dana; for k in $(acme iam list-keys --user $u --output text); do acme iam "
               "delete-key --user $u --key-id $k; done; acme iam delete-user --user $u")
    lead = "Run it with the ! prefix, since the classifier blocks me from deleting it:"
    rows = textwrap.wrap(command, 46, break_long_words=False, break_on_hyphens=False)
    screen = _auto_screen(f"{lead}\n\n  " + "\n  ".join(rows) + "\n\n  Tell me when it's done.")
    result = classify(_pane("claude"), screen, _llm({"offers": [command]}))
    assert result["offers"] == [command]


def test_a_greyed_suggestion_is_no_offer_and_the_models_question_stands():
    # The greyed suggestion in the empty box is nobody's words: no offer.
    closing = "The commit is still local, waiting for your go-ahead to push."
    screen = _auto_screen(f"The old user is deleted.\n\n  {closing}").replace(
        "\n❯\n", "\n❯ ⟪placeholder⟫push it⟪/placeholder⟫\n")
    model = {"activity": "waiting", "waiting_on": "user", "offers": ["push it"]}
    assert "offers" not in classify(_pane("claude"), screen, _llm(model))
    # A question the model quoted stands over the closing report; a failed parse carrying
    # the last card's "waiting" forward reads nothing off the screen, and is still retried.
    asked = "Tell me which region to deploy to."
    two = _auto_screen(f"{asked}\n\n  The build is ready and all checks passed.")
    model = {"activity": "waiting", "waiting_on": "user",
             "question": {"prompt": asked, "answer_style": "text", "options": ["eu", "us"]}}
    assert classify(_pane("claude"), two, _llm(model))["question"]["prompt"] == asked
    failed = classify(_pane("claude"), screen, lambda _s, _t: None, prev_activity="waiting")
    assert "question" not in failed and failed["parse_ok"] is False


def test_status_entries_drop_what_has_its_own_chip():
    parsed = {"model": "Opus 5.5", "context_pct": 16, "cost": "$4.96",
              "status_entries": ["16% ctx", "4h49m", "$4.96", "Opus 5.5", "2%/61% 5h/7d"]}
    screen = "❯\n Opus 5.5 · 16% ctx · 4h49m · $4.96 · 2%/61% 5h/7d"
    result = classify(_pane("claude"), screen, _llm(parsed))
    assert result["status_entries"] == ["4h49m", "2%/61% 5h/7d"]
    kept = classify(_pane("claude"), "❯", _llm({"status_entries": ["16% ctx", "$4.96"]}))
    assert kept["status_entries"] == ["16% ctx", "$4.96"]  # no field holds them


def test_a_finished_turn_is_over_and_a_draft_answers_nothing():
    decision = _sample("56_claude_turn_ends_with_decision")
    prose = decision.replace("✻ Worked for 40s", "* Wait for 2s").replace("✻ Cooked", "* Cooked")
    assert classify(_pane("claude"), prose, _llm({"activity": "running"}))["activity"] == "running"
    newer = decision.replace("\n❯\n", "\n❯ run tests\n\n● Running tests\n")
    assert classify(_pane("claude"), newer, _llm({"activity": "running"}))["activity"] == "running"
    # The input box's unsent draft answers nothing: the model's question stands (cf. _spent).
    for row in ("│ ❯ yes start it │", "  ❯ yes start it"):
        drafted = decision.replace("\n❯\n", f"\n{row}\n")
        ask = "should I start it in the background"
        result = classify(_pane("claude"), drafted, _llm({"question": {"prompt": ask}}))
        assert result["question"]["prompt"] == ask and result["activity"] == "waiting"


def test_codex_linked_closing_question_is_on_screen(monkeypatch):
    # Codex hyperlinks its prose and draws a link "label (url)", both linked ("[label](url)"
    # in the capture); the model quotes the question as it reads, plainly or with the link.
    monkeypatch.setattr(classify_mod, "_host_tool", lambda _pane: "codex")
    screen = _sample("353_codex_linked_closing_question")
    url = "https://example-org.github.io/tiles/notes/v2-launch/#summary"
    for prompt in ("Should I publish the release notes?",
                   f"Should I publish the [release notes]({url})?",
                   f"Should I publish the release notes ({url})?"):
        asked = {"tool": "codex", "activity": "waiting", "waiting_on": "user",
                 "question": {"prompt": prompt, "answer_style": "text"}}
        result = classify(_pane("node"), screen, lambda _s, _t, asked=asked: dict(asked))
        assert result["question"]["prompt"] == prompt and "parse_ok" not in result
        assert not classify_mod.prompt_gone(screen, prompt)
    # A target the model quotes must be the one in the question, not one elsewhere on screen.
    draft = "[release notes](https://example-org.github.io/draft)"
    screen = screen.replace("• Wrote", f"• Drafted {draft}.\n• Wrote")
    wrong = {"tool": "codex", "activity": "waiting", "waiting_on": "user", "question": {
        "prompt": f"Should I publish the {draft}?", "answer_style": "text"}}
    assert "question" not in classify(_pane("node"), screen, lambda _s, _t: dict(wrong))


def test_prompt_matches_read_links_as_labels_in_capture_order():
    link = "[the plan?](https://example-org.github.io/p)"
    screen = f"Proceed with the plan? (y/n)\nok\nProceed with {link} You can change it later.\n"
    found = classify_mod._occurrences("Proceed with the plan?", screen, row=True)
    assert [screen[m] for m in found] == ["Proceed with the plan?", f"Proceed with {link}"]
    assert classify_mod._occurrences("[ ](https://example-org.github.io/p)", screen) == []
    # Each quoted link is checked at its own label; one quoted as captured matches as before.
    a, b = "(https://example-org.github.io/a)", "(https://example-org.github.io/b)"
    swap = f"Use [this]{a} instead of [this]{b}?"
    assert classify_mod._occurrences(f"Use [this]{b} instead of [this]{a}?", swap) == []
    assert len(classify_mod._occurrences(f"Use this instead of [this]{b}?", swap)) == 1
    assert len(classify_mod._occurrences(f"Use [this]{a} instead of this?", swap)) == 1
    joined = f"Compare [v1]{a}/[v2]{b}?"  # two links in one word keep their own targets
    assert classify_mod._occurrences(f"Compare [v1]{b}/[v2]{a}?", joined) == []
    assert len(classify_mod._occurrences(f"Compare v1/[v2]{b}?", joined)) == 1
    wrapped = f"Ship [the]{a}\n[notes]{a}?"  # a wrapped link is one link per row
    assert len(classify_mod._occurrences(f"Ship [the notes]{a}?", wrapped)) == 1


def test_a_quote_matches_whole_words_only():
    def found(prompt, screen, **kw):
        return [screen[m] for m in classify_mod._occurrences(prompt, screen, **kw)]
    # Not a fragment of a longer word or number, nor words run together or split apart.
    assert not found("Scale to 1", "Scale to 12 nodes?") and not found("Scale to 1", "Scale to\n12")
    assert not found("Ship it", "Township item") and not found("2 nodes", "12 nodes")
    assert not found("Go now here?", "Go nowhere?") and not found("Go nowhere?", "Go now\nhere?")
    assert not found("Charge 15?", "Charge 1.5?") and not found("Proceed?", "I will proceed.")
    assert not found("Use option -fast?", "Use option - fast?")
    assert not found("Run build deploy?", "Run build │ deploy?")
    for quote in ("Pass --dry-run now?", "Pass --dry- run now?"):  # wrapped after its hyphen
        assert found(quote, "Pass --dry-\n  run now?") and (quote[11] == " ") != bool(
            found(quote, "Pass --dry-run now?"))
    assert found("Use İstanbul - now?", "Use istanbul -\n now?")
    assert found("2 nodes", "12 nodes, then 2 nodes") == ["2 nodes"]
    # A wrapped, framed row reads whole; the same words inside a command are no prompt.
    assert found("Ship it now?", "│ Ship it │\n│ now?    │", row=True) == ["│ Ship it │\n│ now?"]
    assert not found("Proceed?", 'printf "Proceed?"; rm -r build', row=True)
    assert not found("Proceed?", "echo Proceed?", row=True)
    assert not found("Proceed?", "[Proceed?", row=True)
    assert found("Proceed?", "find ⌕\n⌕ Proceed?", row=True) == ["⌕ Proceed?"]
    assert found("Proceed?", "find ⌕\nProceed?", row=True) == ["Proceed?"]
    assert found("go go", "echo go\ngo go\n", row=True) == ["go go"]
    assert not found("Deploy", "Deploy (production)", row=True)
    assert found("Deploy", "Deploy (1 of 3)", row=True) == ["Deploy (1 of 3)"]


def test_a_match_ends_where_its_row_does_before_a_link():
    screen = "Resume session\n[1 of 2](https://example-org.github.io/p) (1 of 2)\n"
    assert [screen[m] for m in classify_mod._occurrences("Resume session", screen, row=True)
            ] == ["Resume session"]
    spaced = "Ship [the notes? ](https://example-org.github.io/p)"  # its label ends in a space
    for after in ("\n  1. Yes\n  2. No\n", " Then rest.\n", "", "\n\u3000Done\n"):
        for row in (True, False):
            assert [(spaced + after)[m] for m in classify_mod._occurrences(
                "Ship the notes?", spaced + after, row=row)] == [spaced]
    menu = f"{spaced}\n  make ship\n1. Yes\n"
    assert classify_mod._widget_text("Ship the notes?", menu) == "make ship"


def test_codex_link_repeat_must_spell_its_target():
    url = "https://example-org.github.io/notes"
    # A repeat whose label is the URL is captured bare, and still reads as the one link.
    def link(label):
        return f"\x1b]8;;{url}\x1b\\{label}\x1b]8;;\x1b\\"
    bare = tmux._materialize_links(f"Publish the {link('notes')} ({link(url)})?")
    assert bare == f"Publish the [notes]({url}) ({url})?"
    assert len(classify_mod._occurrences("Publish the notes?", bare, row=True)) == 1
    other = bare.replace(f"({url})?", f"({url.upper()})?")  # an address is case-sensitive
    assert classify_mod._occurrences("Publish the notes?", other) == []
    other = bare.replace(f" ({url})?", f" ({url[:-3]} {url[-3:]})?")  # nor is a spaced one it
    assert classify_mod._occurrences("Publish the notes?", other) == []
    # A parenthetical linking the same target in words of its own is not the repeat.
    cond = f"Publish the [notes]({url}) ([after review only]({url}))?"
    assert classify_mod._occurrences("Publish the notes?", cond, row=True) == []
    assert len(classify_mod._occurrences("Publish the notes (after review only)?", cond)) == 1


def test_codex_text_question_without_a_composer_is_not_typed(monkeypatch):
    monkeypatch.setattr(classify_mod, "_host_tool", lambda _pane: "codex")
    screen = _sample("98_codex_device_code_is_not_a_question")
    code = [{"label": "Device login code", "text": "ABCD-12345"}]
    def asked(_system, _text):  # fresh each call: classify() edits the parse in place
        return {"activity": "waiting", "waiting_on": "user", "copyables": code,
                "question": {"prompt": "Enter code ABCD-12345", "answer_style": "text"}}
    # Not a composer: an earlier turn's › row with a "• …" reply, or the shell's ❯ row.
    earlier = screen.replace("Welcome", "› log me in\n\n• Starting login.\n\nWelcome", 1)
    shell = screen.replace("Welcome", "❯ codex login --device-auth\n\nWelcome", 1)
    for shown in (screen, earlier, shell):
        result = classify(_pane("node"), shown, asked)
        assert "question" not in result and result["copyables"] == code
        assert (result["activity"], result["waiting_on"]) == ("waiting", "external")
    # Reply buttons made for a question that is then dropped leave its offer standing.
    said = screen.replace("Welcome", "Say No to skip it.\n\nWelcome", 1)
    def offered(_system, text):
        return {**asked(_system, text), "offers": ["No"]}
    for buttons in ({"options": ["Yes, log in", "No, skip"]},  # ... the model's say aside
                    {"options": ["Yes, log in", "No, skip"], "offers": []}):
        classify_mod._replies.clear()
        result = classify(_pane("node"), said, offered, replies_fn=lambda *_, b=buttons: b)
        assert "question" not in result and result["offers"] == ["No"]
    # Read as text all the same: no answer_style, or a menu of the numbered steps.
    for style in ({}, {"answer_style": "menu", "options": ["Open this page", "Type in"]}):
        styled = {"question": {"prompt": "Enter code ABCD-12345", **style}}
        assert "question" not in classify(_pane("node"), screen, _llm(styled))
    # In the TUI the composer takes the answer, and a menu is answered by its keys.
    composer = screen + "\n\n› \n\n  gpt-5.5 high · ~/src/app"
    assert classify(_pane("node"), composer, asked)["waiting_on"] == "user"
    menu = {"question": {"prompt": "Enter code ABCD-12345", "answer_style": "menu",
                         "options": ["Yes", "No"]}}
    menu_screen = screen + "\n› 1. Yes\n  2. No"
    assert "question" in classify(_pane("node"), menu_screen, _llm(menu))


def test_codex_key_notice_is_answered_by_its_key(monkeypatch):
    monkeypatch.setattr(classify_mod, "_host_tool", lambda _pane: "codex")
    screen = _sample("317_codex_conversation_open_in_another_app")
    def notice(**fields):
        return lambda _system, _text: {"activity": "waiting", "question": {
            "prompt": "Close it there and press R to continue here.", "answer_style": "key",
            "options": ["Retry", "Fork"], "keys": ["r", "f"], **fields}}
    # No › composer, and a ■ error above it: the notice still waits on the user, by its key.
    result = classify(_pane("codex"), screen, notice())
    assert result["waiting_on"] == "user"
    assert result["question"]["keys"] == ["r", "f"]
    assert result["question"]["answer_style"] == "key"
    # A key that is not one key is read as text, which Codex has nowhere to type.
    for bad in ({"keys": ["r"]}, {"keys": ["retry", "f"]}, {"keys": [" ", "f"]}):
        assert "question" not in classify(_pane("codex"), screen, notice(**bad))


def test_key_notice_takes_a_chord_by_its_tmux_name(monkeypatch):
    monkeypatch.setattr(classify_mod, "_host_tool", lambda _pane: "antigravity")
    screen = _sample("327_antigravity_swarm_approval_chord_keys")
    def box(keys):
        return lambda _system, _text: {"activity": "waiting", "question": {
            "prompt": "worker needs approval for Bash", "answer_style": "key",
            "options": ["Approve", "Manage"], "keys": keys}}
    result = classify(_pane("agy"), screen, box(["C-k", "M-j"]))
    assert result["question"]["answer_style"] == "key"
    assert result["question"]["keys"] == ["C-k", "M-j"]
    # Only Ctrl or Alt and one key: the screen's own spelling or a bare prefix is no key.
    for bad in (["ctrl+k", "M-j"], ["C-", "M-j"], ["C-kk", "M-j"], ["S-k", "M-j"]):
        assert classify(_pane("agy"), screen, box(bad)).get("question", {}).get(
            "answer_style") != "key"


def _auto_screen(message):
    return f"\x1e[visible screen]\x1f\n● {message}\n✻ Baked for 16s\n\n❯\n  ⏵⏵ auto mode on"


def test_the_re_read_of_a_rejected_ask_carries_the_auto_mode_trailer():
    """A finished auto-mode turn whose ask the model misquoted is read again from the
    viewport; that read decides the wait, so it gets the same trailer as the first."""
    payloads = []
    def llm(system, text, **_):
        payloads.append(text)
        return {"tool": "claude", "activity": "waiting", "waiting_on": "user",
                "question": {"prompt": "Not what the screen says", "answer_style": "text"}}
    classify(_pane("claude"), _auto_screen("Tell me when the tag is signed."), llm)
    assert len(payloads) == 2 and all("[auto mode: Claude Code ends a turn" in p for p in payloads)


def test_a_reply_offer_is_on_the_screen_word_by_word():
    screen = _auto_screen("I'd delete this hourly job now that it has confirmed the fix,\n"
                          "  unless you want to keep it.")
    offers = ["delete it", "keep it", "rename it", "", "  "]
    result = classify(_pane("claude"), screen, _llm({"offers": offers}))
    assert result["offers"] == ["delete it", "keep it"]  # "rename" is nowhere on the screen
    # A reply naming something is a phrase, never assembled from the screen's words.
    merged = _auto_screen('PR 415 was merged.\n  Say "merge 416" to queue the next one.')
    result = classify(_pane("claude"), merged, _llm({"offers": ["merge 415", "merge 416"]}))
    assert result["offers"] == ["merge 416"]
    # A named reply skips only a list's filler: not another action on the way to its name.
    two = _auto_screen("Merge PR #41 and close PR #42 when you are back.")
    offers = ["merge PR #41", "close PR #42", "merge PR #42", "close PR #41"]
    assert classify(_pane("claude"), two, _llm({"offers": offers}))["offers"] == offers[:2]
    # The model listing a command with and without its "!" offers the command once.
    handoff = _auto_screen("Push it yourself:\n  ! git push -u origin demo")
    both = ["! git push -u origin demo", "git push -u origin demo"]
    result = classify(_pane("claude"), handoff, _llm({"offers": list(both)}))
    assert result["offers"] == ["! git push -u origin demo"]
    plain = _auto_screen("Push it yourself: git push -u origin demo")  # no "!" on screen
    result = classify(_pane("claude"), plain, _llm({"offers": list(both)}))
    assert result["offers"] == ["! git push -u origin demo"]  # the bang form runs it here
    wrapped = _auto_screen('Run it with ! once happy:\n  gh issue close 42 -R acme/app -c '
                           '"Fixed in\n  prod. See #43."')
    offer = '! gh issue close 42 -R acme/app -c "Fixed in prod. See #43."'
    assert classify(_pane("claude"), wrapped, _llm({"offers": [offer]}))["offers"] == [offer]


def test_a_finished_turns_ask_may_start_above_the_viewport():
    ask = "What I need: the vendor's name and the event where you took the photo."
    screen = _auto_screen(ask).replace(VISIBLE_SCREEN + "\n", "").replace(
        "the event", VISIBLE_SCREEN + "\nthe event", 1)
    assert VISIBLE_SCREEN in screen
    question = {"prompt": ask, "answer_style": "text"}
    parsed = {"question": question, "offers": ["vendor's name", "the event where you took"]}
    result = classify(_pane("claude"), screen, _llm(parsed))
    assert result["question"]["prompt"] == ask and result["activity"] == "waiting"
    # Offered from above the viewport too, and across its boundary without a blank row.
    assert result["offers"] == ["vendor's name", "the event where you took"]
    # An earlier turn's question, answered above the viewport, is not the final message's.
    old = "Which format should the export use?"
    earlier = f"● {old}\n✻ Baked for 9s\n❯ csv\n{VISIBLE_SCREEN}\n" + screen.replace(
        VISIBLE_SCREEN + "\n", "")
    parsed = {"question": {"prompt": old, "answer_style": "text"}}
    assert "question" not in classify(_pane("claude"), earlier, _llm(parsed))
    # Nor when a newer message begins in the viewport: the history above it is older.
    newer = (f"● {old}\n✻ Baked for 9s\n❯ csv\n{VISIBLE_SCREEN}\n● Exported as csv.\n"
             "✻ Baked for 3s\n\n❯\n  ⏵⏵ auto mode on")
    assert "question" not in classify(_pane("claude"), newer, _llm(parsed))
    # A boundary-spanning question keeps the rows it cites from above the viewport.
    listed = ("Two fixes:\n  1. Retry on 408 like on 503.\n  2. Raise the test's retry limit.\n"
              f"  Which one?\n{VISIBLE_SCREEN}\n✻ Baked for 3s\n\n❯\n  ⏵⏵ auto mode on")
    q = {"prompt": "Which one?", "answer_style": "text", "subject": "Two fixes:",
         "items": ["1. Retry on 408 like on 503.", "2. Raise the test's retry limit."]}
    got = classify(_pane("claude"), "● " + listed, _llm({"question": q}))["question"]
    assert got["items"] == q["items"] and got["subject"] == "Two fixes:"
    # The whole final message, its stamp included, may sit above the viewport, with only
    # the input box and the footer below: it is still the final message.
    above = ("● Approvals to merge PR #41 and PR #42 are still waiting on you.\n✻ Baked for 3s\n"
             f"{VISIBLE_SCREEN}\n\n\n❯\n  ⏵⏵ auto mode on")
    result = classify(_pane("claude"), above, _llm({"offers": ["merge PR #41", "merge PR #42"]}))
    assert result["offers"] == ["merge PR #41", "merge PR #42"] and result["activity"] == "waiting"
    # A stamp above the viewport and a newer submitted message below it: still running.
    newer_turn = (f"● Done with the docs.\n✻ Baked for 3s\n{VISIBLE_SCREEN}\n❯ now the tests\n\n"
                  "● Running the tests\n\n❯\n  ⏵⏵ auto mode on")
    running = classify(_pane("claude"), newer_turn, _llm({"activity": "running"}))
    assert running["activity"] == "running"
    # The agent list's "● main" row under the input box is no newer message.
    agents = ("● " + listed
              + "\n\n  ● main\n  ◯ general-purpose  Copilot loop  21m 14s · ↓ 88.2k tokens\n")
    got = classify(_pane("claude"), agents, _llm({"question": dict(q)}))["question"]
    assert got["prompt"] == "Which one?" and got["items"] == q["items"]


def test_an_offer_the_model_returns_is_a_user_wait():
    """Its next step is the user's (run this, say that), so it waits on the user as a
    question does, outside auto mode too; a turn that offers nothing stays idle."""
    screen = _auto_screen('Say "merge 415" to queue it.').replace("⏵⏵ auto mode on", "")
    read = {"activity": "idle", "tool": "claude", "offers": ["merge 415"]}
    result = classify(_pane("claude"), screen, _llm(read))
    assert (result["activity"], result["waiting_on"], result.get("question")) == (
        "waiting", "user", None)
    assert classify(_pane("claude"), screen, _llm({"activity": "idle"}))["activity"] == "idle"


def test_a_sent_offer_is_spent():
    # Sent, the command is echoed under the turn's stamp with its output: done, not offered.
    handed = _auto_screen("Run it yourself:\n\n  ! make deploy")
    sent = handed.replace("\n\n❯", "\n\n! make deploy\n  ⎿  Uploading 3 files…\n\n❯")
    read = {"tool": "claude", "activity": "waiting", "waiting_on": "user",
            "offers": ["! make deploy"]}
    result = classify(_pane("claude"), sent, _llm({**read}))  # classify edits its read
    assert (result["activity"], result.get("waiting_on"), result.get("offers")) == (
        "idle", None, None)
    # Only that command: another offer still waits on the user.
    both = {**read, "offers": ["! make deploy", "! make smoke"]}
    two = sent.replace("  ! make deploy\n", "  ! make deploy\n  ! make smoke\n", 1)
    result = classify(_pane("claude"), two, _llm(both))
    assert (result["activity"], result.get("offers")) == ("waiting", ["! make smoke"])
    # Wrapped in a narrow pane, the echo is still that command.
    wrapped = sent.replace("\n! make deploy\n", "\n! make deploy TARGET=\nstaging\n").replace(
        "  ! make deploy", "  ! make deploy TARGET=staging")
    result = classify(_pane("claude"), wrapped,
                      _llm({**read, "offers": ["! make deploy TARGET=staging"]}))
    assert (result["activity"], result.get("offers")) == ("idle", None)
    # Its spaces are its own: an echo of `touch 'ab'` or `touch 'a  b'` is not `touch 'a b'`.
    for echo in ("! touch 'ab'", "! touch 'a  b'"):
        quoted = sent.replace("\n! make deploy\n", f"\n{echo}\n").replace(
            "  ! make deploy", "  ! touch 'a b'")
        result = classify(_pane("claude"), quoted, _llm({**read, "offers": ["! touch 'a b'"]}))
        assert (result["activity"], result.get("offers")) == ("waiting", ["! touch 'a b'"])
    # A longer command, or output that names it, is not the command sent.
    for other in ("! make deployment", "  ⎿  next: ! make deploy",
                  "! make deploy\n--force\n  ⎿  Uploading 3 files…"):
        unsent = handed.replace("\n\n❯", f"\n\n{other}\n\n❯")
        result = classify(_pane("claude"), unsent, _llm({**read}))
        assert (result["activity"], result.get("offers")) == ("waiting", ["! make deploy"])


def test_an_unsent_draft_keeps_the_handed_over_offer():
    # The input box's draft, a "!" one too, is not part of the final message.
    handed = _auto_screen("Run it yourself:\n\n  ! make deploy")
    rule = "\n" + "─" * 40 + "\n"
    framed = handed.replace("\n\n❯\n", f"\n╭{'─' * 40}╮\n│ ! make deploy │\n╰{'─' * 40}╯\n")
    for boxed in (handed.replace("\n\n❯\n", rule + "! make deploy" + rule), framed):
        assert classify(_pane("claude"), boxed, _llm({"tool": "claude", "offers": [
            "! make deploy"]}))["offers"] == ["! make deploy"]
    # Not yet sent, with no duration stamp to end the turn: the offer stands.
    unstamped = handed.replace("✻ Baked for 16s\n", "")
    assert classify(_pane("claude"), unstamped, _llm({"tool": "claude", "offers": [
        "! make deploy"]}))["offers"] == ["! make deploy"]


def test_offers_the_model_names_are_kept_only_as_the_screen_shows_them():
    screen = _auto_screen("Please run it yourself:\n\n  ! gh pr merge 327\n  --squash\n\n"
                          '  Then say "merge 415".')
    read = {"tool": "claude", "activity": "waiting", "offers": [
        "! gh pr merge 327 --squash",  # wrapped on screen: kept whole
        "! gh pr merge 327\n--squash",  # the wrap copied as a row break: sent as one line
        "merge 415",  # kept
        "! rm -rf ~",  # not on screen: dropped
        "! gh pr merge 327 --admin",  # not as the screen shows it: dropped
        "! gh pr merge  327 --squash",  # nor its spacing
        {"text": "x"}, 7]}  # not text: dropped
    assert classify(_pane("claude"), screen, _llm(read))["offers"] == [
        "! gh pr merge 327 --squash", "merge 415"]
    assert "offers" not in classify(_pane("claude"), screen, _llm({"offers": ["! rm -rf ~"]}))
    blank = _auto_screen("Run:\n\n  ! printf '%s' 'a\n\n  b'")  # a blank row is no wrap
    for offer in ("! printf '%s' 'a b'", "! printf '%s' 'a  b'"):
        for screen in (blank, blank.replace("'a\n\n", "'a\n   \n")):  # whitespace-only too
            assert "offers" not in classify(_pane("claude"), screen, _llm({"offers": [offer]}))
    words = " ".join(f"w{i}" for i in range(40))  # a near-miss over many wraps stays fast
    near = _auto_screen("\n    ".join(words.split(" ")) + " x")
    assert "offers" not in classify(_pane("claude"), near, _llm({"offers": [words + " y"]}))
    quoted = _auto_screen("Run it:\n\n  ▎ ! make deploy")  # a block quote's bar is no text
    assert classify(_pane("claude"), quoted, _llm({"offers": ["! make deploy"]}))["offers"] == [
        "! make deploy"]


def test_an_offered_command_must_be_one_bash_reads_whole():
    screen = _auto_screen("Run this:\n\n  ! python <<'PY'\n\n  print(1)\n  PY\n\n"
                          "  ! make deploy && (\n\n  ! make deploy \\")  # cut, open, continued
    for offer in ("! python <<'PY'", "! make deploy && (", "! make deploy \\"):
        assert "offers" not in classify(_pane("claude"), screen, _llm({"offers": [offer]}))


def test_offers_stop_at_three():
    shown = " ".join(f"! make t{i}" for i in range(5))
    offers = [f"! make t{i}" for i in range(5)]
    assert classify(_pane("claude"), _auto_screen(shown), _llm({"offers": offers}))[
        "offers"] == offers[:3]


def test_items_and_subject_the_model_cites_must_be_on_screen():
    message = ("Two ways to fix the timeouts:\n\n  A. Answer first.\n  B. Cache the stock.\n\n"
               "  Go with A or B?")
    screen = _auto_screen(message)  # auto mode: its closing ask keeps the model's rows
    question = {"prompt": "Go with A or B?", "answer_style": "text",
                "items": ["A. Answer first.", "B. Cache the stock.", "C. Invented option."],
                "subject": "Two ways to fix the timeouts:", "link": "https://ci.example/run/7"}
    q = classify(_pane("claude"), screen, _llm({"tool": "claude", "question": question}))[
        "question"]
    assert q["link"] == question["link"]  # the web keeps it only among the screen's links
    assert q["items"] == ["A. Answer first.", "B. Cache the stock."]
    assert q["subject"] == "Two ways to fix the timeouts:"
    made_up = {**question, "items": ["C. Invented option."], "subject": "A made-up heading"}
    q = classify(_pane("claude"), screen, _llm({"tool": "claude", "question": made_up}))[
        "question"]
    assert "items" not in q and "subject" not in q


def test_a_block_quoted_draft_is_copyable_without_its_bars():
    draft = "Line one of the post.\n\nLine two.\nhttps://example.com/x"
    quoted = "\n".join(f"  ▎ {row}" if row else "  ▎" for row in draft.split("\n"))
    screen = _auto_screen(f"Here's the draft:\n\n{quoted}\n\n  Want it shorter?")
    read = {"copyables": [{"label": "Post", "text": draft}]}
    result = classify(_pane("claude"), screen, _llm(read))
    assert result["copyables"] == [{"label": "Post", "text": draft}]


def test_a_draft_with_a_hyperlink_is_copyable_as_shown():
    # The capture keeps a terminal hyperlink's hidden target; the screen shows its label.
    draft = "Hi Ana, could you look at acme/widgets#42 today?\nThe docs say why.\nSee src/[id].ts"
    captured = draft.replace("acme/widgets#42", "[acme/widgets#42](https://example.com/42)").replace(
        "docs", "[docs](https://example.com/Widget_(tool))").replace(
        "src/[id].ts", "[src/[id].ts](https://example.com/file)")
    quoted = "\n".join(f"  ▎ {row}" for row in captured.split("\n"))
    screen = _auto_screen(f"Here's a message for Ana:\n\n{quoted}\n\n✻ Waiting for 1 agent")
    def copies(text):
        read = {"copyables": [{"label": "", "text": text}]}
        copied = classify(_pane("claude"), screen, _llm(read)).get("copyables")
        return copied and [c["text"] for c in copied]

    for text in (draft, captured):  # as shown, or with its real targets
        assert copies(text) == [text]
    assert copies(captured.replace("example.com/42", "example.com/99")) is None
    assert copies(f"{captured}\n{draft}") is None  # each form must be on screen alone


def test_claude_mode_is_read_off_the_status_line_and_given_to_the_model():
    seen = []
    card = classify(_pane("claude"), _auto_screen("Done."),  # its last row: "⏵⏵ auto mode on"
                    lambda _s, text: seen.append(text) or {"tool": "claude", "mode": "plan"})
    assert "mode: 'auto mode'" in seen[0]
    assert card["mode"] == "auto mode"  # the screen's words, not the model's guess
    quoted = "\x1e[visible screen]\x1f\n• ⏵⏵ auto mode on\n" + "\n".join(["out"] * 5) + "\n› "
    card = classify(_pane("codex"), quoted,
                    lambda _s, text: seen.append(text) or {"tool": "codex", "mode": "plan"})
    assert "mode:" not in seen[1]  # quoted above the last rows: not the status line
    assert "mode" not in card
    quoted = "\x1e[visible screen]\x1f\n• Claude's footer read:\n  ⏸ plan mode on\n› "
    card = classify(_pane("codex"), quoted, lambda _s, _t: {"tool": "codex"})
    assert "mode" not in card  # in the last rows, but another agent's card


def test_bare_command_after_a_colon_ending_its_paragraph_is_offered():
    one = 'Run this yourself: ! echo "send-it test $(date +%T)"'
    result = classify(_pane("claude"), _auto_screen(one), _llm({"offers": [one[19:]]}))
    assert result["offers"] == ['! echo "send-it test $(date +%T)"']
    command = ("! export PYTHONPATH=/tmp/demo/lib P=demo-app; source ~/.config/demo/api.env && "
               'printf %s "$DEMO_API_KEY" | gcloud secrets create demo-key --project "$P" '
               '--data-file=- && gcloud run deploy demo-app --project "$P" --region us-east1')
    reply = f"Done.\n\nSo please run this one command yourself. It never prints the key: {command}"
    words, rows = reply.split(" "), []  # the screen wraps it over several rows
    while words:
        rows.append(" ".join(words[:9]))
        words = words[9:]
    result = classify(_pane("claude"), _auto_screen("\n  ".join(rows)), _llm({"offers": [command]}))
    assert result["offers"] == [command]
    glob = "Run this yourself: ! cp * /tmp/backup"  # a wrap before a glob is no list item
    result = classify(_pane("claude"), _auto_screen(glob.replace(" * ", "\n  * ")),
                      _llm({"offers": [glob[19:]]}))
    assert result["offers"] == ["! cp * /tmp/backup"]
    spaced = "Run this yourself: ! printf '%s' 'a  b'"  # its own spacing, as the screen shows
    result = classify(_pane("claude"), _auto_screen(spaced), _llm({"offers": [spaced[19:]]}))
    assert result["offers"] == ["! printf '%s' 'a  b'"]
    for reply, shown in (('Run this yourself: ! echo "Ready?"',) * 2,  # its own "?"
                         ("Run this yourself: ! echo hello world",  # wrapped onto a "! " row
                          "Run this yourself:\n  ! echo hello\n  world")):
        result = classify(_pane("claude"), _auto_screen(shown), _llm({"offers": [reply[19:]]}))
        assert result["offers"] == [reply[19:]]

@pytest.fixture
def replies():
    classify_mod._replies.clear()
    calls = []

    def make(answer):
        def fn(system, text):
            assert system == classify_mod._REPLIES_SYSTEM
            calls.append(text)
            return answer
        return fn

    yield make, calls
    classify_mod._replies.clear()


ASK = "Should I send it to Copilot, then merge?"


def _ask(replies_fn, model_q=None, message=ASK):
    model_q = model_q or {"prompt": message, "answer_style": "text"}
    result = classify(_pane("claude"), _auto_screen(message),
                      _llm({"tool": "claude", "question": model_q}), replies_fn=replies_fn)
    return result["question"]


def test_closing_question_gets_model_replies_accept_then_decline_once(replies):
    make, calls = replies
    answer = {"options": ["Yes, do both", "No, hold off", ASK]}
    for _ in range(2):
        assert _ask(make(answer))["options"] == ["Yes, do both", "No, hold off"]
    assert calls == [ASK]  # one call per distinct question, and it sees only the question


def test_a_text_questions_ask_is_what_the_phone_prints_and_what_buttons_answer(replies):
    """The prompt is the on-screen quote; the ask words it for a phone with no screen in
    view, and the reply buttons are written for the ask."""
    make, calls = replies
    asked, ask = "Shall I do 2 now?", "Shall I  repaint the\nfence now?"
    q = _ask(make({"options": ["Yes, repaint it", "No"]}),
             {"prompt": asked, "answer_style": "text", "ask": ask}, message=asked)
    assert (q["prompt"], q["ask"]) == (asked, "Shall I repaint the fence now?")
    assert calls == [q["ask"]] and q["options"] == ["Yes, repaint it", "No"]
    # An ask too long for a card, or not a sentence at all, leaves the prompt to stand.
    for junk in ("x" * (classify_mod.ASK_MAX + 1), ["Shall I?"], "\x1b[2J"):
        assert "ask" not in _ask(None, {"prompt": asked, "ask": junk}, message=asked)
    # No ask without its quote on screen: the question is not kept at all.
    assert not classify(_pane("claude"), "\x1e[visible screen]\x1f\n● Done.\n", _llm({
        "tool": "claude", "question": {"prompt": asked, "ask": ask}})).get("question")


def test_open_ended_or_failed_replies_show_no_buttons(replies):
    make, calls = replies
    for answer in (None, {"options": "junk"}, ["Yes"], {}, {"options": []}):
        assert "options" not in _ask(make(answer), message="Which env should I use?")
    assert len(calls) == 5  # failures retry; the empty list is an answer and is cached
    asked = "Which env should I use?"
    assert "options" not in _ask(make({"options": ["Yes", "No"]}), message=asked)
    assert len(calls) == 5  # ... so the cached empty answer stood


def test_the_models_own_options_skip_the_extra_call(replies):
    make, calls = replies
    own = {"prompt": ASK, "options": ["go", "wait"]}
    assert _ask(make({"options": ["x", "y"]}), own)["options"] == ["go", "wait"]
    assert calls == []
    # Numbered options are replies too.
    choice = {"prompt": "Which backend?", "options": ["1. PostgreSQL", "2. Redis"]}
    assert _ask(make({}), choice, "Which backend?")["options"] == choice["options"]


def test_a_handed_over_command_gets_no_reply_buttons(replies):
    make, calls = replies
    ask = "Run it yourself: ! make tea"
    model = {"question": {"prompt": ask, "answer_style": "text"}, "offers": ["! make tea"]}
    out = classify(_pane("claude"), _auto_screen(ask), _llm(model), replies_fn=make({}))
    assert out["offers"] == ["! make tea"] and "options" not in out["question"] and not calls
    shell = classify(_pane("bash"), "Continue? [y/N] ", _llm({
        "tool": "shell", "question": {"prompt": "Continue?", "answer_style": "text"}}),
        replies_fn=make({"options": ["Yes", "No"]}))
    assert "options" not in shell["question"] and not calls  # a shell reads its own input


def test_generated_reply_buttons_clear_the_models_free_text(replies):
    make, _ = replies
    ask, buttons = "Should I publish it now?", ["Yes, publish it", "No, wait"]
    model = {"question": {"prompt": ask, "answer_style": "text", "free_text": 1}}
    out = classify(_pane("claude"), _auto_screen(ask), _llm(model),
                   replies_fn=make({"options": buttons}))
    assert out["question"]["options"] == buttons and "free_text" not in out["question"]


def test_the_reply_call_keeps_the_offers_its_buttons_do_not_already_say(replies):
    """The reply call sees the parse's offers and returns those that still add something
    beside its buttons: the model drops "no" beside "No, wait" and keeps "push"."""
    make, calls = replies
    ask = "Should I publish it now?"
    screen = f'Say "push" to push it. You said "no" before the tasting.\n\n  {ask}'
    model = lambda offers: lambda system, text: {  # noqa: E731  fresh: classify edits it
        "question": {"prompt": ask, "answer_style": "text"}, "offers": offers}
    buttons = ["Yes, publish it", "No, wait"]
    for answer, offers in (({"options": buttons, "offers": ["push"]}, ["push"]),
                           ({"options": buttons}, ["push", "no"]),  # no say: all stay
                           ({"options": [], "offers": []}, ["push", "no"]),  # no buttons
                           ({"options": buttons, "offers": ["Push"]}, ["push"]),  # its case
                           ({"options": buttons, "offers": ["push it"]}, ["push", "no"])):
        classify_mod._replies.clear()
        out = classify(_pane("claude"), _auto_screen(screen), model(["push", "no"]),
                       replies_fn=make(answer))
        assert out.get("offers") == offers and out["question"].get("options") == (
            answer["options"] or None)
    assert calls[-1] == f'{ask}\n\nOffers: ["push", "no"]'
    # A number is not the offer it reads as: every offer stays.
    classify_mod._replies.clear()
    out = classify(_pane("claude"), _auto_screen(f"{screen} Or say 7."), model(["push", "7"]),
                   replies_fn=make({"options": buttons, "offers": [7]}))
    assert out["offers"] == ["push", "7"]
    # The call sees an offer as the screen shows it, not the transcript's longer block.
    classify_mod._replies.clear()
    out = classify(_pane("claude"), _auto_screen(screen), model(["push", "no"]),
                   replies_fn=make({"options": buttons, "offers": ["push"]}),
                   reply='Say "push" to push it.\n\n```\npush --tags origin\n```\n')
    assert calls[-1] == f'{ask}\n\nOffers: ["push", "no"]'
    assert out["offers"] == ["push --tags origin"]
    # Two offers that expand to one block are one button: the kept one keeps it.
    classify_mod._replies.clear()
    out = classify(_pane("claude"), _auto_screen(f"{screen} Or no notifications."),
                   model(["no", "no notifications"]),
                   replies_fn=make({"options": buttons, "offers": ["no notifications"]}),
                   reply="Pick:\n\n```\nno notifications please\n```\n")
    assert out["offers"] == ["no notifications please"]
    # The offers are part of what was asked: other offers ask again.
    classify(_pane("claude"), _auto_screen(screen), model(["push"]),
             replies_fn=make({"options": buttons}))
    assert calls[-1] == f'{ask}\n\nOffers: ["push"]'


def test_only_an_accept_and_a_decline_are_usable(replies):
    """Two replies are asked for: any other count is the model off its task, never picked
    from by their words."""
    make, calls = replies
    five = {"options": ["Yes, all", "Yes, but check a", "Check b", "Check c", "No"]}
    assert "options" not in _ask(make(five))
    late = {"options": ["No", "Yes, publish it", "Yes, but wait for approval"]}
    assert "options" not in _ask(make(late), message="Should I go?")
    assert "options" not in _ask(make({"options": ["Yes"]}), message="Should I stop?")
    assert "options" not in _ask(make({"options": ["Yes"]}), message="Should I stop?")
    assert "options" not in _ask(make({"options": ["\x1b", ""]}), message="Should I stop?")
    assert len(calls) == 5  # none of these was cached


def test_reply_options_are_sanitized(replies):
    make, _ = replies
    raw = ["Yes", "yes", "ok\x1b[A", "x" * 61, 7, ASK, "No"]
    assert _ask(make({"options": raw}))["options"] == ["Yes", "No"]


def test_transcript_code_blocks_beat_the_models_retyping():
    reply = ("Run this on the desktop. It changes nothing.\n\n```bash\n{\n  uname -a\n  lpstat -t\n"
             "} 2>&1 | tee /tmp/report.txt\n```\n\nThen:\n\n```\ncat /tmp/report.txt\n````\n")
    retyped = {"copyables": [{"text": "{ lpstat -t; } 2>&1 | tee /tmp/report.txt"}]}
    shown = "  cat /tmp/report.txt"
    tail = "    uname -a\n    lpstat -t\n  } 2>&1 | tee /tmp/report.txt\n"  # "{" scrolled off
    result = classify(_pane("node"), tail + shown, _llm(retyped), reply=reply)
    assert result["copyables"] == [  # in the reply's order, named by their first words
        {"label": "Code: { uname -a lpstat -t } 2>&1 | tee /tmp/r…",
         "text": "{\n  uname -a\n  lpstat -t\n} 2>&1 | tee /tmp/report.txt"},
        {"label": "Text: cat /tmp/report.txt", "text": "cat /tmp/report.txt"},
    ]
    # A list item's fence indent is markup; indentation inside the code is kept.
    nested = "1. Add:\n\n   ```\n       return x\n   ```\n"
    assert classify(_pane(), "       return x", _llm({}), reply=nested)["copyables"] == [
        {"label": "Text: return x", "text": "    return x"}]
    # Continued lines count as one, as the screen side joins them.
    cont = "```\nsudo grep -n x \\\n  /etc/a \\\n  /etc/b\necho done\n```"
    assert classify(_pane(), "sudo grep -n x \\\n    /etc/a \\\n    /etc/b\necho done",
                    _llm({}), reply=cont)["copyables"][0]["text"].endswith("echo done")
    # A generic closing line alone doesn't ground a block.
    assert "copyables" not in classify(_pane(), "other\n}", _llm({}),
                                       reply="```\nf() {\n  g\n}\n```")
    # A reply whose blocks aren't on screen is stale; the model's picks stand in.
    result = classify(_pane(), "git status", _llm({"copyables": [{"text": "git status"}]}),
                      reply=reply)
    assert result["copyables"] == [{"label": "Text: git status", "text": "git status"}]


@pytest.mark.parametrize(("sample", "tool", "style", "kept"), [
    ("82_shell_answered_npx_prompt_then_output", "shell", "text", False),
    ("82_shell_answered_npx_prompt_then_output", "shell", "menu", True),  # options follow it
    ("82_shell_answered_npx_prompt_then_output", "claude", "text", True),  # agent widgets
    ("83_shell_pending_npx_prompt", "shell", "text", True),  # the cursor is on it
])
def test_shell_prompt_with_output_after_it_was_answered(sample, tool, style, kept):
    seen = []
    result = classify(_pane("node"), _sample(sample), lambda system, text: seen.append(text) or {
        "tool": tool, "activity": "waiting",
        "question": {"prompt": "Ok to proceed? (y)", "answer_style": style},
    })
    assert bool(result.get("question")) is kept
    assert result["activity"] == "waiting"
    assert ("[Completed prompt" in seen[-1]) is not kept


_WELCOME = ("\x1e[visible screen]\x1f\n────\n⟪/dim⟫❯\xa0⟪placeholder⟫Try 'fix'⟪/placeholder⟫"
            "⟪dim⟫\n────\n  ~/src/app | Sonnet 5.5\n  Welcome back! Recent sessions to resume:\n"
            "  live  Rename the webhook handler\n  ⏵⏵ auto mode on")


def test_list_below_an_empty_input_box_is_chrome_not_a_question():
    calls = []
    def read(_prompt, text):
        calls.append(text)
        if len(calls) == 1:
            return {"tool": "claude", "activity": "idle", "question": {
                "prompt": "Welcome back! Recent sessions to resume:", "answer_style": "cursor"}}
        assert "Welcome back" not in text and "Rename" not in text
        return {"tool": "claude", "activity": "idle", "headline": "Ready for a new task"}
    result = classify(_pane("claude"), _WELCOME, read)
    assert len(calls) == 2
    assert "question" not in result and result["activity"] == "idle"


@pytest.mark.parametrize(("screen", "prompt"), [
    ("  Resume session\n  ❯ Mid-file imports cleanup\n    tmuxrc-dev\n  Esc to cancel",
     "Resume session"),  # the real picker: its ❯ cursor row has text, no empty box
    ("● Should I open the PR now?\n────\n❯\xa0\n────\n  ~/src/app | Sonnet 5.5",
     "Should I open the PR now?"),  # asked above the empty box
])
def test_question_not_below_an_empty_input_box_stands(screen, prompt):
    result = classify(_pane("claude"), f"\x1e[visible screen]\x1f\n{screen}", _llm({
        "tool": "claude", "question": {"prompt": prompt, "answer_style": "cursor"}}))
    assert result["question"]["prompt"] == prompt


_PANEL = """▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔ ◐ medium · /effort ▔
   Settings  Status   Config   Usage   Stats

   ╭──────────────────────╮
   │ ⌕ Search settings…   │
   ╰──────────────────────╯

   ❯ Auto-compact                true
     Theme                       Auto (match terminal) ›

   Type to filter · Enter/↓ to select · ↑ to tabs · Esc to clear"""


def test_a_tabbed_panel_the_user_opened_is_not_a_question():
    asking = {"tool": "claude", "activity": "waiting", "waiting_on": "user", "question": {
        "prompt": "Search settings…", "answer_style": "cursor", "options": ["Auto-compact"]}}
    result = classify(_pane("claude"), f"{tmux.VISIBLE_SCREEN}\n{_PANEL}", lambda s, t: asking)
    assert "question" not in result
    assert result["activity"] == "idle"
    # A failed parse of the same panel is grounded by it too: idle (not the running it
    # carried over), and not reparsed.
    failed = {"tool": "claude", "activity": "running", "parse_ok": False}
    result = classify(_pane("claude"), f"{tmux.VISIBLE_SCREEN}\n{_PANEL}", lambda s, t: failed)
    assert (result["activity"], "parse_ok" in result) == ("idle", False)
    # Only while its own footer is the last row: a later dialog below a lookalike asks.
    asking["question"] = {"prompt": "Switch the output to tabs?", "answer_style": "text"}
    lookalike = _PANEL.rsplit("\n", 1)[0] + "\n\nSwitch the output to tabs?"  # its own words
    assert "question" in classify(_pane("claude"), lookalike, lambda s, t: asking)
    ruled, boxed = "────────\n Proceed?\n ❯ No\n   Yes", "╭─────╮\n│ Proceed? │\n│ ❯ No │\n╰─────╯"
    for dialog in (ruled, boxed):
        later = {"tool": "claude", "question": {"prompt": "Proceed?", "answer_style": "cursor",
                                                "options": ["No", "Yes"]}}
        text = f"{tmux.VISIBLE_SCREEN}\n{_PANEL}\n{dialog}"
        assert "question" in classify(_pane("claude"), text, lambda s, t, q=later: q)


_PLUGIN_PANEL = """▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
 Plugins  Discover   Installed   Marketplaces   Errors

 ╭──────────────────╮
 │ ⌕ Search…        │
 ╰──────────────────╯
 ❯ code-review      claude-plugins-official
   pr-tools         acme-marketplace

 Space to toggle · Enter to details · Esc to back"""
_NEW_CONFIG_PANEL = """▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
   Settings  Status   Config   Usage   Stats
   ❯ Auto-compact                true
     Theme                       Auto (match terminal) ›

   Enter/Space to change · / to search · Esc to close"""


@pytest.mark.parametrize("screen", [
    _sample("97_claude_config_panel_search_footer"),
    f"{tmux.VISIBLE_SCREEN}\n{_NEW_CONFIG_PANEL}",  # no search box: the ❯ name/value row
    f"{tmux.VISIBLE_SCREEN}\n{_PLUGIN_PANEL}",
])
def test_a_tabbed_panel_is_read_by_its_shape_not_one_footer(screen):
    asking = {"tool": "claude", "activity": "waiting", "waiting_on": "user", "question": {
        "prompt": "Search settings…", "answer_style": "cursor", "options": ["Auto-compact"]}}
    result = classify(_pane("claude"), screen, lambda s, t: asking)
    assert ("question" in result, result["activity"]) == (False, "idle")


def test_a_tabbed_question_is_still_a_question():
    # Multi-question AskUserQuestion: its tab bar opens on an arrow and its Esc cancels.
    screen = """▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
←  ☐ Scope  ☐ Approach  ✔ Submit  →

Which scope?

❯ 1. Whole repo        every package
  2. One package       just web/

Enter to select · Tab/Arrow keys to navigate · Esc to cancel"""
    asking = {"tool": "claude", "question": {"prompt": "Which scope?", "answer_style": "cursor",
                                             "options": ["Whole repo", "One package"]}}
    result = classify(_pane("claude"), f"{tmux.VISIBLE_SCREEN}\n{screen}", lambda s, t: asking)
    assert "question" in result


def test_codex_turn_open_in_its_rollout_is_running():
    # Codex hides its live row while a message prints mid-turn; its rollout still has the
    # turn open. A question it asks, and a turn the rollout has closed, keep the read.
    streaming = _sample("139_codex_streaming_reply_mid_turn")
    for live, activity in ((True, "running"), (False, "idle"), (None, "idle")):
        assert classify(_pane("node"), streaming, _llm({"tool": "codex", "activity": "idle"}),
                        turn_live=live)["activity"] == activity
    ask = {"prompt": "Which branch?", "answer_style": "text"}
    asked = classify(_pane("node"), streaming, _llm(
        {"tool": "codex", "activity": "waiting", "question": ask}), turn_live=True)
    assert asked["activity"] == "waiting"
    unread = classify(_pane("codex"), streaming, _llm(None), prev_activity="idle", turn_live=True)
    assert unread["activity"] == "running" and unread["parse_ok"] is False


@pytest.mark.parametrize("command", ["agy", "antigravity"])
def test_antigravity_process_wins_over_backend_model(command):
    result = classify(
        _pane(command), "Antigravity CLI\nGemini 4 Argon\n> ",
        _llm({"tool": "gemini", "activity": "idle"}),
    )
    assert result["tool"] == "antigravity"


def test_freehand_process_wins_over_backend_model_and_scopes_hint():
    seen = {}

    def llm(system, text):
        seen["prompt"] = system
        return {"tool": "codex", "activity": "idle", "model": "gpt-5.4"}

    screen = ("  Freehand  v0.4.0\n  Give the model a freehand!\n\n"
              "────────────\n› \n────────────\ngpt-5.4 · high · ? for shortcuts\n")
    result = classify(_pane("freehand"), screen, llm)
    assert result["tool"] == "freehand"
    assert "report tool=freehand" in seen["prompt"]
    # Other agents' prompts stay untouched.
    other = {}
    classify(_pane("claude"), "❯ ", lambda s, _t: other.setdefault("prompt", s) and {
        "tool": "claude", "activity": "idle",
    })
    assert "report tool=freehand" not in other["prompt"]


def test_an_offer_the_screen_cut_is_the_replys_whole_command():
    """The model picks the offer; the reply's one-line code block it begins (word for word)
    is its exact text, the part the screen wrapped onto later rows included."""
    shown = _auto_screen("Run it:\n\n  ! terraform apply\n  /tmp/demo/p.tfplan\n\n  Then tell me.")
    reply = "Run it:\n\n```\n! terraform apply /tmp/demo/p.tfplan\n```\n\nThen tell me."
    for offer, sent in (("! terraform apply", "! terraform apply /tmp/demo/p.tfplan"),
                        ("! terraform", "! terraform apply /tmp/demo/p.tfplan")):
        assert classify(_pane("claude"), shown, _llm({"offers": [offer]}), reply=reply)[
            "offers"] == [sent]
    # Part of a word is not on the screen.
    assert "offers" not in classify(_pane("claude"), shown, _llm({"offers": ["! terra"]}))


def test_copyables_the_model_marks_to_send_here_are_offers_in_its_order():
    shown = _auto_screen("Run them in order:\n\n  ! make migrate\n\n  ! make deploy\n\n"
                         "  Then tell me.")
    model = {"copyables": [{"label": "First", "text": "make migrate", "send": "! make migrate"},
                           {"label": "Second", "text": "make deploy", "send": "! make deploy"},
                           {"label": "Log", "text": "make: done"}]}
    assert classify(_pane("claude"), shown, _llm(model))["offers"] == ["! make migrate",
                                                                       "! make deploy"]


def test_an_offer_the_reply_has_whole_is_kept_over_a_longer_block():
    shown = _auto_screen("Run:\n\n  ! make migrate\n\n  ! make migrate --check")
    reply = "Run:\n\n```\n! make migrate\n```\n\n```\n! make migrate --check\n```"
    spaced = reply + "\n\n```\n!  make migrate\n```"  # the same words twice: ambiguous too
    for offers, said in ((["! make migrate", "! make migrate --check"], reply),
                         (["! make"], reply), (["! make migrate"], spaced)):
        assert classify(_pane("claude"), shown, _llm({"offers": offers}), reply=said)[
            "offers"] == offers
    assert classify(_pane("claude"), shown, _llm(  # not a list: no sends, the offers stand
        {"copyables": True, "offers": ["! make migrate"]}))["offers"] == ["! make migrate"]


def test_a_corrective_read_replaces_the_sends_with_the_offers():
    screen = "Old approval?\n\x1e[visible screen]\x1f\n! make deploy\n› Ready"
    send = {"copyables": [{"label": "Deploy", "text": "make deploy", "send": "! make deploy"}]}
    for retry, want in (({"activity": "idle"}, None), ({"activity": "idle", **send},
                                                       ["! make deploy"])):
        replies = iter([{"tool": "codex", "question": {"prompt": "Old approval?"}, **send},
                        {"tool": "codex", **retry}])
        result = classify(_pane("codex"), screen,
                          lambda _prompt, _text, replies=replies: next(replies))
        assert "question" not in result and result.get("offers") == want


# Claude Code's welcome screen, abridged: its box, a recent session, an empty input row.
_NEW_SESSION = "\n".join([
    "╭─── Claude Code ─────────────────────────────╮",
    "│  Welcome back!      Recent activity          │",
    "│                     2d ago  Tidy the garden planner │",
    "│                     /resume for more         │",
    "╰──────────────────────────────────────────────╯",
    "", "─" * 40, "❯ ", "─" * 40, "  ? for shortcuts",
])


def test_a_new_session_reads_fresh_with_the_sessions_it_lists():
    read = {"tool": "claude", "activity": "idle", "fresh": True,
            "recent_sessions": ["Tidy the garden planner", "Invented elsewhere", 7,
                                "Tidy  the garden planner"]}
    r = classify(_pane("claude"), _NEW_SESSION, _llm(read))
    assert (r["fresh"], r["resumable"], r["recent_sessions"]) == (
        True, True, ["Tidy the garden planner"])
    # A draft led by blank rows inside the box: still fresh, but Resume would send it.
    blank_led = _NEW_SESSION.replace("❯ \n", "❯ \n\n  plan the beds\n")
    r = classify(_pane("claude"), blank_led, _llm(read))
    assert (r["fresh"], r.get("resumable")) == (True, None)


def test_fresh_is_dropped_once_anything_happened():
    read = {"tool": "claude", "activity": "idle", "fresh": True,
            "recent_sessions": ["Tidy the garden planner"]}
    sent = _NEW_SESSION.replace("\n\n", "\n\n❯ plan the beds\n\n● Done.\n\n✻ Worked for 4s\n\n", 1)
    # A draft too: Resume's typed command would land after it, and both would be sent.
    draft = _NEW_SESSION.replace("❯ ", "❯ plan the beds")
    for screen, extra in ((sent, {}), (draft, {}), (_NEW_SESSION, {"activity": "running"}),
                          (_NEW_SESSION, {"tool": "shell"})):
        r = classify(_pane("claude" if not extra.get("tool") else "bash"), screen,
                     _llm({**read, **extra}))
        assert "fresh" not in r and "recent_sessions" not in r


def test_resume_is_offered_only_over_an_empty_composer():
    # Resume types the agent's command into its composer: after a draft both would be sent.
    read = {"activity": "idle", "fresh": True, "recent_sessions": ["Sort the seed list"]}
    dim = lambda t: f"{tmux.DIM_OPEN}{t}{tmux.DIM_CLOSE}"  # noqa: E731
    gemini = "  Recent: Sort the seed list\n╭────────╮\n│ > {} │\n╰────────╯\n  ~/src  gemini-pro"
    opencode = ("  Recent: Sort the seed list\n┃\n┃  {}\n┃\n┃  Build · Model X · Provider\n"
                "╹━━━━━━━━\n ~/src   ctrl+p commands")
    normal = gemini.replace("gemini-pro", "[NORMAL] gemini-pro")
    cases = [("gemini", gemini, dim("Type your message"), True),
             ("gemini", normal, "", False),  # vim NORMAL mode: typed keys are editor commands
             ("gemini", gemini, "water the beds", False),
             ("opencode", opencode, "", True),
             ("opencode", opencode, dim('Ask anything... "Fix a TODO"'), True),
             ("opencode", opencode, "water the beds", False),
             ("omp", "  Recent: Sort the seed list\n > ", "", False),  # its composer is unread
             # A Gemini draft on the box's second row, under an empty "> " row.
             ("gemini", gemini.replace("│ > {} │", "│ > │\n│   water the beds │"), "", False),
             # A dim box and hint, the hint's dim run carried on from the row above it.
             ("gemini", gemini.replace("╭────────╮\n│ > {} │", dim("╭────────╮\n│") + " > "
                                       + tmux.DIM_OPEN + "Type a message\n│"), "", True),
             ("opencode", opencode.replace("┃", dim("┃")), "", True),
             ("opencode", opencode.replace("┃", dim("┃")), "water the beds", False),
             ("codex", "  Recent: Sort the seed list\n› \n  second line\n\n  ? for shortcuts", "",
              False),  # a multi-line draft whose first row is empty
             ("codex", "  Recent: Sort the seed list\n› \n\n  ? for shortcuts", "", True),
             # A compact footer, and a draft's rows like a footer over the real one, which is dim.
             ("codex", "  Recent: Sort the seed list\n› \n\n  gpt-6-codex high · ~/src · Ready", "",
              True),
             ("codex", ("  Recent: Sort the seed list\n› \n\n  gpt-6-codex high · ~/src · Ready\n\n"
                        + dim("  gpt-6-codex high · ~/src · Ready")), "", False),
             ("codex", ("  Recent: Sort the seed list\n› \n\n  Why is it at Context 100% left?\n\n"
                        + dim("  100% context left")), "", False),
             # Newer Codex: a box between two rules, any footer under it.
             *(("codex", ("  Recent: Sort the seed list\n────────────\n› {}\n────────────\n"
                          "  a name · Context 2% used\n  ? for shortcuts"), draft, empty)
               for draft, empty in (
                   (f"{tmux.PLACEHOLDER_OPEN}Ask anything{tmux.PLACEHOLDER_CLOSE}", True),
                   ("\n  water the beds", False))),
             # A draft led by blank rows: its text sits further down than the next row.
             ("codex", ("  Recent: Sort the seed list\n› \n\n  water the beds\n\n"
                        "  ? for shortcuts"), "", False),
             # A draft whose words read like the footer is no footer.
             ("codex", ("  Recent: Sort the seed list\n› \n\n  Explain how context used is "
                        "calculated"), "", False),
             ("codex", ("  Recent: Sort the seed list\n› \n  Explain how context used is "
                        "calculated\n\n  100% context left · ? for shortcuts"), "", False),
             # Freehand: its vim NORMAL mode would take /resume as editor keys, and nothing
             # on screen proves which mode it is in, so it is never offered Resume.
             ("freehand", ("  Recent: Sort the seed list\n────────────\n› {}\n────────────\n"
                           "gpt-5.4 · high · ? for shortcuts"), "", False)]
    for tool, screen, draft, resumable in cases:
        # The model's own "resumable" is no evidence: only the composer check sets it.
        model = {**read, "tool": tool, "resumable": True}
        r = classify(_pane(tool), screen.replace("{}", draft), _llm(model))
        assert r["fresh"] is True, (tool, draft)
        assert (r.get("resumable"), r.get("recent_sessions")) == (
            (True, ["Sort the seed list"]) if resumable else (None, None)), (tool, draft)


def test_a_corrective_read_decides_fresh():
    # The first read's question is not on screen, so the viewport is read again: its read of
    # the welcome screen is the card's, and the first read's is dropped with its question.
    bad = {"tool": "claude", "activity": "waiting", "fresh": True,
           "question": {"prompt": "Which bed first?", "answer_style": "text"}}
    good = {"tool": "claude", "activity": "idle", "fresh": True}
    for retry, fresh in ((good, True), ({"tool": "claude", "activity": "idle"}, None)):
        reads = [{**bad, "fresh": not fresh}, retry]
        r = classify(_pane("claude"), f"{VISIBLE_SCREEN}\n{_NEW_SESSION}",
                     lambda *_a, _r=reads, **_k: _r.pop(0))
        assert (r.get("fresh"), reads) == (fresh, [])


def test_a_startup_banner_with_no_turn_under_it_is_fresh():
    # Newer startup screens the model does not read as a welcome, invented: Codex's bare
    # banner over a › composer holding only its placeholder; Gemini's banner drawn twice
    # (before and after sign-in) over its box holding only its greyed vim-mode hint. The
    # banner makes them fresh, with Resume; a typed prompt drops Resume, and a turn under
    # the banner (a reply, or Codex's sent › row) drops fresh too.
    codex = ("  >_ OpenAI Codex (v0.169.0)\n     ~/src/tide-charts\n\n  Ask about the tides.\n\n"
             f"› {tmux.PLACEHOLDER_OPEN}Ask Codex to do anything{tmux.PLACEHOLDER_CLOSE}\n\n"
             "  gpt-6-codex medium · Context 100% left · Context 0% used")
    gemini = (" Gemini CLI v0.68.0\n Waiting for authentication...\n Gemini CLI v0.68.0\n"
              " Signed in with Google /auth\n Plan: Free tier\n╭──────────────╮\n"
              f"│ > {tmux.DIM_OPEN}Press 'Esc' for NORMAL mode.{tmux.DIM_CLOSE} │\n"
              "╰──────────────╯\n [INSERT]\n ~/src/recipe-scaler  main  quota 0% used")
    composer = {"codex": codex.split("\n")[5], "gemini": gemini.split("\n")[6]}
    typed = {"codex": "› slice it", "gemini": "│ > slice it │"}
    turn = {"codex": "› chart the tides\n\n• Charted.\n\n", "gemini": " > scale it\n\n ✦ Scaled.\n"}
    for tool, screen in (("codex", codex), ("gemini", gemini)):
        draft = screen.replace(composer[tool], typed[tool])
        ran = screen.replace(composer[tool], turn[tool] + composer[tool])
        for shown, want in ((screen, (True, True)), (draft, ((tool == "gemini") or None, None)),
                            (ran, (None, None))):
            # The model's own "fresh" is held to the same turn evidence as the banner.
            for said in ({}, {"fresh": True}):
                r = classify(_pane(tool), f"{VISIBLE_SCREEN}\n{shown}",
                             _llm({"tool": tool, "activity": "idle", **said}))
                assert (r.get("fresh"), r.get("resumable")) == want, (tool, said, shown)


KILN_URL = "https://kiln.example.com/login?code=Ab-Cd42"


@pytest.mark.parametrize("history, shown, kept", [
    ("", KILN_URL, True),  # wrapped across rows on the screen: still the link the agent means
    ("", "", False),
    (f"Sign in at {KILN_URL}\n", "", False),  # history only
    (f"Sign in at {KILN_URL}\n", KILN_URL.replace("Ab-Cd", "ab-cd"), False),  # other code
    (f"Sign in at {KILN_URL}\n", f"{KILN_URL}0", False),  # a longer code, same start
    ("", f"[Sign in]({KILN_URL}0)", False),  # nor as a hidden target
    ("", f"[Sign in]({KILN_URL}.)", False),  # a hidden target is compared whole
    ("", f"[Sign in]({KILN_URL}'0)", False),
    ("", f"[Sign in]({KILN_URL})", True),
    ("", f"[Sign in](https://redirect.example/?next=({KILN_URL}))", False),  # nested target
    ("", f"[Sign in](https://redirect.example/?next='{KILN_URL}')", False),
    ("", f"[Sign in](https://redirect.example/?next=(({KILN_URL})))", False),  # nested twice
    ("", f"https://redirect.example/?next=({KILN_URL})", False),  # bracketed in a bare URL
    ("", f"(see {KILN_URL})", True),
    ("", f"{KILN_URL}.", True),  # a sentence's full stop ends the URL
    (f"Sign in at {KILN_URL}\n", f"{KILN_URL};v=2", False),  # any URL character goes on
    (f"Sign in at {KILN_URL}\n", f"https://x.example/?to={KILN_URL}", False),  # a redirect
    (f"Sign in at {KILN_URL}\n", f"{KILN_URL}\n  0", False),  # its code wraps on below
    (f"Sign in at {KILN_URL}\n", f"https://x.example/?to=\n  {KILN_URL}", False),  # wrapped
    ("", f"Sign in at:\n  {KILN_URL}", True),  # a row of prose above it is no URL
])
def test_superseded_ask_keeps_its_link_only_on_screen(history, shown, kept):
    """The re-read of an ask the agent wrote past starts at its last message, below the
    link that message still points to: the first read's link stands when it is on screen."""
    ask = "Open the sign-in link and paste the code here?"
    newest = "Still waiting on the code from the link above."
    replies = iter([
        {"tool": "claude", "activity": "waiting", "waiting_on": "user",
         "question": {"prompt": ask}, "links": [{"text": "Sign in", "href": KILN_URL}]},
        {"tool": "claude", "activity": "waiting", "waiting_on": "user",
         "question": {"prompt": newest}},
    ])
    capture = history + _kiln_screen(f"{ask} {shown[:20]}\n  {shown[20:]}", newest)
    result = classify(_pane("claude"), capture, lambda *_: next(replies), reply=newest)
    assert result["question"]["prompt"] == newest
    assert result.get("links") == ([{"text": "Sign in", "href": KILN_URL}] if kept else None)


@pytest.mark.parametrize("junk", [{"href": ["x"]}, {"href": {"x": 1}}])
def test_superseded_ask_keeps_its_link_beside_the_rereads(junk):
    """The re-read's links join the on-screen one above them, in screen order, and a
    malformed link on either read is dropped and costs nothing else."""
    ask = "Open the sign-in link and paste the code here?"
    newest = "Still waiting on the code from the link above; help: https://help.example.com"
    sign_in = {"text": "Sign in", "href": KILN_URL}
    help_link = {"text": "help", "href": "https://help.example.com"}
    replies = iter([
        {"tool": "claude", "activity": "waiting", "waiting_on": "user",
         "question": {"prompt": ask}, "links": [junk, sign_in]},
        {"tool": "claude", "activity": "waiting", "waiting_on": "user",
         "question": {"prompt": newest}, "links": [help_link, junk]},
    ])
    capture = _kiln_screen(f"{ask} {KILN_URL}", newest)
    result = classify(_pane("claude"), capture, lambda *_: next(replies), reply=newest)
    assert result["links"] == [sign_in, help_link]


@pytest.mark.parametrize("links", [3, True, "Sign in"])
def test_superseded_ask_survives_malformed_first_read_links(links):
    """Only the outer reply is validated: a first read's links that are no list are dropped,
    and the re-read still applies."""
    ask = "Open the sign-in link and paste the code here?"
    newest = "Still waiting on the code from the link above."
    replies = iter([
        {"tool": "claude", "activity": "waiting", "waiting_on": "user",
         "question": {"prompt": ask}, "links": links},
        {"tool": "claude", "activity": "waiting", "waiting_on": "user",
         "question": {"prompt": newest}},
    ])
    capture = _kiln_screen(ask, newest)
    result = classify(_pane("claude"), capture, lambda *_: next(replies), reply=newest)
    assert result["question"]["prompt"] == newest
    assert "links" not in result


def test_link_gate_skips_an_unfinished_target_over_blank_rows_quickly():
    """An unclosed "[label](..." over padded blank rows is no sighting, and costs no
    backtracking: a wrap inside a hidden target is onto a row with text."""
    padded = "[Sign in](https://kiln.example.com/x" + "  \n  " * 40 + "\n"
    assert classify_mod._quoted(KILN_URL, padded, url=True) == 0


def test_question_with_hard_wrapped_url_across_border_bar_stays_grounded():
    """A narrow pane (such as Freehand's 50-col bordered turn) hard-wraps URLs and paths
    mid-token across `│` bars. Rejoining the token in question.prompt must stay grounded
    instead of tripping bad_question and parse_ok=False."""
    import time

    screen = (
        f"{VISIBLE_SCREEN}\n"
        " │  Should I push the fixes to PR #42\n"
        " │  (https://github.com/example-org/orchard-plan/p\n"
        " │  ull/42) and publish the preview?\n"
        " │\n"
        " ╰─ ✓ Worked for 4m 12s\n\n"
        "──────────────────────────────────────────────────\n"
        "› \n"
        "──────────────────────────────────────────────────\n"
        "  atlas-pro · high                     32% context\n"
    )
    prompt = ("Should I push the fixes to PR #42 "
              "(https://github.com/example-org/orchard-plan/pull/42) and publish the preview?")
    reply = {"tool": "freehand", "activity": "waiting", "waiting_on": "user",
             "headline": "Asking to push PR #42",
             "question": {"prompt": prompt, "options": ["Yes", "No"], "answer_style": "text"}}
    r = classify(_pane("freehand"), screen, _llm(reply))
    assert r.get("parse_ok", True) is True
    assert r["activity"] == "waiting" and r["waiting_on"] == "user"
    assert r["question"]["prompt"] == prompt
    # Wrapping inside `(https://` or right before `)` grounds cleanly too.
    for broken in (
        screen.replace("(https://", "(ht\n │  tps://"),
        screen.replace("ull/42)", "ull/42\n │  )"),
    ):
        rb = classify(_pane("freehand"), broken, _llm(reply))
        assert rb.get("parse_ok", True) is True and rb["question"]["prompt"] == prompt
    # Hyphen-wrapped words across a border bar match too, while short words cannot split.
    hyphen = " │  Pass --skip-\n │  permissions now?"
    assert classify_mod._occurrences("Pass --skip-permissions now?", hyphen)
    assert not classify_mod._occurrences("yes", "y\nes")
    # A long wrapped URL near-miss fails fast without backtracking.
    rows = "\n".join(f" │  https://example.org/segment-{i}/path" for i in range(40))
    started = time.monotonic()
    assert not classify_mod._occurrences(
        " ".join(f"https://example.org/segment-{i}/path" for i in range(40)) + " extra", rows)
    assert time.monotonic() - started < 1


def test_a_wrapped_shell_prompt_is_not_its_own_answer():
    question = {"prompt": "Read the notes before continuing?", "answer_style": "text"}
    screen = "Read the notes\nbefore continuing? "
    assert classify_mod._answered_prompt(question, f"{screen}\n") is None
    answered = classify_mod._answered_prompt(question, f"{screen}y\nok\n")
    assert f"{screen}y\nok\n"[answered] == f"{screen}y"


def test_omp_question_above_its_footer_is_not_a_title():
    def asks(prompt, rows):
        asked = {"tool": "omp", "activity": "waiting", "waiting_on": "user",
                 "question": {"prompt": prompt}}
        screen = f"Done.\n\n{rows}\n π > ◒ GPT-5.5 > 🌳 tiles"
        return "question" in classify(_pane("bun", "π > omp-play"), screen, lambda *_: dict(asked))
    ask = "Should I publish the release notes now?"
    assert asks(ask, "  Should I publish the release\n  notes now?")
    assert asks("Use this marker?", "  Use this marker? π > means idle.")
    assert not asks(ask, f"          {ask}")


def test_a_long_url_wrapped_across_a_bar_is_one_word():
    """A narrow pane hard-wraps a long URL mid-token, across its frame's bar: inside a long
    token one row break is no word break, while a short word or a blank row still splits."""
    prompt = "Open the draft at https://docs.example.org/meadow/spring-planting.html now?"
    rows = " │  Open the draft at https://docs.example.org/meadow/sp\n │  ring-planting.html now?"
    assert classify_mod._occurrences(prompt, rows)
    assert not classify_mod._occurrences(prompt, rows.replace("\n", "\n │\n"))
    assert not classify_mod._occurrences("yes", "y\nes")


def test_a_links_repeated_address_wrapped_across_rows_is_still_that_link(monkeypatch):
    """Codex's "label (url)" in a narrow pane: the repeated address wraps mid-token onto the
    next row, and still says nothing new, so the question quoted without it is on screen;
    each of its fragments must link where the label does."""
    monkeypatch.setattr(classify_mod, "_host_tool", lambda _pane: "codex")
    screen = _sample("421_codex_linked_question_address_wraps")
    url = "https://example-org.github.io/kettle/docs/brewing-guide/"
    wrong = "https://example-org.github.io/kettle/docs/brew"  # the first fragment's own
    misled = f"[brewing guide]({url}) ([{wrong}]({wrong})[ing-guide/]({url}))"
    for prompt, kept in (("Should I publish the brewing guide?", True),
                         (f"Should I publish the brewing guide ({url})?", True),
                         (f"Should I publish the {misled}?", False)):
        asked = {"tool": "codex", "activity": "waiting", "waiting_on": "user",
                 "question": {"prompt": prompt, "answer_style": "text"}}
        result = classify(_pane("node"), screen, lambda _s, _t, asked=asked: dict(asked))
        assert ("question" in result) is kept, prompt
    rows = screen.replace("\n  [ing", "\n\n  [ing")  # a blank row between: two things
    assert not classify_mod._occurrences("Should I publish the brewing guide?", rows)


def test_input_row_becomes_the_rows_under_it_where_it_is_on_screen():
    """The open terminal rests on the row the model names, so it must be one near the end."""
    screen = "● Done.\n\n────\n│ ❯ draft │\n────\n  ~/src on main\n  ⏵⏵ accept edits on\n"
    for said, want in (("❯ draft", 3), ("│ ❯  draft │", 3), ("❯ other", None), ("", None)):
        r = classify(_pane("claude"), screen, _llm({"tool": "claude", "activity": "idle",
                                                     "input_row": said}))
        assert (r.get("input_below"), "input_row" in r) == (want, want is not None), said
    # Rows are the terminal's: a line separator inside a status row is not one.
    r = classify(_pane("claude"), screen.replace("on main", "on\u2028main"),
                 _llm({"tool": "claude", "activity": "idle", "input_row": "❯ draft"}))
    assert r.get("input_below") == 3
    # A quote the model mangled (half an emoji) is no match, and the card stands.
    r = classify(_pane("claude"), "❯ ?\n" + screen, _llm({"tool": "claude", "activity": "idle",
                                                          "input_row": "❯ \ud83d"}))
    assert r["activity"] == "idle" and "input_below" not in r


def test_a_menu_read_off_the_screen_has_no_input_row():
    screen = "Run the tests?\n❯ 1. Yes\n  2. No\n  3. Tell Claude what to do\n  Esc to cancel\n"
    r = classify(_pane("claude"), screen, _llm({
        "tool": "claude", "activity": "waiting", "waiting_on": "user", "input_row": "❯ 1. Yes",
        "input_below": 2,
        "question": {"prompt": "Run the tests?", "options": ["Yes", "No", "Tell Claude what to do"],
                     "answer_style": "menu"}}))
    assert r.get("question") and "input_below" not in r
    # Nor is the composer an agent left above the shell it exited to.
    left = "────\n❯ draft\n────\n  ⏵⏵ accept edits on\n\ndev@box:~/src$ "
    r = classify(_pane("bash"), left, _llm({"tool": "claude", "activity": "idle",
                                             "input_row": "❯ draft"}))
    assert r["tool"] == "shell" and "input_below" not in r
