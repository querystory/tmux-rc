"""Detecting and turning off agents' animations (openbus/animations.py)."""
import json
import tomllib

import pytest

from openbus import animations

OFF = {"animations": False, "whimsy": False}


@pytest.fixture(autouse=True)
def managed(tmp_path, monkeypatch):
    """The machine-wide settings, in tmp_path and absent: never this machine's own."""
    paths = {p: tmp_path / f"managed-{p}" for p in animations.SETTINGS}
    monkeypatch.setattr(animations, "SETTINGS", {
        p: (name, paths[p], *rest) for p, (name, _, *rest) in animations.SETTINGS.items()})
    return paths


@pytest.mark.parametrize(("provider", "text", "on"), [
    ("claude", None, True), ("claude", "{}", True), ("claude", "{broken", True),
    ("claude", '{"prefersReducedMotion": false}', True),
    ("claude", '{"prefersReducedMotion": true}', False),
    ("codex", None, True), ("codex", "[tui]\nanimations = false\n", True),
    ("claude", '[["prefersReducedMotion", true]]', True),
    ("codex", "tui = 3\n", True), ("codex", "[tui]\nanimations = false\nwhimsy = false\n", False),
    ("antigravity", None, False)])
def test_on(tmp_path, provider, text, on):
    if text is not None:
        (tmp_path / animations.SETTINGS[provider][0]).write_text(text)
    assert animations.on(provider, tmp_path) is on


def test_machine_wide_settings_count(tmp_path, managed):
    managed["codex"].write_text("[tui]\nanimations = false\nwhimsy = false\n")
    assert not animations.on("codex", tmp_path)
    managed["codex"].write_text("[tui]\nanimations = true\n")
    with pytest.raises(ValueError, match="whole machine"):
        animations.turn_off("codex", tmp_path)
    assert not (tmp_path / "config.toml").exists()


def test_a_setting_saved_meanwhile_is_kept(tmp_path, monkeypatch):
    path, dumps = tmp_path / "settings.json", json.dumps
    path.write_text("{}")

    def slow(*a, **kw):  # the agent saves while the new text is made
        path.write_text('{"theme": "light"}')
        return dumps(*a, **kw)
    monkeypatch.setattr(json, "dumps", slow)
    with pytest.raises(ValueError, match="try again"):
        animations.turn_off("claude", tmp_path)
    assert path.read_text() == '{"theme": "light"}' and list(tmp_path.iterdir()) == [path]


def test_claude_keeps_every_other_key_and_the_link(tmp_path):
    real, link = tmp_path / "shared.json", tmp_path / "account/settings.json"
    before = {"model": "opus", "hooks": {"Stop": []}, "note": "café"}
    real.write_text(json.dumps(before))
    real.chmod(0o640)
    link.parent.mkdir()
    link.symlink_to(real)
    animations.turn_off("claude", link.parent)
    after = json.loads(real.read_text())
    assert after == {**before, "prefersReducedMotion": True} and list(after)[:3] == list(before)
    assert link.is_symlink() and real.stat().st_mode & 0o777 == 0o640
    assert sorted(p.name for p in tmp_path.iterdir()) == ["account", "shared.json"]


@pytest.mark.parametrize("text", [
    "", "# mine\nmodel = 'x' # fast\n\n[z]\na = 1\n",
    "[tui] # look\nanimations = true # hm\nstatus_line = [\n  'a', # first\n]\n\n[z]\na = 1\n",
    "tui.theme = 'q'\n[z]\na = 1\n", "tui = {animations = true}\n",
    "[tui.sub]\na = 1\n[z]\nb = 1\n"])
def test_codex_keeps_comments_order_and_one_tui(tmp_path, text):
    config = tmp_path / "config.toml"
    config.write_text(text)
    animations.turn_off("codex", tmp_path)
    after, want = config.read_text(), tomllib.loads(text)
    assert tomllib.loads(after) == {**want, "tui": {**want.get("tui", {}), **OFF}}
    assert after.count("[tui]") <= 1
    kept = [line for line in text.splitlines() if "animations" not in line]
    assert [line for line in after.splitlines() if line in kept and line] == [k for k in kept if k]
    assert all(c in after for c in ("# look", "# hm", "# first") if c in text)


@pytest.mark.parametrize(("provider", "text"), [
    ("claude", '{"a": 1,}'), ("claude", "[]"), ("codex", "[tui]\n[tui]\n"), ("codex", "tui = 3\n")])
def test_a_file_that_does_not_parse_is_left_alone(tmp_path, provider, text):
    path = tmp_path / animations.SETTINGS[provider][0]
    path.write_text(text)
    with pytest.raises(ValueError, match="left as it is"):
        animations.turn_off(provider, tmp_path)
    assert path.read_text() == text and list(tmp_path.iterdir()) == [path]
