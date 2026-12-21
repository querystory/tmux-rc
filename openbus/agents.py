"""The terminal coding agents tmux-rc knows, read from the file the web app imports
(web/m/agents.js, which says what each key means): one list, with no copy to keep in step."""
import json
import shlex
from pathlib import Path

from .config import WEB_DIR

AGENTS: dict[str, dict] = json.loads(
    (WEB_DIR / "m/agents.js").read_text(encoding="utf-8")
    .partition("export const AGENTS =")[2].rstrip().removesuffix(";"))
# How each install source puts an agent in the user's own home, never as root, and the programs
# it needs. A script is the vendor's own installer, piped to bash as its docs say.
INSTALLERS = {"npm": (("npm", "node"), "npm install -g --prefix ~/.local {}"),
              "uv": (("uv",), "uv tool install {}"),
              "script": (("curl", "bash"), "curl -fsSL {} | bash")}
# The executable tmux or /proc names -> the agent it is.
PROCESS_TOOLS = {command: name for name, a in AGENTS.items() for command in a["commands"]}


def added() -> list[str]:
    """The agents the prompt files don't name."""
    return [name for name, a in AGENTS.items() if not a.get("prompted")]


def hint(tool: str | None, *, report: bool) -> str:
    """What a pane's prompt says of the agent its process proves, where the prompt files
    don't know it; `report`: its output has a "tool" field to name it in, and it gets the
    agent's own notes (agent_<tool>.txt) where the card's prompt leaves out an agent the others
    name. Only that agent's panes get it, so adding one changes no other's read."""
    notes = Path(__file__).with_name(f"agent_{tool}.txt")
    notes = notes.read_text(encoding="utf-8") if report and notes.exists() else ""
    if tool not in added() and not notes:
        return ""
    ask = f" Include {tool} among the allowed tool values and report tool={tool}." if report else ""
    return (f"\nThis pane runs {AGENTS[tool]['label']}.{ask} The model shown on screen is its "
            f"backend, not the host agent.\n{notes}")


def install(name: str) -> tuple[str, tuple[str, ...], str] | None:
    """(source, the programs it needs, the command line) that installs agent `name`, built
    from the registry alone; None for an agent with no install field."""
    if not (spec := AGENTS.get(name, {}).get("install")):
        return None
    [(source, target)] = spec.items()
    tool, line = INSTALLERS[source]
    return source, tool, line.format(shlex.quote(target))
