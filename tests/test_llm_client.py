"""The shared Vertex client is built once even when parses race for it (issue #525).

No network: google.genai.Client is replaced by a stub that is slow to construct, so
concurrent first calls overlap the way a startup burst of parses does."""

import threading
import time

import pytest
from google import genai

from openbus import llm


def test_concurrent_first_calls_share_one_client(monkeypatch):
    built = []

    class SlowClient:
        def __init__(self, **_):
            time.sleep(0.05)  # the window in which every other thread also misses the cache
            built.append(self)

    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "example-project")
    monkeypatch.setattr(genai, "Client", SlowClient)
    llm._build_client.cache_clear()
    try:
        got = []
        threads = [threading.Thread(target=lambda: got.append(llm._client())) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        llm._build_client.cache_clear()
    assert len(built) == 1, "each extra client is dropped and closed under its caller"
    assert {id(c) for c in got} == {id(built[0])}


def test_project_picks_vertex_else_api_key(monkeypatch, caplog):
    """Vertex whenever GOOGLE_CLOUD_PROJECT is set; otherwise GEMINI_API_KEY (AI Studio), with
    the same timeout. Neither: the error names both, logged as one line with no traceback."""
    monkeypatch.setattr(genai, "Client", lambda **kw: kw)
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cases = [("example-project", {"vertexai": True, "project": "example-project"}),
             (None, {"vertexai": False, "api_key": "k"})]
    try:
        for project, want in cases:
            if project:
                monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", project)
            else:
                monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
            llm._build_client.cache_clear()
            got = llm._build_client()
            assert want.items() <= got.items() and got["http_options"].timeout == llm._TIMEOUT_MS
            assert ("api_key" in got) != got["vertexai"]
            assert llm.provider() == ("vertex" if project else "gemini-api")  # telemetry, hints
        monkeypatch.delenv("GEMINI_API_KEY")
        llm._build_client.cache_clear()
        with pytest.raises(llm.MissingKeyError,
                           match=r"GOOGLE_CLOUD_PROJECT.*GEMINI_API_KEY") as err:
            llm._build_client()
        monkeypatch.setattr(llm, "_backoff", {"delay": 0.0, "until": 0.0, "armed": 0.0,
                                              "reason": ""})  # its own brake, never shared
        llm._handle_llm_error(err.value)
        assert [r.exc_info for r in caplog.records] == [None]
        assert not llm.backing_off()  # the watcher's retry budget settles each card
    finally:
        llm._build_client.cache_clear()
