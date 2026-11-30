import hashlib
import json
import logging
import socket
import ssl
import threading
import time
from contextlib import nullcontext
from http.client import HTTPResponse
from io import BytesIO
from queue import Queue
from socketserver import StreamRequestHandler, TCPServer
from types import SimpleNamespace

import pytest

from openbus import (
    classify,
    live_providers,
    llm,
    llm_compatible,
    scratch_sidecars,
    telemetry,
    watcher,
)
from scripts import digest


@pytest.fixture
def endpoint(monkeypatch):
    for name, value in {
        "TMUXRC_LLM_API": "openai",
        "TMUXRC_LLM_BASE_URL": "http://127.0.0.1:8080/gateway/v1/",
        "TMUXRC_LLM_MODEL": "example-model",
        "GEMINI_API_KEY": "example-google-key",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TMUXRC_LLM_API_KEY", raising=False)
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    monkeypatch.setattr(llm, "_backoff", {"delay": 0., "until": 0., "armed": 0., "reason": ""})
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    monkeypatch.setattr(llm, "_totals", dict.fromkeys(llm._totals, 0))

    def unexpected_google():
        pytest.fail("Explicit classifier configuration reached Google")

    monkeypatch.setattr(llm, "genai_types", unexpected_google)


def _chat(answer, usage=None):
    return {"choices": [{"message": {"content": answer}}], "usage": usage}


@pytest.fixture
def http(monkeypatch):
    calls, responses, reads, raw = [], [], [], []

    class Connection:
        default_port = 80

        def __init__(self, host, port, *, timeout, clock):
            self.address = host, port, timeout

        def request(self, method, target, body, headers):
            raw.append(body)
            calls.append((self.address, method, target, json.loads(body), headers))

        def getresponse(self):
            status, data = responses.pop(0)

            def read(limit):
                reads.append(data)
                body = data if isinstance(data, bytes) else json.dumps(data).encode()
                return body[:limit]

            return nullcontext(SimpleNamespace(status=status, length=None, read=read))

        def close(self):
            pass

    class SecureConnection(Connection):
        default_port = 443

    monkeypatch.setattr(llm_compatible, "_HTTPConnection", Connection)
    monkeypatch.setattr(llm_compatible, "_HTTPSConnection", SecureConnection)
    return SimpleNamespace(calls=calls, responses=responses, reads=reads, raw=raw)


def test_chat_completion_shapes_png_json_and_usage(endpoint, http, monkeypatch):
    monkeypatch.setattr(llm, "_COMPAT_IN_PER_M", 2)
    monkeypatch.setattr(llm, "_COMPAT_OUT_PER_M", 3)
    http.responses.append((200, _chat('{"headline": "Prepared the garden"} trailing', {
        "prompt_tokens": 300,
        "prompt_tokens_details": {"cached_tokens": 100},
        "completion_tokens": 20,
    })))
    assert llm.classify_text("Return JSON", "荷花\n\u001b[0m", image_png=b"png") == {
        "headline": "Prepared the garden",
    }
    address, method, route, body, headers = http.calls[0]
    assert address == ("127.0.0.1", 8080, llm._TIMEOUT_MS / 1000)
    assert (method, route) == ("POST", "/gateway/v1/chat/completions")
    assert headers == {"Content-Type": "application/json"}
    expected = {
        "model": "example-model",
        "messages": [
            {"role": "system", "content": "Return JSON"},
            {"role": "user", "content": [
                {"type": "text", "text": "荷花\n\u001b[0m"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,cG5n"}},
            ]},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    assert body == expected
    assert http.raw == [json.dumps(expected).encode()]
    assert llm.usage_totals()["in_tokens"] == 300
    assert llm.usage_totals()["out_tokens"] == 20
    assert llm.usage_totals()["parser_cost"] == pytest.approx(.00066)


def test_messages_shape_auth_and_usage(endpoint, http, monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_API", "anthropic")
    monkeypatch.setenv("TMUXRC_LLM_BASE_URL", "https://api.example.test/v1")
    key = "example-classifier-key"
    monkeypatch.setenv("TMUXRC_LLM_API_KEY", key)
    http.responses.append((200, {
        "content": [{"type": "thinking", "thinking": "Example"},
                    {"type": "text", "text": '{"activity": "idle"}'}],
        "usage": {"input_tokens": 12, "cache_read_input_tokens": 5,
                  "cache_creation_input_tokens": 3, "output_tokens": 10},
    }))
    assert llm.classify_text("Return JSON", "Look at the garden", image_png=b"png") == {
        "activity": "idle",
    }
    address, method, route, body, headers = http.calls[0]
    assert address[:2] == ("api.example.test", 443)
    assert (method, route) == ("POST", "/v1/messages")
    assert headers == {"Content-Type": "application/json", "anthropic-version": "2023-06-01",
                       "x-api-key": key}
    expected = {
        "model": "example-model",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Look at the garden"},
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "cG5n",
            }},
        ]}],
        "temperature": 0,
        "system": "Return JSON",
        "max_tokens": 8192,
    }
    assert body == expected
    assert http.raw == [json.dumps(expected).encode()]
    assert llm.usage_totals()["in_tokens"] == 20
    assert llm.usage_totals()["out_tokens"] == 10


@pytest.mark.parametrize(("name", "value"), [
    ("TMUXRC_LLM_API", "gemini"),
    ("TMUXRC_LLM_MODEL", ""),
    ("TMUXRC_LLM_BASE_URL", None),
    ("TMUXRC_LLM_BASE_URL", "http://user@api.example.test/v1"),
    ("TMUXRC_LLM_BASE_URL", "https://api.example.test/v1?key=private"),
])
def test_bad_explicit_configuration_has_no_fallback(endpoint, http, monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert "TMUXRC_LLM_" in llm.last_error["msg"]
    assert "private" not in llm.last_error["msg"]
    assert llm.backing_off()
    assert not http.calls


@pytest.mark.parametrize("host", ["api.example.test", "192.0.2.1", "localhost.example.test",
                                  "127.1", "[2001:db8::1]"])
def test_cleartext_external_endpoints_are_refused_before_request(endpoint, http, monkeypatch, host):
    monkeypatch.setenv("TMUXRC_LLM_BASE_URL", f"http://{host}/v1")
    monkeypatch.setenv("TMUXRC_LLM_API_KEY", "fake-secret-marker")
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert llm.last_error["msg"] == "TMUXRC_LLM_BASE_URL requires HTTPS outside loopback"
    assert not http.calls


@pytest.mark.parametrize("host", ["localhost", "LOCALHOST", "127.0.0.2", "[::1]"])
def test_cleartext_loopback_endpoints_are_allowed(endpoint, monkeypatch, host):
    monkeypatch.setenv("TMUXRC_LLM_BASE_URL", f"http://{host}:8080/v1")
    assert llm_compatible.classifier_endpoint().base_url.hostname == host.lower().strip("[]")


@pytest.mark.parametrize(("scheme", "port_suffix", "expected_port", "host_header"), [
    ("http", "", 80, b"[::1]"),
    ("https", "", 443, b"[::1]"),
    ("http", ":8080", 8080, b"[::1]:8080"),
])
def test_ipv6_endpoint_connects_and_sends_the_correct_host(
    endpoint, monkeypatch, scheme, port_suffix, expected_port, host_header,
):
    monkeypatch.setenv("TMUXRC_LLM_BASE_URL", f"{scheme}://[::1]{port_suffix}/gateway/v1")
    body = json.dumps(_chat('{"activity": "idle"}')).encode()
    response = (
        b"HTTP/1.1 200 OK\r\n"
        + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    connections, sent, tls_hosts = [], [], []
    sock = SimpleNamespace(sendall=sent.append, makefile=lambda *_: BytesIO(response),
                           setsockopt=lambda *_: None, close=lambda: None)

    def connect(self, peer, timeout, source_address=None):
        connections.append(peer)
        return sock

    def wrap_socket(self, sock, *, server_hostname):
        tls_hosts.append(server_hostname)
        return sock

    monkeypatch.setattr(llm_compatible._RequestDeadline, "connect", connect)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    assert llm.classify_text("Return JSON", "Planted mint.") == {"activity": "idle"}
    assert connections == [("::1", expected_port)]
    assert tls_hosts == (["::1"] if scheme == "https" else [])
    request = b"".join(sent)
    assert request.startswith(b"POST /gateway/v1/chat/completions HTTP/1.1\r\n")
    assert b"\r\nHost: " + host_header + b"\r\n" in request


@pytest.mark.parametrize("explicit", [True, False])
def test_disabled_guard_precedes_provider_resolution(endpoint, http, monkeypatch, explicit):
    if not explicit:
        for name in llm_compatible._ENV:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TMUXRC_NO_LLM", "1")
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert llm.summarize_events(["Read the planting guide"]) is None
    assert llm.one_sentence("Describe the garden.") is None
    assert not http.calls
    assert llm.usage_totals()["errors"] == 0


@pytest.mark.parametrize(("data", "error"), [
    (b"resource data", "model returned malformed JSON"),
    (_chat("429 RESOURCE_EXHAUSTED"), "model returned malformed JSON"),
    (_chat("[]"), "model returned an invalid response"),
    ({"choices": []}, "model returned an invalid response"),
    (_chat(None), "model returned an invalid response"),
])
def test_malformed_content_does_not_pause_other_calls(endpoint, http, data, error):
    http.responses.extend([(200, data), (200, _chat("{}"))])
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert llm.last_error["msg"] == error
    assert not llm.backing_off()
    assert llm.classify_text("JSON", "Grow thyme.") == {}
    assert llm.last_error["msg"] is None


@pytest.mark.parametrize(("status", "pause"), [(302, True), (400, False), (401, True),
                                               (429, True), (503, True)])
def test_http_status_backoff_and_recovery(endpoint, http, monkeypatch, status, pause):
    http.responses.extend([(status, b"do not read this response"), (200, _chat("{}"))])
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert str(status) in llm.last_error["msg"]
    assert llm.backing_off() is pause
    assert not http.reads
    if pause:
        assert llm.summarize_events(["Read the planting guide"]) is None
        assert len(http.calls) == 1
        monkeypatch.setitem(llm._backoff, "until", 0.)
    assert llm.classify_text("JSON", "Grow thyme.") == {}
    assert llm._backoff["delay"] == 0.
    assert llm.last_error["msg"] is None


@pytest.fixture
def synthetic_relay(endpoint, monkeypatch):
    outcomes = Queue()
    requests = Queue()
    modes = Queue()
    result = json.dumps(_chat('{"activity": "idle"}')).encode()

    class Relay(StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(2)
            mode = modes.get(timeout=1)
            request = self.rfile.readline()
            headers = {}
            while (header := self.rfile.readline()) != b"\r\n":
                name, value = header.split(b":", 1)
                headers[name.lower()] = value.strip()
            requests.put((request, headers, self.rfile.read(int(headers[b"content-length"]))))
            if mode == "delayed":
                time.sleep(.05)
            self.wfile.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n")
            if isinstance(mode, bytes):
                self.wfile.write(b"Transfer-Encoding: chunked\r\n\r\n" + mode)
            elif mode in ("drip", "stalled"):
                self.wfile.write(b"Content-Length: 10000\r\n\r\n")
                self.connection.settimeout(.02 if mode == "drip" else 3)
                for _ in range(150 if mode == "drip" else 1):
                    try:
                        if mode == "drip":
                            self.wfile.write(b" ")
                        if not self.connection.recv(1):
                            outcomes.put("closed")
                            return
                    except TimeoutError:
                        continue
                    except OSError:
                        outcomes.put("closed")
                        return
                outcomes.put("unclosed")
            else:
                self.wfile.write(f"Content-Length: {len(result)}\r\n\r\n".encode() + result)

    with TCPServer(("127.0.0.1", 0), Relay) as server:
        _, port = server.server_address
        monkeypatch.setenv("TMUXRC_LLM_BASE_URL", f"http://127.0.0.1:{port}/v1")
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield modes, outcomes, requests
        finally:
            server.shutdown()
            thread.join(timeout=1)


@pytest.mark.parametrize("mode", ["stalled", "drip"])
def test_body_deadline_closes_socket_and_releases_capacity(synthetic_relay, monkeypatch, mode):
    modes, outcomes, requests = synthetic_relay
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(llm, "_slots", slots)
    monkeypatch.setattr(llm, "_TIMEOUT_MS", 4000)
    monkeypatch.setattr(llm, "_DEADLINE_S", .75)
    modes.put(mode)
    assert llm.classify_text("JSON", "Grow mint.") is None
    request, headers, body = requests.get_nowait()
    assert request == b"POST /v1/chat/completions HTTP/1.1\r\n"
    assert headers == {
        b"host": headers[b"host"],
        b"accept-encoding": b"identity",
        b"content-length": str(len(body)).encode(),
        b"content-type": b"application/json",
    }
    assert headers[b"host"].startswith(b"127.0.0.1:")
    assert body == (
        b'{"model": "example-model", "messages": [{"role": "system", "content": "JSON"}, '
        b'{"role": "user", "content": "Grow mint."}], "temperature": 0, '
        b'"response_format": {"type": "json_object"}}'
    )
    assert llm.last_error["msg"] == "openai request timed out"
    assert llm.backing_off()
    assert outcomes.get(timeout=1.5) == "closed"
    assert slots.acquire(timeout=1.5)
    slots.release()

    monkeypatch.setitem(llm._backoff, "until", 0.)
    monkeypatch.setattr(llm, "_DEADLINE_S", 3)
    modes.put("delayed")
    assert llm.classify_text("JSON", "Grow thyme.") == {"activity": "idle"}
    assert llm.last_error["msg"] is None


@pytest.mark.parametrize("chunk_size", [b"-1\r\n", b"+1\r\n", b"0x1\r\n", b"0_1\r\n",
                                         b" 1\r\n", b"z\r\n", b"1\n", b"\r\n"])
def test_malformed_chunk_size_never_reaches_body_read(synthetic_relay, monkeypatch, chunk_size):
    modes, _, _ = synthetic_relay
    counts = []
    safe_read = HTTPResponse._safe_read

    def record_read(response, count):
        counts.append(count)
        return safe_read(response, count)

    monkeypatch.setattr(HTTPResponse, "_safe_read", record_read)
    modes.put(chunk_size + b"x\r\n0\r\n\r\n")
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert counts == []
    assert llm.last_error["msg"] == "openai classifier connection failed"
    assert llm.backing_off()


def test_valid_chunked_response_preserves_result_and_request_bytes(synthetic_relay):
    modes, _, requests = synthetic_relay
    body = json.dumps(_chat('{"activity": "idle"}')).encode()
    chunks = (body[:12], body[12:])
    modes.put("ok")
    modes.put(
        b"".join(f'{len(chunk):X}\t; part="garden"\r\n'.encode() + chunk + b"\r\n"
                 for chunk in chunks)
        + b"00\r\nX-Example-Trailer: done\r\n\r\n"
    )
    assert llm.classify_text("JSON", "Grow mint.") == {"activity": "idle"}
    assert llm.classify_text("JSON", "Grow mint.") == {"activity": "idle"}
    first, second = requests.get_nowait(), requests.get_nowait()
    assert first == second
    assert tuple(first[1].items()) == tuple(second[1].items())


@pytest.mark.parametrize("declared", [None, 65])
def test_response_size_limit_caps_unframed_reads_and_rejects_large_lengths(monkeypatch, declared):
    monkeypatch.setattr(llm_compatible, "_MAX_RESPONSE_BYTES", 64)
    limits = []

    def read(limit):
        limits.append(limit)
        return b"x" * limit

    response = SimpleNamespace(status=200, length=declared, read=read)
    clock = llm_compatible._RequestDeadline(time.monotonic() + 1)
    with pytest.raises(llm_compatible.InvalidCompletionError):
        llm_compatible._read_response(response, clock)
    assert limits == ([65] if declared is None else [])


def test_stalled_dns_releases_request_capacity(synthetic_relay, monkeypatch):
    modes, _, _ = synthetic_relay
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    getaddrinfo = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        if host == "api.example.test":
            started.set()
            release.wait(8)
            finished.set()
            raise OSError
        return getaddrinfo(host, *args, **kwargs)

    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(llm, "_slots", slots)
    monkeypatch.setattr(llm, "_DEADLINE_S", .75)
    try:
        with monkeypatch.context() as external:
            external.setenv("TMUXRC_LLM_BASE_URL", "https://api.example.test/v1")
            assert llm.classify_text("JSON", "Grow mint.") is None
        assert started.is_set() and not finished.is_set()
        assert slots.acquire(timeout=1.5)
        slots.release()
        monkeypatch.setitem(llm._backoff, "until", 0.)
        monkeypatch.setattr(llm, "_DEADLINE_S", 3)
        modes.put("delayed")
        assert llm.classify_text("JSON", "Grow thyme.") == {"activity": "idle"}
    finally:
        release.set()
        assert finished.wait(1)


def test_debug_records_contain_metadata_only(endpoint, http, monkeypatch, caplog):
    emitted = []
    monkeypatch.setattr(telemetry, "QSDEBUG", True)
    monkeypatch.setattr(telemetry, "_emit_record", lambda body, attrs: emitted.append(attrs))
    for logger in (llm._metrics, llm._trace):
        monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setenv("TMUXRC_LLM_API_KEY", "fake-secret-marker")
    http.responses.extend([
        (200, _chat('{"activity": "model-marker"} trailing-marker')),
        (401, b"error-body-marker"),
    ])
    with caplog.at_level(logging.DEBUG):
        assert llm.classify_text("system-marker", "pane-marker", pane_label="label-marker") == {
            "activity": "model-marker",
        }
        assert llm.classify_text("system-marker", "pane-marker", pane_label="label-marker") is None
    assert http.calls[0][-1]["Authorization"] == "Bearer fake-secret-marker"
    assert emitted[0]["input_sha256"] == hashlib.sha256(b"pane-marker").hexdigest()
    assert (emitted[0]["provider"], emitted[0]["model"]) == ("openai", "example-model")
    assert "HTTP 401" in emitted[1]["error"]
    logs = caplog.text + repr(emitted) + repr(llm.last_error)
    for marker in ("fake-secret-marker", "system-marker", "pane-marker", "model-marker",
                   "trailing-marker", "error-body-marker", "label-marker"):
        assert marker not in logs


def test_watcher_normalizes_cards_and_reuses_unchanged_frame(endpoint, http, monkeypatch, caplog):
    pane = SimpleNamespace(id="%1", label="Garden", title="Garden", display_title="Garden",
                           session="Garden", window_index="0", window_name="Garden",
                           session_active=True, current_command="bash", pid=None, fit="")
    frame = "plant mint\nShould we plant mint?\n"
    monkeypatch.setattr(watcher.tmux, "capture_pane", lambda *a, **kw: frame)
    monkeypatch.setattr(watcher.tmux, "pane_uid", lambda pane: f"example:{pane.id}")
    monkeypatch.setattr(classify, "_replies", {})
    w = watcher.Watcher(target=None)
    w._forced_this_tick = set()
    marker = "Mint seedling moved to the garden."
    http.responses.append((200, _chat(json.dumps({
        "activity": "waiting", "waiting_on": "user", "headline": "Chose a herb",
        "question": {"prompt": "Should we plant mint?", "answer_style": "text"},
        "copyables": [{"label": "Plant", "text": "plant mint"}],
        "events": [{"text": marker}, {"text": marker}],
    }))))
    http.responses.append((200, _chat('{"options": ["Yes, plant mint", "No, hold off"]}')))
    with caplog.at_level(logging.INFO, logger="openbus.watcher"):
        state = w._tick_pane(pane)
    assert state["headline"] == "Chose a herb"
    assert state["question"]["prompt"] == "Should we plant mint?"
    assert state["question"]["options"] == ["Yes, plant mint", "No, hold off"]
    assert state["copyables"] == [{"label": "Plant", "text": "plant mint"}]
    assert [event["text"] for event in state["events"]] == [marker]
    assert [event["text"] for event in w.events_log[pane.id]] == [marker]
    assert f"{pane.id}: dropped 1 re-emitted event(s)" in caplog.messages
    assert marker not in caplog.text
    assert w._tick_pane(pane)["headline"] == "Chose a herb"
    assert len(http.calls) == 2
    assert http.calls[1][3]["messages"][-1]["content"] == "Should we plant mint?"


def test_pane_removal_telemetry_uses_only_identity(monkeypatch):
    emitted = []
    monkeypatch.setattr(telemetry, "QSDEBUG", True)
    monkeypatch.setattr(telemetry, "_emit_record",
                        lambda body, attrs: emitted.append((body, attrs)))
    monkeypatch.setattr(watcher.tmux, "server_uid", lambda: "example-server")
    w = watcher.Watcher(target=None)
    w._pane_event("pane_created", pane_id="%1", label="Garden", tool=None)
    w._state["%1"] = {"label": "Mint conversation", "title": "Garden plan", "tool": "garden-tool"}
    w._forget("%1")
    assert emitted == [
        ("tmux-rc pane", {"event": "pane_created", "pane_uid": "example-server:%1",
                         "pane_label": "Garden"}),
        ("tmux-rc pane", {"event": "pane_removed", "pane_uid": "example-server:%1"}),
    ]
    assert "%1" not in w._state


def test_idle_summary_and_scheduled_digest_share_provider(endpoint, http, monkeypatch):
    http.responses.extend([(200, _chat(" Finished planting.  ")), (200, _chat('{"themes": []}'))])
    w = watcher.Watcher(target=None)
    w._burst["%1"] = {"events": [{"text": "Planted mint.", "ts": 1}]}
    assert w._maybe_summarize("%1", watcher.IDLE_SUMMARY_AFTER)["text"] == "Finished planting."
    calls = []
    monkeypatch.setattr(digest, "load_dotenv", lambda path: calls.append(path.name))
    ask, usage = digest.model()
    assert ask("Return JSON themes.", "Planted mint.") == {"themes": []}
    assert calls == [".env", "openai.env"]
    assert usage()["calls"] == 2
    summary, structured = (call[3] for call in http.calls)
    assert "response_format" not in summary
    assert summary["messages"][0]["role"] == "user"
    assert structured["response_format"] == {"type": "json_object"}


def test_bootstrap_history_uses_classifier(endpoint, http, monkeypatch):
    pane = SimpleNamespace(id="%1", current_command="bash", label="Garden", title="Garden",
                           pid=None)
    monkeypatch.setattr(watcher.tmux, "capture_pane", lambda *a, **kw: "Planted mint.\n")
    monkeypatch.setattr(watcher.tmux, "pane_uid", lambda pane: f"example:{pane.id}")
    http.responses.append((200, _chat(
        '{"name": "Garden", "summary": "Planted mint.", "events": [{"text": "Planted mint."}]}',
    )))
    w = watcher.Watcher(target=None)
    w._maybe_bootstrap([pane])
    assert w._boot[pane.id]["summary"] == "Planted mint."
    assert w.events_log[pane.id][0]["historical"]
    assert len(http.calls) == 1


def test_scratch_preview_uses_plain_text_classifier(endpoint, http, tmp_path):
    folder = tmp_path / "garden"
    folder.mkdir()
    meta, page = folder / "meta.json", folder / "index.html"
    meta.write_text('{"pane": "%1", "created": 5}')
    page.write_text("<h1>Planting guide</h1>")
    http.responses.append((200, _chat("A planting guide for a small garden.")))
    assert scratch_sidecars.describe(meta, page, "Garden", tmp_path) == (
        "A planting guide for a small garden."
    )
    assert json.loads(meta.read_text())["generated"] == ["description"]
    assert "response_format" not in http.calls[0][3]


def test_live_text_provider_hint_uses_legacy_route(endpoint, monkeypatch):
    model = live_providers.LiveModel("Example", "example-gemini", "vertex-chat")
    assert "Vertex" in model.hint
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    assert "AI Studio" in model.hint
