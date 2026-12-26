"""Interactive CDN-backed docs require opt-in; the JSON schema stays available."""

import json
import os
import subprocess
import sys

import pytest

from openbus.config import env_flag


@pytest.mark.parametrize(("setting", "enabled"), [
    (None, False), ("0", False), ("false", False), ("", False),
    ("1", True), ("true", True), (" YES ", True), ("on", True),
])
def test_api_docs_flag_parses(monkeypatch, setting, enabled):
    monkeypatch.delenv("TMUXRC_API_DOCS", raising=False)
    if setting is not None:
        monkeypatch.setenv("TMUXRC_API_DOCS", setting)
    assert env_flag("TMUXRC_API_DOCS") is enabled


@pytest.mark.parametrize("enabled", [False, True])
def test_api_docs_opt_in(enabled):
    # Server config is read at import; a child keeps each case independent of the
    # suite's shared app without starting the daemon or calling external services.
    # An explicit value keeps any checkout .env out; an opt-out word, not just empty.
    env = {**os.environ, "TMUXRC_API_DOCS": " On " if enabled else "false"}
    probe = """
import json
from fastapi.testclient import TestClient
from openbus.server import app
c = TestClient(app)
print(json.dumps([c.get(path).status_code for path in (
    '/apidocs', '/apiredoc', '/docs/oauth2-redirect', '/openapi.json')]))
"""
    run = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True,
                         text=True, check=True, timeout=30)
    docs = 200 if enabled else 404
    assert json.loads(run.stdout) == [docs, docs, docs, 200]
