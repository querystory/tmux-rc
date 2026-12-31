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


def test_encoded_matches_stdlib_compact_utf8():
    payload = {
        "version": 42,
        "host": "dev-box",
        "panes": [
            {
                "pane_id": "%1",
                "headline": "Checking tests ✓ ⟪dim⟫ok⟪/dim⟫ 日本語",
                "idle_seconds": 7,
                "tmux_active": True,
                "question": None,
                "prs": [{"number": 12, "ratio": 0.75}],
            }
        ],
    }
    got = server._encoded(payload)
    want = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        default=jsonable_encoder,
    ).encode()
    assert got == want


def test_encoded_handles_fallbacks_and_non_finite_floats():
    payload = {
        "card": _Card(pane_id="%2", path=Path("/tmp/work")),
        "when": dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC),
        "tags": {"alpha"},
        "nan": float("nan"),
        "inf": float("inf"),
        "neg_inf": float("-inf"),
    }
    raw = server._encoded(payload)
    decoded = json.loads(raw)
    assert decoded["card"] == {"pane_id": "%2", "path": "/tmp/work"}
    assert decoded["when"].startswith("2026-12-30T12:00:00")
    assert decoded["tags"] == ["alpha"]
    assert decoded["nan"] is None
    assert decoded["inf"] is None
    assert decoded["neg_inf"] is None


def test_large_json_endpoints_return_valid_gzipped_json(monkeypatch):
    panes = [
        {
            "pane_id": f"%{i}",
            "label": f"proj:{i}",
            "activity": "idle",
            "headline": f"Waiting in project {i} ✓",
            "idle_seconds": i,
            "updated_at": 1735500000.0 + i,
        }
        for i in range(40)
    ]
    watcher = SimpleNamespace(
        states=panes,
        tmux_running=True,
        state_version=lambda: 7,
        is_stale=lambda: False,
        booted=lambda: True,
        note_deck_poll=lambda: None,
        digest=lambda: panes,
    )
    history = SimpleNamespace(query=lambda window, lead=None, now=None: {
        "window": window,
        "points": [{"ts": 1735500000 + i, "active": i % 5} for i in range(60)],
    })
    monkeypatch.setattr(server.app.state, "watcher", watcher, raising=False)
    monkeypatch.setattr(server.app.state, "history", history, raising=False)
    monkeypatch.setattr(server.app.state, "fleet", None, raising=False)
    monkeypatch.setattr(server.app.state, "push", None, raising=False)
    monkeypatch.setattr(server.app.state, "worktrees", None, raising=False)
    monkeypatch.setattr(server.tmux, "prefix_key", lambda: "C-b")
    monkeypatch.setattr(server.stale, "memory", lambda: None)
    monkeypatch.setattr(server.stale, "stopped", list)
    monkeypatch.setattr(server.side_by_side, "stamp", lambda: "")

    client = TestClient(server.app)
    routes = (("/api/state", "panes"), ("/api/digest", "panes"), ("/api/history", "points"))
    for path, key in routes:
        resp = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json"
        assert resp.headers.get("content-encoding") == "gzip"
        assert "no-store" in resp.headers.get("cache-control", "")
        assert len(resp.json()[key]) >= 40
