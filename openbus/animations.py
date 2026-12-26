"""Agents' decorative animations, per account dir: whether they are on, and turning them off.

A pane that moves with nothing happening is read again by the parser, which costs tokens
(docs/agent-setup.md). Each agent has settings that stop it; they are written only when the
user asks, and nothing else in the file changes.
"""
import json
import os
import shutil
import tempfile
import tomllib
from pathlib import Path

import tomlkit

# provider -> its settings file in an account dir, the machine-wide one an administrator may
# set over it, the table the keys sit in ("" is the top level), and the keys' "off" values.
SETTINGS = {
    "claude": ("settings.json", Path("/etc/claude-code/managed-settings.json"), "",
               {"prefersReducedMotion": True}),
    "codex": ("config.toml", Path("/etc/codex/managed_config.toml"), "tui",
              {"animations": False, "whimsy": False}),
}


def on(provider: str, config: Path | str) -> bool:
    """Whether this account's agent still animates: a key neither its own settings nor the
    machine's turn off. A file that can't be read turns nothing off, as the agent sees it."""
    if provider not in SETTINGS:
        return False
    name, managed, table, off = SETTINGS[provider]
    found = {}
    for path in (Path(config) / name, managed):
        try:
            data = (tomllib if table else json).loads(path.read_text())
            found |= data.get(table, {}) if table else data
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return any(found.get(key) is not value for key, value in off.items())


def turn_off(provider: str, config: Path | str) -> None:
    """Set only those keys in the account's own settings: tomlkit keeps a TOML file's comments
    and order, and a [tui] it already has. A symlinked file is written where it really is,
    whole or not at all; one that doesn't parse is a ValueError and stays as it was."""
    name, managed, table, off = SETTINGS[provider]
    path = Path(os.path.realpath(Path(config) / name))
    try:
        text = path.read_bytes().decode() if path.exists() else ""
        data = tomlkit.parse(text) if table else json.loads(text or "{}")
        (data.setdefault(table, {}) if table else data).update(off)
    except (ValueError, AttributeError) as e:
        raise ValueError(f"{path} was left as it is: its settings can't be read ({e})") from e
    text = tomlkit.dumps(data) if table else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode())
        if path.exists():
            shutil.copymode(path, tmp)
        Path(tmp).replace(path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    if on(provider, config):
        raise ValueError(f"{managed} keeps them on for this whole machine")
