"""shared.Shared, and /api/state's answer made once for every tab a change wakes."""
import asyncio
import gzip
import json
import threading
from types import SimpleNamespace

from fastapi.testclient import TestClient

from openbus import server
from openbus.shared import Shared


def test_callers_waiting_together_share_a_run_and_never_one_already_started():
    started, release, runs = threading.Event(), threading.Event(), []

    def work():
        runs.append(len(runs))
        answer = runs[-1]
        started.set()
        release.wait(5)
        return answer

    async def main():
        shared = Shared(work)
        first = [asyncio.create_task(shared()) for _ in range(12)]
        await asyncio.to_thread(started.wait, 5)
        late = [asyncio.create_task(shared()) for _ in range(3)]  # its snapshot predates them
        await asyncio.sleep(0)
        first[0].cancel()  # one hanging up leaves the others their answer
        release.set()
        return await asyncio.gather(*first[1:]), await asyncio.gather(*late)

    assert asyncio.run(main()) == ([0] * 11, [1] * 3)


def test_a_failed_run_reaches_its_callers_and_the_next_run_is_fresh():
    answers = iter([ValueError("no"), 7])

    def work():
        if isinstance(a := next(answers), Exception):
            raise a
        return a

    async def main():
        shared = Shared(work)
        failed = await asyncio.gather(shared(), shared(), return_exceptions=True)
        return [type(f) for f in failed], await shared()

    assert asyncio.run(main()) == ([ValueError, ValueError], 7)


def test_state_is_made_off_the_event_loop_and_sent_as_the_client_takes_it(monkeypatch):
    made = []

    def state():
        made.append(threading.current_thread())
        return {"version": 3, "panes": [{"title": "Größe", "agents": {1}}]}

    monkeypatch.setattr(server, "_state", state)
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        note_deck_poll=lambda: None, state_version=lambda: 3), raising=False)
    client = TestClient(server.app, base_url="http://127.0.0.1")
    plain = client.get("/api/state", headers={"accept-encoding": "identity"})
    assert "content-encoding" not in plain.headers
    assert json.loads(plain.content) == plain.json() == {
        "version": 3, "panes": [{"title": "Größe", "agents": [1]}]}
    with client.stream("GET", "/api/state", headers={"accept-encoding": "gzip"}) as r:
        assert r.headers["content-encoding"] == "gzip"
        assert gzip.decompress(b"".join(r.iter_raw())) == plain.content
    assert all(t.name.startswith("asyncio_") for t in made)
