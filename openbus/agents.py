"""The terminal coding agents tmux-rc knows, read from the file the web app imports
(web/m/agents.js, which says what each key means): one list, with no copy to keep in step."""
import json

from .config import WEB_DIR

AGENTS: dict[str, dict] = json.loads(
    (WEB_DIR / "m/agents.js").read_text(encoding="utf-8")
    .partition("export const AGENTS =")[2].rstrip().removesuffix(";"))
# The executable tmux or /proc names -> the agent it is.
PROCESS_TOOLS = {command: name for name, a in AGENTS.items() for command in a["commands"]}


def added() -> list[str]:
    """The agents the prompt files don't name."""
    return [name for name, a in AGENTS.items() if not a.get("prompted")]


def hint(tool: str | None, *, report: bool) -> str:
    """What a pane's prompt says of the agent its process proves, where the prompt files
    don't know it; `report`: its output has a "tool" field to name it in. Only that agent's
    panes get it, so adding one changes no other's read."""
    if tool not in added():
        return ""
    ask = f" Include {tool} among the allowed tool values and report tool={tool}." if report else ""
    return (f"\nThis pane runs {AGENTS[tool]['label']}.{ask} The model shown on screen is its "
            "backend, not the host agent.\n")
