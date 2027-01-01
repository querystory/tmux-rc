"""Fast JSON encoding for large API responses (/api/state, /api/digest, /api/history)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient

from openbus import server


@dataclasses.dataclass
class _Card:
    pane_id: str
    path: Path


def test_encoded_matches_stdlib_and_handles_edge_types():
    plain = {
        "version": 42,
        "panes": [{
            "pane_id": "%1",
            "headline": "Checking tests ✓ ⟪dim⟫ok⟪/dim⟫ 日本語",
            "idle_seconds": 7,
            "tmux_active": True,
            "question": None,
        }],
    }
    want = json.dumps(
        plain, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        default=jsonable_encoder,
    ).encode()
    assert server._encoded(plain) == want

    edge = json.loads(server._encoded({
        "card": _Card(pane_id="%2", path=Path("/tmp/work")),
        "when": dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC),
        "tags": {"alpha"},
        "floats": [float("nan"), float("inf"), float("-inf")],
    }))
    assert edge["card"] == {"pane_id": "%2", "path": "/tmp/work"}
    assert edge["when"].startswith("2026-12-30T12:00:00")
    assert edge["tags"] == ["alpha"]
    assert edge["floats"] == [None, None, None]


def test_large_routes_use_shared_encoder_and_preserve_headers(monkeypatch):
    # A non-finite float in each payload proves the route encoded through _encoded
    # (FastAPI's default dict serialization rejects NaN with allow_nan=False).
    panes = [{"pane_id": f"%{i}", "label": f"proj:{i}", "headline": "x" * 20, "score": float("nan")}
             for i in range(30)]
    watcher = SimpleNamespace(
        states=panes, tmux_running=True, state_version=lambda: 7,
        is_stale=lambda: False, booted=lambda: True, note_deck_poll=lambda: None,
        digest=lambda: panes,
    )
    history = SimpleNamespace(chart=lambda window, **_kw: b'{"gap":null}')  # encoded off the loop
    monkeypatch.setattr(server.app.state, "watcher", watcher, raising=False)
    monkeypatch.setattr(server.app.state, "history", history, raising=False)
    for attr in ("fleet", "push", "worktrees"):
        monkeypatch.setattr(server.app.state, attr, None, raising=False)
    monkeypatch.setattr(server.tmux, "prefix_key", lambda: "C-b")

    calls = 0
    real = server._encoded

    def spy(data):
        nonlocal calls
        calls += 1
        return real(data)

    monkeypatch.setattr(server, "_encoded", spy)

    client = TestClient(server.app)
    state = client.get("/api/state", headers={"Accept-Encoding": "gzip"})
    assert state.status_code == 200
    assert state.headers["content-type"] == "application/json"
    assert state.headers.get("content-encoding") == "gzip"
    assert "no-store" in state.headers.get("cache-control", "")
    assert state.json()["panes"][0]["score"] is None

    digest = client.get("/api/digest")
    assert digest.status_code == 200
    assert digest.json()["panes"][0]["score"] is None

    hist = client.get("/api/history")
    assert hist.status_code == 200
    assert hist.json()["gap"] is None

    assert calls == 2  # /api/history's chart arrives encoded
