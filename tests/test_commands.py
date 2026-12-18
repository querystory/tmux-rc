"""Both command names (openbus, and tmux-rc from before the rename) start the same daemon."""
import importlib
import tomllib
from pathlib import Path


def test_openbus_and_tmux_rc_name_one_entry_point():
    scripts = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())
    scripts = scripts["project"]["scripts"]
    assert scripts["openbus"] == scripts["tmux-rc"]
    module, func = scripts["openbus"].split(":")
    assert callable(getattr(importlib.import_module(module), func))
