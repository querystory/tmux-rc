"""The one list of agents (web/m/agents.js): the browser and the daemon read the same entries,
and a new entry reaches the prompts of its own panes alone."""
import json

from openbus import classify, live, server, tmux
from openbus.agents import AGENTS, PROCESS_TOOLS
from openbus.config import WEB_DIR
from tests.helpers import node


def test_the_browser_and_the_daemon_read_the_same_list():
    module = (WEB_DIR / "m/agents.js").as_uri()
    out = node("--input-type=module", "-e",
               f'import {{ AGENTS }} from "{module}"; console.log(JSON.stringify(AGENTS))')
    assert json.loads(out) == AGENTS


def test_every_agent_is_launchable_and_has_its_icon():
    assert [e["icon"] for e in server._DEFAULT_LAUNCHERS] == [*AGENTS, "shell"]
    for name, agent in AGENTS.items():
        assert (WEB_DIR / agent["icon"].lstrip("/")).is_file()
        assert PROCESS_TOOLS[agent["commands"][0]] == name


def _prompts(command: str) -> list[tuple[str, str]]:
    """The card's and the bootstrap's (prompt, payload) for a pane running `command`."""
    prompts = []
    pane = tmux.Pane("work", "0", "w", "0", "%0", command, "x", "/x")

    def llm(prompt, payload):
        prompts.append((prompt, payload))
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
    (card, card_payload), (boot, _) = _prompts("quill-cli")
    assert card == classify.parser_prompt()  # the card's hint rides its payload: one cached prompt
    assert card_payload.endswith(f"\n\nThis pane runs Quill.{report}{backend.rstrip()}")
    # the bootstrap's output has no "tool" to report
    assert boot == f"{classify.bootstrap_prompt()}\nThis pane runs Quill.{backend}"
    assert [_prompts(c) for c in others] == before
    assert "AI coding agents too, read as agent panes: quill.\n" in live._system_prompt(None)
