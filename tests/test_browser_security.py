"""In-memory admission checks: no network, browser, provider or real terminal."""

import asyncio
import os
import subprocess
import sys

import pytest

from openbus.browser_security import BrowserOriginMiddleware


def request(monkeypatch, headers=(), *, kind="http", method="POST", configured="",
            server=None, bind="127.0.0.1"):
    monkeypatch.setenv("TMUXRC_ALLOWED_ORIGINS", configured)
    monkeypatch.setenv("TMUXRC_HOST", bind)
    monkeypatch.setenv("TMUXRC_PORT", "18030")
    calls, sent = [], []

    async def app(scope, receive, send):
        calls.append("dispatched")

    async def receive():
        raise AssertionError("Admission must not consume request bodies")

    async def send(message):
        sent.append(message)

    scope = {"type": kind, "method": method,
             "headers": [(key.encode(), value.encode()) for key, value in headers],
             "server": server}
    asyncio.run(BrowserOriginMiddleware(app)(scope, receive, send))
    return calls, sent


@pytest.mark.parametrize("kind", ["http", "websocket"])
@pytest.mark.parametrize("origin", ["https://other.example.com", "null", "",
    "http://localhost:18031", "https://localhost:18030", "http://localhost:18030/path",
    "http://localhost:18030?", "http://localhost:18030#", "http://localhost:bad",
    "http://user@localhost:18030", "http://localhost:0", " http://localhost:18030"])
def test_foreign_or_malformed_origins_never_dispatch(monkeypatch, kind, origin):
    calls, sent = request(monkeypatch, [("origin", origin)], kind=kind)
    assert not calls
    assert sent[0].get("status") == 403 if kind == "http" else sent[0]["code"] == 1008


@pytest.mark.parametrize("kind", ["http", "websocket"])
@pytest.mark.parametrize("origin", ["http://localhost:18030", "http://127.0.0.1:18030",
    "http://[::1]:18030", "https://console.example.com", "https://console.example.com:443"])
def test_local_and_configured_origins_dispatch(monkeypatch, kind, origin):
    calls, sent = request(monkeypatch, [("origin", origin)], kind=kind,
                          configured="https://console.example.com")
    assert calls == ["dispatched"] and not sent


@pytest.mark.parametrize("kind", ["http", "websocket"])
@pytest.mark.parametrize(("arrival", "host"), [("192.0.2.10", "192.0.2.10:18030"),
    ("2001:db8::5", "[2001:db8::5]:18030"), ("::ffff:192.0.2.10", "192.0.2.10:18030"),
    ("192.0.2.10", "[::ffff:c000:20a]:18030")])
def test_the_arrival_ip_origin_dispatches(monkeypatch, kind, arrival, host):
    calls, _ = request(monkeypatch, [("origin", f"http://{host}"), ("host", host)], kind=kind,
                       server=(arrival, 18030), bind="0.0.0.0")
    assert calls == ["dispatched"]


@pytest.mark.parametrize(("bind", "origin", "host"), [
    ("0.0.0.0", "http://192.0.2.11:18030", "192.0.2.11:18030"),     # another IP
    ("0.0.0.0", "http://192.0.2.10:8080", "192.0.2.10:8080"),       # another port
    ("0.0.0.0", "https://192.0.2.10:18030", "192.0.2.10:18030"),
    ("0.0.0.0", "http://lan.example.com:18030", "lan.example.com:18030"),
    ("0.0.0.0", "http://192.0.2.10:18030", "console.example.com"),  # a proxy's public name
    ("192.0.2.10", "http://192.0.2.10:18030", "192.0.2.10:18030"),  # a proxy rewrote Host
])
def test_other_ips_ports_hosts_and_hostnames_are_refused(monkeypatch, bind, origin, host):
    headers = [("origin", origin), ("host", host)]
    assert not request(monkeypatch, headers, server=("192.0.2.10", 18030), bind=bind)[0]


def test_duplicate_origins_are_refused(monkeypatch):
    calls, sent = request(monkeypatch, [("origin", "http://localhost:18030")] * 2)
    assert not calls and sent[0]["status"] == 403


@pytest.mark.parametrize("kind", ["http", "websocket"])
def test_headerless_cli_still_works(monkeypatch, kind):
    assert request(monkeypatch, kind=kind)[0] == ["dispatched"]


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_browser_metadata_without_origin_fails_closed(monkeypatch, site):
    calls, sent = request(monkeypatch, [("sec-fetch-site", site)])
    assert not calls and sent[0]["status"] == 403


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
def test_read_requests_are_unchanged(monkeypatch, method):
    assert request(monkeypatch, [("origin", "null")], method=method)[0] == ["dispatched"]


def test_broken_origin_configuration_fails_closed(monkeypatch):
    with pytest.raises(ValueError, match="origin"):
        request(monkeypatch, configured="https://console.example.com/path")


def test_server_installs_browser_policy():
    from openbus import server

    assert any(m.cls is BrowserOriginMiddleware for m in server.app.user_middleware)


def test_demo_browser_origin_uses_its_selected_port():
    probe = """
import runpy, sys, uvicorn
from openbus.browser_security import BrowserOriginMiddleware
sys.argv = ['demo_server', '19234']
def run(app, **kw):
    print(('http', '127.0.0.1', kw['port']) in BrowserOriginMiddleware(app).origins)
uvicorn.run = run
runpy.run_module('scripts.demo_server', run_name='__main__')
"""
    result = subprocess.run([sys.executable, "-c", probe], env=os.environ,
                            capture_output=True, text=True, check=True, timeout=30)
    assert result.stdout.strip() == "True"
