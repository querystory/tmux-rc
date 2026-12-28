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


def _set(path: Path, table: str) -> dict:
    """The settings one file makes, {} for one that can't be read."""
    try:
        data = (tomllib if table else json).loads(path.read_text(encoding="utf-8"))
        data = data.get(table) if table else data
    except (OSError, ValueError, AttributeError):
        return {}
    return data if isinstance(data, dict) else {}


def on(provider: str, config: Path | str) -> bool:
    """Whether this account's agent still animates: a key that its own settings, under the
    machine's, leave on."""
    if provider not in SETTINGS:
        return False
    name, managed, table, off = SETTINGS[provider]
    found = _set(Path(config) / name, table) | _set(managed, table)
    return any(found.get(key) is not value for key, value in off.items())


def turn_off(provider: str, config: Path | str) -> None:
    """Set only those keys in the account's own settings: tomlkit keeps a TOML file's comments
    and order, and a [tui] it already has. A symlinked file is written where it really is,
    whole or not at all; one that doesn't parse is a ValueError and stays as it was."""
    name, _, table, off = SETTINGS[provider]
    path = Path(os.path.realpath(Path(config) / name))
    try:
        text = path.read_bytes().decode() if path.exists() else ""
        data = tomlkit.parse(text) if table else json.loads(text or "{}")
        (data.setdefault(table, {}) if table else data).update(off)
    except (ValueError, AttributeError) as e:
        raise ValueError(f"{path} was left as it is: its settings can't be read ({e})") from e
    text = tomlkit.dumps(data) if table else json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = Path(tempfile.mkdtemp(dir=path.parent)) / path.name
    try:
        tmp.touch(0o600)  # settings can hold keys
        tmp.write_bytes(text.encode())
        if path.exists():
            shutil.copymode(path, tmp)
        tmp.replace(path)
    finally:
        shutil.rmtree(tmp.parent)
