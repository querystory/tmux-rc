"""The one list of agents (web/m/agents.js): the browser and the daemon read the same entries,
and a new entry reaches the prompts of its own panes alone."""
import json
import shutil
import subprocess

import pytest

from openbus import classify, live, server, tmux
from openbus.agents import AGENTS, PROCESS_TOOLS
from openbus.config import WEB_DIR


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_browser_and_the_daemon_read_the_same_list():
    module = (WEB_DIR / "m/agents.js").as_uri()
    out = subprocess.run(
        ["node", "--input-type=module", "-e",
         f'import {{ AGENTS }} from "{module}"; console.log(JSON.stringify(AGENTS))'],
        capture_output=True, text=True, check=True, timeout=60).stdout
    assert json.loads(out) == AGENTS


def test_every_agent_is_launchable_and_has_its_icon():
    assert [e["icon"] for e in server._DEFAULT_LAUNCHERS] == [*AGENTS, "shell"]
    for name, agent in AGENTS.items():
        assert (WEB_DIR / agent["icon"].lstrip("/")).is_file()
        assert PROCESS_TOOLS[agent["commands"][0]] == name


def _prompts(command: str) -> list[str]:
    """The card's and the bootstrap's prompts for a pane running `command`, then Live's."""
    prompts = []
    pane = tmux.Pane("work", "0", "w", "0", "%0", command, "x", "/x")

    def llm(prompt, _payload):
        prompts.append(prompt)
        return {"tool": "claude", "activity": "idle", "summary": "s"}
    tool = classify.classify(pane, "…", llm)["tool"]
    assert tool == PROCESS_TOOLS.get(command, "claude")  # proven, whatever the model said
    classify.bootstrap(pane, "…", llm)
    return prompts


def test_an_added_agent_changes_only_its_own_panes_prompts(monkeypatch):
    monkeypatch.setattr(live, "_scratch_index", lambda _watcher: "")
    monkeypatch.setattr(live, "_pane_context", lambda _watcher, screens: "")
    for agent in AGENTS.values():  # whatever has been added since, only quill is new here
        monkeypatch.setitem(agent, "prompted", value=True)
    others = [*PROCESS_TOOLS, "bash", "node"]
    before = [_prompts(c) for c in others]
    assert "AI coding agents too" not in live._system_prompt(None)

    monkeypatch.setitem(AGENTS, "quill", {"label": "Quill", "commands": ["quill-cli"]})
    monkeypatch.setitem(PROCESS_TOOLS, "quill-cli", "quill")
    backend = " The model shown on screen is its backend, not the host agent.\n"
    report = " Include quill among the allowed tool values and report tool=quill."
    assert _prompts("quill-cli") == [  # the bootstrap's output has no "tool" to report
        f"{classify.parser_prompt()}\nThis pane runs Quill.{report}{backend}",
        f"{classify.bootstrap_prompt()}\nThis pane runs Quill.{backend}"]
    assert [_prompts(c) for c in others] == before
    assert "AI coding agents too, read as agent panes: quill.\n" in live._system_prompt(None)


def test_grok_is_proven_by_its_own_names_only():
    # Grok's installer also links agent, agent-host and cursor-agent to its one binary, which
    # runs under whichever name started it. Those names are other programs' too (Cursor's CLI is
    # cursor-agent), so only grok and gork prove a pane runs Grok.
    names = ("grok", "gork", "agent", "agent-host", "cursor-agent")
    assert [PROCESS_TOOLS.get(n) for n in names] == ["grok", "grok", None, None, None]
