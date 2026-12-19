import hashlib
import json
import logging
import threading
import time
from queue import Queue
from socketserver import StreamRequestHandler, TCPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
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
    calls, responses, urls, redirects = [], [], [], []

    def post(url, *, json=None, headers=None, timeout=None, follow_redirects=None):
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        calls.append((
            (parsed.hostname, port, timeout), "POST", parsed.path, json, headers or {},
        ))
        urls.append(url)
        redirects.append(follow_redirects)
        status, data = responses.pop(0)
        content = data if isinstance(data, bytes) else json_dumps(data).encode()
        return httpx.Response(status, content=content)

    json_dumps = json.dumps
    monkeypatch.setattr(llm_compatible.httpx, "post", post)
    return SimpleNamespace(calls=calls, responses=responses, urls=urls, redirects=redirects)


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
    assert headers == {}
    assert http.redirects == [False]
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
    assert headers == {"anthropic-version": "2023-06-01", "x-api-key": key}
    assert http.redirects == [False]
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


@pytest.mark.parametrize(("base", "url", "port"), [
    ("http://[::1]/gateway/v1", "http://[::1]/gateway/v1/chat/completions", 80),
    ("https://[::1]/gateway/v1", "https://[::1]/gateway/v1/chat/completions", 443),
    ("http://[::1]:8080/gateway/v1", "http://[::1]:8080/gateway/v1/chat/completions", 8080),
])
def test_ipv6_endpoint_posts_the_bracketed_url(endpoint, http, monkeypatch, base, url, port):
    monkeypatch.setenv("TMUXRC_LLM_BASE_URL", base)
    http.responses.append((200, _chat('{"activity": "idle"}')))
    assert llm.classify_text("Return JSON", "Planted mint.") == {"activity": "idle"}
    assert http.urls == [url]
    assert http.redirects == [False]
    assert http.calls[0][0][:2] == ("::1", port)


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
    (_chat("429 RESOURCE_EXHAUSTED"), "model returned malformed JSON"),
    (_chat("[]"), "model returned an invalid response"),
    ({"choices": []}, "model returned an invalid response"),
    (_chat(None), "model returned an invalid response"),
])
def test_malformed_content_does_not_pause_other_calls(endpoint, http, data, error):
    http.responses.extend([(200, data), (200, _chat("{}"))])
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert llm.last_error["msg"].startswith(error)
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


def test_http_timeout_closes_the_socket_and_releases_capacity(synthetic_relay, monkeypatch):
    modes, outcomes, requests = synthetic_relay
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(llm, "_slots", slots)
    monkeypatch.setattr(llm, "_TIMEOUT_MS", 300)
    monkeypatch.setattr(llm, "_DEADLINE_S", 5)
    modes.put("stalled")
    assert llm.classify_text("JSON", "Grow mint.") is None
    request, headers, body = requests.get_nowait()
    assert request == b"POST /v1/chat/completions HTTP/1.1\r\n"
    assert headers[b"content-type"].startswith(b"application/json")
    assert headers[b"host"].startswith(b"127.0.0.1:")
    assert json.loads(body) == {
        "model": "example-model",
        "messages": [
            {"role": "system", "content": "JSON"},
            {"role": "user", "content": "Grow mint."},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    assert "timed out" in llm.last_error["msg"]
    assert llm.backing_off()
    assert outcomes.get(timeout=2) == "closed"
    assert slots.acquire(timeout=2)
    slots.release()

    monkeypatch.setitem(llm._backoff, "until", 0.)
    modes.put("delayed")
    assert llm.classify_text("JSON", "Grow thyme.") == {"activity": "idle"}
    assert llm.last_error["msg"] is None


def test_chunked_response_parses(synthetic_relay):
    modes, _, requests = synthetic_relay
    body = json.dumps(_chat('{"activity": "idle"}')).encode()
    modes.put(f"{len(body):X}\r\n".encode() + body + b"\r\n0\r\n\r\n")
    assert llm.classify_text("JSON", "Grow mint.") == {"activity": "idle"}
    request, headers, sent = requests.get_nowait()
    assert request.startswith(b"POST /v1/chat/completions ")
    assert json.loads(sent)["messages"][-1]["content"] == "Grow mint."
    assert headers[b"content-type"].startswith(b"application/json")


def test_a_page_instead_of_an_api_reply_pauses_other_calls(synthetic_relay):
    """A wrong base URL or a proxy login answers 200 with HTML: that is the endpoint, not
    one pane's screen, so every pane would hit it on every tick."""
    modes, _, _ = synthetic_relay
    page = b"<!doctype html><title>Sign in</title>"
    modes.put(f"{len(page):X}\r\n".encode() + page + b"\r\n0\r\n\r\n")
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert llm.last_error["msg"] == (
        "openai classifier returned HTTP 200 with a body that is not JSON")
    assert llm.backing_off()


@pytest.mark.parametrize("key", ["  ", "example-endpoint-key"])
def test_blank_settings_keep_the_vertex_route(monkeypatch, key):
    """Blank settings, or only the key left behind in openai.env, keep Vertex."""
    for name in llm_compatible._ENV:
        monkeypatch.setenv(name, "  ")
    monkeypatch.setenv("TMUXRC_LLM_API_KEY", key)
    assert llm_compatible.classifier_configured() is False
    assert llm_compatible.classifier_endpoint() is None
    seen = []

    def complete(endpoint, *_args, **_kwargs):
        seen.append(endpoint)
        return "{}", (0, 0, 0, 0.)

    monkeypatch.setattr(llm, "_complete", complete)
    monkeypatch.setattr(llm, "_backoff", {"delay": 0., "until": 0., "armed": 0., "reason": ""})
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    assert llm.classify_text("JSON", "Grow mint.") == {}
    assert seen == [None]


def test_messages_strips_a_surrounding_json_fence(endpoint, http, monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_API", "anthropic")
    fenced = '```json\n{"activity": "idle"}\n```'
    http.responses.append((200, {
        "content": [{"type": "text", "text": fenced}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }))
    assert llm.classify_text("Return JSON", "Look at the garden") == {"activity": "idle"}


def test_chat_completions_leaves_a_json_fence_unparsed(endpoint, http):
    http.responses.append((200, _chat('```json\n{"activity": "idle"}\n```')))
    assert llm.classify_text("JSON", "Grow mint.") is None
    assert llm.last_error["msg"].startswith("model returned malformed JSON")
    assert not llm.backing_off()


def test_traces_and_debug_telemetry_keep_the_parse(
    endpoint, http, monkeypatch, caplog, tmp_path,
):
    emitted = []
    monkeypatch.setattr(telemetry, "QSDEBUG", True)
    monkeypatch.setattr(telemetry, "_emit_record", lambda body, attrs: emitted.append(attrs))
    monkeypatch.setattr(llm._metrics, "handlers", [caplog.handler])
    trace = tmp_path / "trace.log"
    monkeypatch.setattr(llm, "_TRACE_LOG", str(trace))
    monkeypatch.setenv("TMUXRC_LLM_API_KEY", "fake-secret-marker")
    http.responses.extend([
        (200, _chat('{"activity": "model-marker"} trailing-marker')),
        (401, b"error-body-marker"),
    ])
    with caplog.at_level(logging.DEBUG):
        assert llm.classify_text(
            "system-marker", "pane-marker", pane_uid="pane-1", pane_label="label-marker",
        ) == {"activity": "model-marker"}
        assert llm.classify_text(
            "system-marker", "pane-marker", pane_uid="pane-1", pane_label="label-marker",
        ) is None
    assert http.calls[0][-1]["Authorization"] == "Bearer fake-secret-marker"
    ok, failed = emitted
    assert ok["input_sha256"] == hashlib.sha256(b"pane-marker").hexdigest()
    assert (ok["provider"], ok["model"], ok["pane_label"], ok["activity"]) == (
        "openai", "example-model", "label-marker", "model-marker",
    )
    assert ok["pane_text"] == "pane-marker"
    assert "model-marker" in ok["output_json"]
    assert failed["pane_label"] == "label-marker"
    assert failed["pane_text"] == "pane-marker"
    assert "output_json" not in failed and "activity" not in failed
    assert "HTTP 401" in failed["error"]
    logged = caplog.text + trace.read_text()
    assert "IN [" in logged and "OUT:" in logged and "ERROR on IN" in logged
    assert "pane-marker" in logged and "model-marker" in logged
    assert "trailing-marker" in logged and "label-marker" in logged
    assert "fake-secret-marker" not in logged + repr(emitted)
    assert "error-body-marker" not in logged + repr(emitted)


def test_parse_record_omits_content_unless_debug(endpoint, http, monkeypatch):
    emitted = []
    monkeypatch.setattr(telemetry, "QSDEBUG", False)
    monkeypatch.setattr(telemetry, "_emit_record", lambda body, attrs: emitted.append(attrs))
    http.responses.append((200, _chat('{"activity": "idle"}')))
    assert llm.classify_text("sys", "pane", pane_label="Garden") == {"activity": "idle"}
    assert emitted[0]["activity"] == "idle"
    assert emitted[0]["pane_label"] == "Garden"
    assert "pane_text" not in emitted[0] and "output_json" not in emitted[0]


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
    assert f"{pane.id}: dropped 1 re-emitted event(s)" in caplog.text
    assert marker in caplog.text
    assert w._tick_pane(pane)["headline"] == "Chose a herb"
    assert len(http.calls) == 2
    assert http.calls[1][3]["messages"][-1]["content"] == "Should we plant mint?"


def test_pane_removal_telemetry_keeps_the_last_label(monkeypatch):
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
        ("tmux-rc pane", {"event": "pane_removed", "pane_uid": "example-server:%1",
                         "pane_label": "Mint conversation", "tool": "garden-tool"}),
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
