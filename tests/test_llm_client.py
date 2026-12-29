"""The shared Vertex client is built once even when parses race for it (issue #525).

No network: google.genai.Client is replaced by a stub that is slow to construct, so
concurrent first calls overlap the way a startup burst of parses does."""

import asyncio
import threading
import time
import weakref

import pytest
from google import genai
from starlette.datastructures import State

from openbus import llm, pr_export, server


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


def test_project_picks_vertex_else_api_key(monkeypatch):
    """Vertex whenever GOOGLE_CLOUD_PROJECT is set; otherwise GEMINI_API_KEY (AI Studio), with
    the same timeout. Neither: the error names both."""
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
        with pytest.raises(RuntimeError, match=r"GOOGLE_CLOUD_PROJECT.*GEMINI_API_KEY"):
            llm._build_client()
    finally:
        llm._build_client.cache_clear()


class HalfUpgradedError(ImportError):
    """A class of its own: a plain ImportError takes no weak reference."""


@pytest.mark.parametrize(("no_llm", "compatible", "broken", "want"), [
    ("0", False, False, ["import", "collect", "freeze", "start"]),
    ("0", False, True, ["import", "collect", "freeze", "start"]),  # the first parse says so
    ("1", False, False, ["collect", "freeze", "start"]),  # no model
    ("0", True, False, ["collect", "freeze", "start"]),  # not Google: no library
])
def test_startup_freezes_the_parse_library_before_any_work(monkeypatch, tmp_path, no_llm,
                                                           compatible, broken, want):
    """The library parsing imports is kept for good: imported at startup and frozen with the
    rest before the watcher starts, so no full collection walks it again."""
    seen, errors, collect = [], [], server.gc.collect

    async def nothing(*_args):
        pass

    monkeypatch.setattr(server.app, "state", State())  # what startup leaves on it ends here
    monkeypatch.setenv("TMUXRC_NO_LLM", no_llm)
    monkeypatch.setenv("TMUXRC_HISTORY_DB", str(tmp_path / "history.sqlite3"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))  # never the developer's kept state
    export = pr_export.Export(tmp_path / "pr-export")
    monkeypatch.setattr(pr_export, "shared", lambda: export)  # nor cached for later tests
    for name in ("TMUXRC_MENTIONS_DIR", "TMUXRC_PEERS"):  # never the developer's notes or peers
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server.llm_compatible, "classifier_configured", lambda: compatible)

    def genai_types():
        seen.append("import")
        if broken:
            error = HalfUpgradedError()
            errors.append(weakref.ref(error))
            raise error

    def collected():
        collect()
        seen.append("collect")

    def freeze():
        seen.append("freeze")
        assert [ref() for ref in errors] == [None] * broken  # else kept until restart

    monkeypatch.setattr(server.llm, "genai_types", genai_types)
    # Built by the first request, inside its deadline: never at startup.
    monkeypatch.setattr(server.llm, "_client", lambda: seen.append("client"))
    monkeypatch.setattr(server.gc, "collect", collected)
    monkeypatch.setattr(server.gc, "freeze", freeze)
    monkeypatch.setattr(server.Watcher, "start", lambda _self: seen.append("start"))
    monkeypatch.setattr(server.Watcher, "stop", nothing)
    monkeypatch.setattr(server, "_advertise_scratch", lambda: None)  # never the live tmux
    monkeypatch.setattr(server, "_scratch_dir", None)  # read at import: never the live folder

    async def check():
        async with server.lifespan(server.app):
            pass

    asyncio.run(check())
    assert seen == want
