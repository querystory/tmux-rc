"""Exercise the shipped worklet callback without a microphone or provider connection."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("rate", [16000, 48000])
def test_muted_live_audio_keeps_clock_without_leaking_late_samples(rate):
    script = r"""
(async () => {
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { downsampler } = await import(process.argv[2]);
const rate = Number(process.argv[3]), scale = rate / 16000;
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("    let pending = new Float32Array(0), resample");
const end = source.indexOf("    source.connect(tap);", start);
assert.ok(start >= 0 && end > start, "capture callback moved; update the extraction");
const sent = [];
const current = { muted: false, listening: true, frameMs: 40,
  ws: {readyState: 1, bufferedAmount: 0, send: (wire) => sent.push(JSON.parse(wire))} };
const tap = {port: {}};
vm.runInNewContext(source.slice(start, end), {
  current, run: current, tap, rate, CAPTURE_RATE: 16000, downsampler, bargeIn: () => null,
  tellMarks: () => {}, late: () => 0, HOLD_MAX_S: 2, ECHO_TAIL_S: 0.15,
  MIN_FRAME_SAMPLES: 4096, MAX_SOCKET_BACKLOG: 65536, CHAR_CHUNK: 0x8000,
  WebSocket: {OPEN: 1}, btoa: (s) => Buffer.from(s, "binary").toString("base64"),
});
const frame = new Float32Array(320 * scale).fill(0.75);
// A whole voiced frame goes out first, so the downsampler holds speech in its history.
tap.port.onmessage({data: new Float32Array(640 * scale).fill(0.75)});
assert.equal(sent.length, 1);
sent.length = 0;
// Half a voiced frame is already buffered when the user mutes.
tap.port.onmessage({data: frame});
assert.equal(sent.length, 0);
current.muted = true;
current.clearPending();
// Queued nonzero worklet samples arrive AFTER mute. They must become silence,
// with the same duration, rather than leak speech or stop the Live clock.
tap.port.onmessage({data: frame});
assert.equal(sent.length, 0);
tap.port.onmessage({data: frame});
assert.equal(sent.length, 1);
const pcm = Buffer.from(sent[0].data, "base64");
// 40 ms of 16 kHz PCM, less the downsampler's ~1 ms start-up lag at a device rate.
assert.ok(pcm.length > 600 * 2 && pcm.length <= 640 * 2, pcm.length);
assert.ok(pcm.every((byte) => byte === 0));
current.muted = false;
tap.port.onmessage({data: new Float32Array(640 * scale).fill(0.5)});
assert.ok(Buffer.from(sent[1].data, "base64").some((byte) => byte !== 0));
// Gemini's legacy framing deliberately sends nothing while muted.
current.muted = true;
current.frameMs = null;
current.clearPending();
tap.port.onmessage({data: new Float32Array(4096).fill(0.75)});
assert.equal(sent.length, 2);
// Audio dropped for socket backlog is counted and told to the server on the next frame.
current.muted = false; current.frameMs = 40;
current.ws.bufferedAmount = 1e6;
tap.port.onmessage({data: new Float32Array(320 * scale)});
current.ws.bufferedAmount = 0;
tap.port.onmessage({data: new Float32Array(640 * scale)});
assert.equal(sent.length, 3);
assert.equal(sent[2].lost_ms, 20);
assert.equal(sent[1].lost_ms, 0);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    web = Path(__file__).resolve().parents[1] / "web"
    result = subprocess.run(["node", "-e", script, str(web / "m/live.js"),
                             (web / "m/resample.js").as_uri(), str(rate)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def _run_live(body: str, version: dict | None = None) -> None:
    """Run `body` against web/m/live.js (and the modules it imports) in a stubbed DOM with
    fake audio, microphone, wake lock and sockets; see _HARNESS. `version` is what
    /api/version answers; None is offline."""
    web = Path(__file__).resolve().parents[1] / "web"
    args = [str(web / p) for p in ("m/live.js", "live-close.js", "live-chat.js", "m/composer.js",
                                 "chat-starters.js", "m/resample.js", "m/bargein.js")]
    markdown, model = (json.dumps((web / p).as_uri())
                       for p in ("chat-markdown.js", "m/pane-model.js"))
    script = ("globalThis.requestAnimationFrame = fn => fn();\n"
              "(async () => {\n"
              "const { appendChatMarkdown, renderChatText } = await import(" + markdown + ");\n"
              "const { since, paneName, sessionOf } = await import(" + model + ");\n"
              + _HARNESS + body + "\n})().catch(e => { console.error(e); process.exitCode = 1; });")
    result = subprocess.run(["node", "-e", script, *args],
                            capture_output=True, text=True, timeout=30,
                            env={**os.environ, "LIVE_VERSION": json.dumps(version)})
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_chat_starters_follow_connection_and_conversation_lifecycle():
    _run_live(r"""
(async () => {
  const $ = (id) => document.getElementById(id);
  await live.refresh();
  assert.equal($('chat-starters').hidden, true); // not a voice menu
  $('chat').onclick(); await flush();
  const starters = $('chat-starters'), socket = sockets[0];
  assert.equal(starters.hidden, false);
  assert.ok(starters.children.every(b => b.disabled));
  socket.onmessage({data: JSON.stringify({type:'status', status:'listening'})});
  assert.ok(starters.children.every(b => !b.disabled));
  socket.onmessage({data: JSON.stringify({type:'status', status:'reconnecting'})});
  assert.ok(starters.children.every(b => b.disabled));
  starters.children[0].onclick(); // even a stale/programmatic click sends nothing
  assert.equal(socket.sent.length, 0);
  socket.onmessage({data: JSON.stringify({type:'status', status:'listening'})});
  const segments = sandbox.Composer.prototype.segments;
  sandbox.Composer.prototype.segments = () => [{file:{}}];
  let rejectImage;
  sandbox.createImageBitmap = () => new Promise((resolve, reject) => { rejectImage = reject; });
  const processing = $('voice-compose').onsubmit({preventDefault() {}});
  await flush();
  assert.ok(starters.children.every(b => b.disabled));
  starters.children[0].onclick();
  assert.equal(socket.sent.length, 0); // no second turn during image preparation
  rejectImage(Error('unreadable image')); await processing;
  assert.ok(starters.children.every(b => !b.disabled)); // failure restores the choices
  sandbox.Composer.prototype.segments = segments;
  $('chat-input').textContent = 'Keep this draft';
  starters.children[0].onclick();
  assert.equal(socket.sent.length, 1);
  assert.equal(JSON.parse(socket.sent[0]).action, 'text');
  assert.match(JSON.parse(socket.sent[0]).text, /attention/);
  assert.equal(starters.hidden, true);
  assert.ok(starters.children.every(b => b.disabled));
  starters.children[0].onclick();
  assert.equal(socket.sent.length, 1); // no double send after the accepted tap
  assert.equal($('chat-input').textContent, 'Keep this draft');
  $('voice-close').onclick(); $('chat').onclick(); await flush();
  assert.equal(starters.hidden, true); // restoring is not a new conversation
  $('voice-end').onclick(); $('chat').onclick(); await flush();
  assert.equal(starters.hidden, false); // new conversation, including a model switch
  $('voice-end').onclick();
  assert.equal(sockets.length, 2); // ended: the next turn starts a new chat, so the choices stay
  starters.children[0].onclick(); // New session's Chat tab shows them before any chat exists
  assert.equal(sockets.length, 3); assert.equal(starters.hidden, true);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True,
      "live_models": [{"label": "Sonnet", "text": True}]})


_HARNESS = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const thumbs = []; // every image put ahead of a transcript row's text
const element = () => {
  const classes = new Set();
  const node = Object.assign(new EventTarget(), {
    classList: {add: (c) => classes.add(c), remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on = !classes.has(c)) => on ? classes.add(c) : classes.delete(c)},
    setAttribute() {}, insertAdjacentHTML() {}, remove() {},
    querySelector: (s) => node.children.find((c) => s === `.${c.className}`), // children only
    querySelectorAll: () => node.children, // children only, of any kind
    showModal() {node.open = node.modal = true;}, show() {node.open = true; node.modal = false;},
    focus() {}, scrollIntoView() {node.scrolled = (node.scrolled || 0) + 1;},
    close() {node.open = false; node.dispatchEvent(new Event('close'));},
    before(...nodes) {thumbs.push(...nodes.map((image) => image.src));},
    remove() {
      node.parent?.children.splice(node.parent.children.indexOf(node), 1); node.parent = null;
    },
    insertBefore(child, ref) {
      child.remove(); child.parent = node;
      node.children.splice(ref ? node.children.indexOf(ref) : node.children.length, 0, child);
    },
    replaceChildren(...children) {
      [...node.children].forEach((c) => c.remove()); node.append(...children);
    },
    append(...children) {children.forEach((child) => node.insertBefore(child, null));},
    appendChild(child) {node.append(child); return child;},
    value: '', textContent: '', dataset: {}, children: []});
  Object.defineProperty(node, 'isConnected', {get: () => !!node.parent});
  Object.defineProperty(node, 'previousElementSibling',
    {get: () => node.parent?.children[node.parent.children.indexOf(node) - 1]});
  Object.defineProperty(node, 'firstChild', {get: () => node.children[0]});
  Object.defineProperty(node, 'lastChild', {get: () => node.children.at(-1)});
  Object.defineProperty(node, 'lastElementChild', {get: () => node.children.at(-1)});
  return node;
};
const document = new EventTarget();
document.createElement = element;
document.body = element();
document.getElementById = (id) => {
  if (!elements.has(id)) elements.set(id, element());
  return elements.get(id);
};
const window = new EventTarget();
const audioSession = Object.assign(new EventTarget(), {type: 'auto', state: 'active'});
const contexts = [], streams = [], sockets = [], outputs = [], locks = [], timers = new Set();
const worklets = [], missing = new Set();  // worklet modules the server has no file for
let initialResumePending = false, initialPlayPending = false;
class Context {
  constructor() {
    this.state = 'suspended'; this.calls = 0; this.sampleRate = 16000;
    this.pending = initialResumePending;
    this.audioWorklet = {addModule: async (url) => { if (missing.has(url)) throw new Error(url); }};
    contexts.push(this);
  }
  async resume() {
    this.calls++;
    if (this.pending) return new Promise(() => {});
    if (this.denied) throw Error('background denied');
    this.state = 'running'; this.onstatechange?.();
  }
  async close() { this.state = 'closed'; }
  createMediaStreamDestination() {
    this.destinationTrack = {stopped: false, stop() {this.stopped = true;}};
    return (this.output = {stream: {getTracks: () => [this.destinationTrack]}, disconnect() {}});
  }
  createMediaStreamSource() { return {connect() {}, disconnect() {}}; }
  createGain() {
    const gain = {gain: {value: 1}, connect(to) {this.to = to;}, disconnect() {}};
    (this.gains ||= []).push(gain); return gain;
  }
  // Playback: each source started, with its time (as startedAt too), length and first sample.
  currentTime = 0; played = [];
  createBuffer(_, length, rate) {
    if (length === 1601) throw Error('a chunk the platform rejects');  // a test's bad chunk
    const samples = new Float32Array(length);
    return {duration: length / rate, getChannelData: () => samples};
  }
  createBufferSource() {
    const source = {connect(to) {source.to = to;}, stop: () => {source.stopped = true;},
      start: (at) =>
      this.played.push(Object.assign(source,
        {startedAt: at, at, level: source.buffer.getChannelData(0)[0]}))};
    (this.sources ||= []).push(source); return source;
  }
}
class Socket {
  static OPEN = 1; static CLOSED = 3;
  constructor(url) {
    this.url = url; this.readyState = 1; this.sent = []; this.viewing = []; sockets.push(this);
  }
  // Whether the chat is in view (live._nudge) is kept apart from the turns and answers.
  send(data) {
    const { action, on } = JSON.parse(data);
    if (action === 'viewing') this.viewing.push(on); else this.sent.push(data);
  }
  close() { this.readyState = 3; }
}
let initiallyEnded = false;
const navigator = {audioSession, serviceWorker: new EventTarget(), wakeLock: {request: async () => {
  const lock = {released: false, async release() {this.released = true;}};
  locks.push(lock); return lock;
}}, mediaDevices: {getUserMedia: async () => {
  const track = {readyState: initiallyEnded ? 'ended' : 'live', muted: false,
    enabled: true, stopped: false, stop() {this.stopped = true;}};
  const stream = {getTracks: () => [track], getAudioTracks: () => [track]};
  streams.push(stream); return stream;
}}};
// Cache Storage, where sw.js records a notification tap: by cache name and key.
const tapped = new Map();
let midRead = null; // a worker write landing between a match() and its json()
const caches = {open: async (name) => ({
  match: async (key) => {
    const entry = tapped.get(`${name} ${key}`);
    const json = async () => { const write = midRead; midRead = null; write?.(); return entry; };
    return entry === undefined ? undefined : {json};
  },
  put: async (key, response) => tapped.set(`${name} ${key}`, await response.text())})};
// Whether the recorded tap is still unspent (live.js marks each one it acted on).
const unspent = () =>
  +!tapped.has(`chat-tap /__spent-tap/${tapped.get('chat-tap /__tapped-chat')?.at}`);
const sandbox = {document, window, navigator, caches, Response, AudioContext: Context, atob,
  WebSocket: Socket, appendChatMarkdown, renderChatText, since, paneName, sessionOf,
  AudioWorkletNode: class {
    constructor(context, name) {this.port = {}; this.name = name; worklets.push(this);}
    connect() {} disconnect() {}
  },
  Audio: class {
    constructor() {this.paused = true; this.pending = initialPlayPending; outputs.push(this);}
    async play() {
      if (this.pending) return new Promise(() => {});
      this.paused = false; this.onplaying?.();
    }
    pause() {this.paused = true; this.onpause?.();}
  },
  URLSearchParams, atob, btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
  location: {protocol: 'https:', host: 'test'},
  localStorage: {getItem() {}, setItem() {}},
  setTimeout: (fn, ms) => {timers.add(Object.assign(fn, {ms})); return fn;},
  clearTimeout: (fn) => timers.delete(fn)};
const strip = (path) =>
  fs.readFileSync(path, 'utf8').replace(/^import .*\n/gm, '').replace(/^export /gm, '');
const source = process.argv.slice(1).reverse().map(strip).join('\n');
vm.runInNewContext(source + '\nglobalThis.setup = setupLiveMode; globalThis.Composer = Composer;',
  sandbox);
const version = JSON.parse(process.env.LIVE_VERSION || 'null');
const wide = Object.assign(new EventTarget(), {matches: false}); // app.js's WIDE query
const opened = []; // panes app.js was asked to navigate to
const links = []; // addresses app.js was asked to open (a tapped push's)
const panes = []; // app.js's pane list
const live = sandbox.setup({licon: (name) => name, wide, open: (id) => opened.push(id),
  onLink: (url) => links.push(url), panes: () => panes, logos: {claude: '/claude.png'},
  request: async () => { if (!version) throw Error('offline'); return version; }});
const flush = async () => {for (let i = 0; i < 40; i++) await Promise.resolve();};
const status = () => document.getElementById('voice-status').textContent;
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_live_audio_background_resume_and_cleanup():
    _run_live(r"""
let completed = false;
process.once('beforeExit', () => assert.ok(completed, 'lifecycle test left a pending promise'));
(async () => {
  await document.getElementById('voice-start').onclick();
  assert.equal(audioSession.type, 'play-and-record');
  assert.equal(contexts.length, 1); assert.equal(outputs[0].paused, false);
  assert.equal(locks.length, 1); assert.equal(locks[0].released, false);
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  assert.match(status(), /Listening/);
  outputs[0].pause(); await flush();
  assert.equal(outputs[0].paused, false); assert.match(status(), /Listening/);
  const track = streams[0].getAudioTracks()[0];
  // Background suspension is resumed without releasing the microphone or socket.
  contexts[0].state = 'suspended'; document.hidden = true;
  await locks[0].release(); // The browser releases screen wake locks when hidden.
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  assert.equal(contexts[0].state, 'running');
  assert.equal(track.stopped, false); assert.equal(sockets[0].readyState, 1);
  // A platform denial produces no retry loop and never claims to be listening.
  contexts[0].denied = true; contexts[0].state = 'suspended';
  contexts[0].onstatechange(); await flush();
  const calls = contexts[0].calls; await flush();
  assert.equal(contexts[0].calls, calls); assert.match(status(), /interrupted/);
  assert.equal(locks.length, 1); // No background wake-lock request.
  contexts[0].denied = false; document.hidden = false;
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  assert.match(status(), /Listening/);
  assert.equal(locks.length, 2); assert.equal(locks[1].released, false);
  // WebKit can leave resume pending until a gesture. A tap must still retry.
  contexts[0].pending = true; contexts[0].state = 'suspended';
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  assert.match(status(), /interrupted/);
  contexts[0].pending = false;
  document.getElementById('live-mode').onclick(); await flush();
  assert.equal(contexts[0].state, 'running');
  track.muted = true; track.onmute(); assert.match(status(), /interrupted/);
  // Remote status and socket loss cannot hide the local resume instruction.
  for (const remote of ['connecting', 'reconnecting', 'listening']) {
    sockets[0].onmessage({data: JSON.stringify({type: 'status', status: remote})});
    assert.match(status(), /interrupted/);
  }
  sockets[0].onclose({code: 1006}); assert.match(status(), /interrupted/);
  track.muted = false; track.onunmute(); await flush();
  assert.match(status(), /Connection lost. Reconnecting/);
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  assert.match(status(), /Listening/);
  document.getElementById('voice-mute').onclick(); await flush();
  assert.equal(track.enabled, false); assert.match(status(), /muted/);
  // A refusal of the reconnect handshake is definitive: shown, never retried.
  sockets[0].onclose({code: 1008, reason: 'Live model not available'});
  assert.equal(live.isActive(), false); assert.match(status(), /not available/);
  // Leaving the document explicitly releases all hardware and the audio category.
  window.dispatchEvent(new Event('pagehide')); await flush();
  assert.equal(live.isActive(), false); assert.equal(track.stopped, true);
  assert.equal(audioSession.type, 'auto'); assert.equal(sockets[0].readyState, 3);
  assert.equal(outputs[0].paused, true); assert.equal(outputs[0].srcObject, null);
  assert.equal(contexts[0].destinationTrack.stopped, true);
  assert.ok(locks.every((lock) => lock.released));
  assert.ok(contexts.every((ctx) => ctx.state === 'closed'));
  document.dispatchEvent(new Event('visibilitychange')); await flush();
  assert.equal(streams.length, 1); // No unexpected microphone reacquisition.
  // Unsupported browsers still start; an ended mic cannot leave a Listening label.
  delete navigator.audioSession;
  await document.getElementById('voice-start').onclick();
  streams[1].getAudioTracks()[0].onended(); await flush();
  assert.equal(live.isActive(), false); assert.match(status(), /disconnected/);
  // A track can end before getUserMedia resolves, so no future event arrives.
  initiallyEnded = true; navigator.audioSession = audioSession;
  await document.getElementById('voice-start').onclick(); await flush();
  assert.equal(live.isActive(), false); assert.match(status(), /disconnected/);
  assert.equal(sockets.length, 2); assert.equal(audioSession.type, 'auto');
  assert.ok(contexts.every((ctx) => ctx.state === 'closed'));
  assert.equal(streams[2].getTracks()[0].stopped, true);
  // A never-settling initial resume must not leave startup pending indefinitely.
  initiallyEnded = false; initialResumePending = true;
  document.getElementById('voice-start').onclick(); await flush();
  assert.equal(live.isActive(), true);
  for (const timeout of [...timers]) timeout(); await flush();
  assert.equal(live.isActive(), false); assert.match(status(), /timed out/);
  assert.equal(streams[3].getTracks()[0].stopped, true);
  assert.ok(locks.every((lock) => lock.released));
  // A user retry must finish startup even if its ORIGINAL resume never settles.
  const startup = document.getElementById('voice-start').onclick(); await flush();
  const startingContext = contexts.at(-1); startingContext.pending = false;
  document.getElementById('live-mode').onclick(); await startup; await flush();
  assert.equal(sockets.length, 3); assert.equal(live.isActive(), true);
  document.getElementById('voice-start').onclick();
  initialResumePending = false; initialPlayPending = true;
  const playbackStartup = document.getElementById('voice-start').onclick(); await flush();
  outputs.at(-1).pending = false;
  document.getElementById('live-mode').onclick(); await playbackStartup; await flush();
  assert.equal(sockets.length, 4); assert.equal(live.isActive(), true);
  document.getElementById('voice-start').onclick(); initialPlayPending = false;
  // A wake lock acquired after End must be released, never orphaned.
  initialResumePending = false;
  let resolveLock;
  navigator.wakeLock.request = () => new Promise((resolve) => {resolveLock = resolve;});
  await document.getElementById('voice-start').onclick();
  document.getElementById('voice-start').onclick();
  const lateLock = {released: false, async release() {this.released = true;}};
  resolveLock(lateLock); await flush(); assert.equal(lateLock.released, true);
  completed = true;
})().catch((error) => {console.error(error); process.exitCode = 1;});
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_wide_chat_docks_toggles_and_moves_across_the_breakpoint():
    _run_live(r"""
(async () => {
  const $ = (id) => document.getElementById(id), dialog = $('voice-dialog');
  const escape = () => dialog.dispatchEvent(Object.assign(new Event('keydown'), {key: 'Escape'}));
  await live.refresh(); wide.matches = true;
  $('chat').onclick(); await flush();
  assert.equal(dialog.open, true); assert.equal(dialog.modal, false); // docked, not modal
  $('chat').onclick(); assert.equal(dialog.open, false); // the button toggles a docked panel
  assert.equal(live.isActive(), true); // closing it only minimizes
  $('chat').onclick(); escape(); assert.equal(dialog.open, false);
  $('chat').onclick();
  wide.matches = false; wide.dispatchEvent(new Event('change'));
  assert.equal(dialog.open, true); assert.equal(dialog.modal, true); // same session, now a sheet
  assert.equal(sockets.length, 1);
  wide.matches = true; wide.dispatchEvent(new Event('change'));
  assert.equal(dialog.modal, false); assert.equal(sockets.length, 1);
  completed = true;
})().catch((error) => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True,
      "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_chat_opens_a_text_session_without_the_mic_minimizes_and_sends_images():
    _run_live(r"""
(async () => {
  navigator.mediaDevices.getUserMedia = async () => { throw Error('the mic was asked for'); };
  const $ = (id) => document.getElementById(id), dialog = $('voice-dialog');
  await live.refresh();
  assert.equal($('chat').hidden, false);
  // The chat icon goes straight to a text session on the chat model: no picker, no mic.
  $('chat').onclick(); await flush();
  assert.equal(dialog.open, true); assert.equal(live.isActive(), true);
  assert.equal($('voice-models').hidden, true); assert.equal($('voice-title').textContent, 'Chat');
  assert.equal(contexts.length, 0); assert.equal(sockets.length, 1);
  assert.match(sockets[0].url, /[?&]mode=text/); assert.match(sockets[0].url, /[?&]model=Sonnet/);
  assert.match(sockets[0].url, /[?&]viewing=1/); // opened in view: no hidden setup window
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  assert.equal(status(), 'Connected');
  // Minimized, the conversation keeps running; a reply dots the bubble and a consent
  // card counts on it.
  const [bubble] = document.body.children, badge = bubble.children[1];
  assert.equal(bubble.hidden, true);
  $('voice-close').onclick();
  assert.equal(dialog.open, false); assert.equal(bubble.hidden, false);
  assert.equal(live.isActive(), true); assert.equal(sockets[0].readyState, 1);
  assert.deepEqual(sockets[0].viewing, [false]); // a card now would push "Chat needs you"
  // A provider reconnect still hears the view (live._hold): nothing to send again.
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'reconnecting'})});
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  assert.deepEqual(sockets[0].viewing, [false]);
  sockets[0].onmessage({data: JSON.stringify({type: 'transcript', role: 'model', text: 'hi'})});
  assert.equal(bubble.classList.contains('unread'), true);
  sockets[0].onmessage({data: JSON.stringify({type: 'propose', id: 'p1', text: 'Send to work'})});
  assert.equal(badge.textContent, 1);
  sockets[0].onmessage({data: JSON.stringify({type: 'decided', id: 'p1', ok: true})});
  assert.equal(badge.textContent, '');
  bubble.onclick(); assert.equal(dialog.open, true); assert.equal(bubble.hidden, true);
  assert.deepEqual(sockets[0].viewing, [false, true]);
  // A card's Open goes to its pane without answering it: still pending on the bubble,
  // and still pending in the log when the user comes back to approve.
  sockets[0].onmessage({data: JSON.stringify(
    {type: 'propose', id: 'p3', text: 'Send to work', pane_id: '%1'})});
  const card = document.getElementById('voice-log').children.at(-1), actions = card.lastChild;
  actions.children.find((b) => b.className === 'open').onclick();
  assert.deepEqual(opened, ['%1']); assert.equal(dialog.open, false);
  assert.equal(badge.textContent, 1); assert.equal(sockets[0].sent.length, 0);
  bubble.onclick(); assert.equal(card.lastChild, actions);
  assert.equal(card.firstChild.textContent, 'Wants to act');
  sockets[0].onmessage({data: JSON.stringify({type: 'decided', id: 'p3', ok: false})});
  // Tapping chat again brings the running conversation back rather than starting another.
  $('chat').onclick(); await flush();
  assert.equal(sockets.length, 1);
  // A pasted image rides the typed turn as a JPEG part, and its thumbnail lands on the
  // turn's echo; a refused turn consumes its own thumbnails, not the next turn's.
  sandbox.Composer.prototype.segments = () => [{text: 'look '}, {file: {type: 'image/png'}}];
  sandbox.createImageBitmap = async () => ({width: 3000, height: 1000, close() {}});
  const make = document.createElement;
  document.createElement = (tag) => tag !== 'canvas' ? make(tag) : Object.assign(make(tag), {
    getContext: () => ({fillRect() {}, drawImage() {}}),
    toDataURL: () => 'data:image/jpeg;base64,QUJD'});
  await $('voice-compose').onsubmit({preventDefault() {}}); await flush();
  sockets[0].onmessage({data: JSON.stringify({type: 'error', message: 'Too long', refused: true})});
  await $('voice-compose').onsubmit({preventDefault() {}}); await flush();
  assert.deepEqual(JSON.parse(sockets[0].sent.at(-1)),
    {action: 'text', text: 'look', images: [{mime: 'image/jpeg', data: 'QUJD'}]});
  sockets[0].onmessage({data: JSON.stringify(
    {type: 'transcript', role: 'user', text: 'look', new_segment: true, images: 1})});
  assert.deepEqual(thumbs, ['data:image/jpeg;base64,QUJD']);
  completed = true;
})().catch((error) => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True,
      "live_models": [{"label": "Gemini", "hint": "voice"}, {"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_chat_needs_you_tap_restores_the_minimized_chat_holding_its_card():
    _run_live(r"""
(async () => {
  const $ = (id) => document.getElementById(id), dialog = $('voice-dialog');
  // sw.js's question for one card id: what the page did, and what it answered.
  const tap = (chat) => {
    const replies = [];
    navigator.serviceWorker.dispatchEvent(Object.assign(new Event('message'),
      {data: {chat}, ports: [{postMessage: (mine) => replies.push(mine)}]}));
    return replies;
  };
  await live.refresh();
  $('chat').onclick(); await flush();
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  $('voice-close').onclick();
  sockets[0].onmessage({data: JSON.stringify({type: 'propose', id: 'p1', text: 'Send to work'})});
  const actions = $('voice-log').children.at(-1).lastChild, before = actions.scrolled;
  assert.equal(dialog.open, false);
  // Another tab's card: this chat stays minimized and says no.
  assert.deepEqual(tap('p2'), [false]); assert.equal(dialog.open, false);
  // Its own card: the minimized chat comes back with the card in view.
  assert.deepEqual(tap('p1'), [true]);
  assert.equal(dialog.open, true); assert.equal(actions.scrolled, before + 1);
  completed = true;
})().catch((error) => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_chat_needs_you_tap_whose_message_was_lost_is_pulled_when_the_page_comes_back():
    _run_live(r"""
(async () => {
  const $ = (id) => document.getElementById(id), dialog = $('voice-dialog');
  // What sw.js records on a tap, `ago` ms back; and the page's reads of it, now and later.
  let tick = 0; // each tap its own `at`, even within one millisecond
  const record = (chat, ago = 0) =>
    tapped.set('chat-tap /__tapped-chat', {chat, at: Date.now() - ago + ++tick});
  const reads = async () => {
    [...timers].filter((t) => t.name === 'pullTap').forEach((t) => t()); await flush();
  };
  const back = async (event = 'visibilitychange') => {
    document.hidden = true; document.dispatchEvent(new Event('visibilitychange'));
    document.hidden = false;
    (event === 'focus' ? window : document).dispatchEvent(new Event(event));
    await reads();
  };
  // A killed page's boot finds the tap with no chat to bring back, and starts none.
  record('p1'); await reads();
  assert.ok(!dialog.open); assert.equal(sockets.length, 0);
  await live.refresh();
  $('chat').onclick(); await flush();
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  $('voice-close').onclick();
  sockets[0].onmessage({data: JSON.stringify({type: 'propose', id: 'p1', text: 'Send to work'})});
  const actions = $('voice-log').children.at(-1).lastChild, before = actions.scrolled;
  // The worker's message never arrives (iOS waking the page); only the record is there.
  record('p1', 61000); await back(); // too old: a tap from some other time
  assert.equal(dialog.open, false);
  record('p2'); await back(); // another tab's card: left for that tab
  assert.equal(dialog.open, false); assert.equal(unspent(), 1);
  record('p1'); await back();
  assert.equal(dialog.open, true); assert.equal(actions.scrolled, before + 1);
  assert.equal(unspent(), 0); // spent
  // Minimized again, a later return to the app leaves it so.
  $('voice-close').onclick(); await back('focus');
  assert.equal(dialog.open, false);
  // When the message does arrive it spends the record, so the read after it adds nothing.
  record('p1');
  const message = Object.assign(new Event('message'), {data: {chat: 'p1'}, ports: []});
  navigator.serviceWorker.dispatchEvent(message); await flush(); await back('pageshow');
  assert.equal(dialog.open, true); assert.equal(actions.scrolled, before + 2);
  assert.equal(unspent(), 0);
})().catch((error) => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_tapped_push_address_opens_once_from_the_message_or_the_record():
    """A scratch page's tap: a booting page (cold start) or one whose message was lost opens
    it from the record; when both arrive, the tap opens once and is spent."""
    _run_live(r"""
(async () => {
  const url = 'https://test/m#view=scratch&open=%2Fscratch%2Fdemo%2F';
  const record = (tap) => tapped.set('chat-tap /__tapped-chat', tap);
  const reads = async () => {
    [...timers].filter((t) => t.name === 'pullTap').forEach((t) => t()); await flush();
  };
  record({open: url, at: 1}); await reads(); // stale: from some other time
  assert.deepEqual(links, []);
  record({open: url, at: Date.now()}); await reads(); // the boot's read
  assert.deepEqual(links, [url]); assert.equal(unspent(), 0);
  const at = Date.now() + 1;
  record({open: url, at});
  const tell = (data) => navigator.serviceWorker.dispatchEvent(
    Object.assign(new Event('message'), {data, ports: []}));
  tell({open: url, at});
  await flush(); // a read that beat its spend:
  record({open: url, at});
  window.dispatchEvent(new Event('focus')); await reads();
  assert.deepEqual(links, [url, url]);
  // A read that snapshotted an older tap lands after a newer one opened: not reopened.
  const newer = 'https://test/m#view=scratch&open=%2Fscratch%2Flater%2F';
  tell({open: newer, at: at + 1});
  await flush(); record({open: url, at}); await reads();
  assert.deepEqual(links, [url, url, newer]);
  // A window not on screen leaves the tap for the one that is.
  record({open: newer, at: at + 2});
  document.hidden = true; await reads(); document.hidden = false;
  assert.deepEqual(links, [url, url, newer]); assert.equal(unspent(), 1);
  // Spending an older tap leaves a newer record the worker wrote meanwhile.
  tell({open: url, at: at + 3}); record({open: newer, at: at + 4}); await flush();
  assert.equal(unspent(), 1); await reads();
  assert.deepEqual(links, [url, url, newer, url, newer]);
  // The worker records a newer tap after a spend's read snapshotted the older one: it stays.
  record({open: url, at: at + 5}); midRead = () => record({open: newer, at: at + 6});
  tell({open: url, at: at + 5}); await flush();
  assert.equal(unspent(), 1); await reads();
  assert.deepEqual(links, [url, url, newer, url, newer, url, newer]);
  tell({open: url}); // the previous worker's message: no `at`, opened as it always was
  assert.deepEqual(links, [url, url, newer, url, newer, url, newer, url]);
})().catch((error) => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_resume_card_names_the_session_past_its_title():
    _run_live(r"""
(async () => {
  await live.refresh();
  document.getElementById('chat').onclick(); await flush();
  const last = new Date(Date.now() - 6 * 86400e3).toISOString();
  sockets[0].onmessage({data: JSON.stringify({type: 'propose', id: 'p1', text: 'Resume dreamforce',
    session: {tool: 'codex', cwd: '~/src/df', last_active: last, id: 'ab12cd34'}})});
  const text = document.getElementById('voice-log').children.at(-1).children[1];
  assert.match(text.lastChild.textContent, /^codex · ~\/src\/df\n.+ · 6d ago · ab12cd34$/);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_open_buttons_sit_under_the_reply_in_one_bubble():
    """open_pane's buttons usually land before the turn's text: still one Assistant bubble,
    text over buttons, and a turn with no text still shows them."""
    _run_live(r"""
(async () => {
  const log = document.getElementById('voice-log');
  await live.refresh();
  document.getElementById('chat').onclick(); await flush();
  const say = (message) => sockets[0].onmessage({data: JSON.stringify(message)});
  for (const pane_id of ['%1', '%2']) say({type: 'open_pane', pane_id, label: pane_id});
  say({type: 'transcript', role: 'model', text: 'Here are both.'});
  say({type: 'turn_complete'});
  say({type: 'open_pane', pane_id: '%3', label: '%3'});
  const shape = (row) => row.children.map((c) => c.className || c.textContent);
  const reply = ['Assistant', '', 'voice-open']; // heading, text, then the buttons
  assert.deepEqual(log.children.map(shape), [reply, reply]);
  const labels = (row) => row.lastChild.children.map((b) => b.textContent);
  assert.deepEqual(log.children.map(labels), [['Open %1', 'Open %2'], ['Open %3']]);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_interleaved_voices_each_keep_one_bubble():
    """Full-duplex captions, as a GPT-Live recording streamed them: the model's backchannel
    under the user's sentence, then both captions word by word at once. Each voice's words
    join its own bubble instead of a bubble per word; a new segment still starts one."""
    _run_live(r"""
(async () => {
  const log = document.getElementById('voice-log');
  await live.refresh();
  document.getElementById('chat').onclick(); await flush();
  const say = (role, text, new_segment = false) =>
    sockets[0].onmessage({data: JSON.stringify({type: 'transcript', role, text, new_segment})});
  sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
  say('user', ' Could the garden', true); say('model', ' Mm-hmm.', true);
  say('user', ' window water'); say('model', ' Mm.'); say('user', ' the ferns?');
  say('model', ' It is', true); say('user', ' And the', true); say('model', ' watering them');
  say('user', ' roses'); say('model', ' now.');
  const rows = log.children.map((row) => [row.dataset.role, row.said]);
  assert.deepEqual(rows, [
    ['user', ' Could the garden window water the ferns?'], ['model', ' Mm-hmm. Mm.'],
    ['model', ' It is watering them now.'], ['user', ' And the roses']]);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_pane_the_chat_messaged_opens_from_its_card_and_the_reply():
    """The pane on a "Sent to terminal" card is a tap target, and the turn's reply offers
    an Open button for each pane the turn messaged, once, whatever order its rows came in."""
    _run_live(r"""
(async () => {
  const log = document.getElementById('voice-log');
  await live.refresh();
  document.getElementById('chat').onclick(); await flush();
  const say = (message) => sockets[0].onmessage({data: JSON.stringify(message)});
  const send = (text) => {
    sandbox.Composer.prototype.segments = () => [{text}];
    document.getElementById('voice-compose').onsubmit({preventDefault() {}});
  };
  const typed = (pane_id, label) => say({type: 'typed', label, pane_id, text: 'ls', payload: 'ls'});
  const reply = (text) => say({type: 'transcript', role: 'model', text});
  const last = () => log.children.findLast((row) => row.dataset.role === 'model');
  const buttons = () => last().lastChild.children.map((b) => b.textContent);
  say({type: 'status', status: 'listening'});
  // Deliveries ahead of the text, two to one pane, one splitting the reply, and an open_pane.
  send('check both'); typed('%1', 'api'); typed('%2', 'web');
  reply('Asked both.'); typed('%1', 'api'); reply('Waiting.');
  say({type: 'open_pane', pane_id: '%1', label: 'api'});
  say({type: 'turn_complete'});
  assert.deepEqual(log.children.map((row) => row.dataset.role),
    ['typed', 'typed', 'model', 'typed', 'model']);
  assert.equal(log.children[2].children.length, 2); // heading and text: the buttons go last
  assert.deepEqual(buttons(), ['Open api', 'Open web']);
  last().lastChild.firstChild.onclick();
  const tag = {dataset: {pane: '%1', at: '1'}};
  const click = new Event('click');
  const closest = (s) => s === '.voice-pane[data-pane]' ? tag : null;
  Object.defineProperty(click, 'target', {value: {closest}});
  log.dispatchEvent(click);
  assert.deepEqual(opened, ['%1', '%1']);
  // A delivery out of any turn (a parked card approved) is its card alone; the next turn's
  // reply gets its own button.
  typed('%1', 'api');
  send('again'); reply('Again.'); typed('%1', 'api'); say({type: 'turn_complete'});
  assert.deepEqual(buttons(), ['Open api']);
  // A dropped connection ends the turn: what it delivered offers nothing to the next.
  send('more'); typed('%2', 'web');
  say({type: 'status', status: 'reconnecting'}); say({type: 'status', status: 'listening'});
  send('next'); reply('Next.'); say({type: 'turn_complete'});
  assert.equal(last().children.length, 2);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_chat_shows_a_working_row_until_each_turn_is_answered():
    _run_live(r"""
(async () => {
  const $ = (id) => document.getElementById(id), log = $('voice-log');
  await live.refresh();
  $('chat').onclick(); await flush();
  const socket = sockets[0], [bubble] = document.body.children;
  const say = (message) => socket.onmessage({data: JSON.stringify(message)});
  const roles = () => log.children.map((row) => row.dataset.role || 'typing');
  const send = (text) => {
    sandbox.Composer.prototype.segments = () => [{text}];
    $('voice-compose').onsubmit({preventDefault() {}});
  };
  say({type: 'status', status: 'listening'});
  send('hello');
  assert.deepEqual(roles(), ['typing']); // at once, before the echo
  say({type: 'transcript', role: 'user', text: 'hello', new_segment: true});
  assert.deepEqual(roles(), ['user', 'typing']); // rows arriving meanwhile go above it
  // A consent card means the model waits on the user: no dots until it is decided.
  say({type: 'propose', id: 'p1', text: 'Send to work'});
  assert.deepEqual(roles(), ['user', 'propose']);
  say({type: 'decided', id: 'p1', ok: true});
  assert.deepEqual(roles(), ['user', 'propose', 'typing']);
  // Minimized, the bubble pulses while the reply is out, and says so beside unread.
  $('voice-close').onclick();
  assert.equal(bubble.classList.contains('working'), true);
  // Drawn, never told by tmux id: the pane as its row shows it, a keycap, the text quoted.
  panes.push({pane_id: '%1', title: 'work', session: 'api', tool: 'claude'});
  say({type: 'typed', label: 'api:1', pane_id: '%1', submitted: true, text: 'ls',
       payload: 'ls'});
  assert.deepEqual(roles(), ['user', 'propose', 'typed', 'typing']);
  const typed = document.getElementById('voice-log').children
    .find((row) => row.dataset.role === 'typed').lastChild.innerHTML;
  assert.equal(typed.replace(/ data-at="\d+"/, ''), '<div class="voice-act">Typed into '
    + '<button type="button" class="voice-pane" data-pane="%1" title="Open">'
    + '<img src="/claude.png" alt="claude"><strong>work</strong><span> · api</span></button>'
    + '<blockquote>ls <kbd>⏎ Enter</kbd></blockquote></div>');
  assert.match(bubble.title, /new messages, responding/);
  // A reply can come ahead of more work in the same turn: the row stays until it completes.
  say({type: 'transcript', role: 'model', text: 'Done in api:1.'});
  assert.deepEqual(roles(), ['user', 'propose', 'typed', 'model', 'typing']);
  // A name the daemon used is bold before the pane list has it (a pane just opened).
  assert.match(document.getElementById('voice-log').children
    .find((row) => row.dataset.role === 'model').lastChild.innerHTML, /<strong>api:1<\/strong>/);
  assert.equal(bubble.classList.contains('working'), true);
  say({type: 'turn_complete'});
  assert.deepEqual(roles(), ['user', 'propose', 'typed', 'model']);
  assert.equal(bubble.classList.contains('working'), false);
  assert.match(bubble.title, /new messages/);
  // Sends are not blocked while one is out: the daemon queues them, so the dots stay up
  // until the last is answered, through a refusal of one past the queue's room.
  bubble.onclick();
  send('one');
  send('two');
  send('three');
  assert.equal(socket.sent.length, 4);
  say({type: 'error', refused: true, message: 'Still answering earlier turns; not sent'});
  assert.equal(roles().at(-1), 'typing');
  say({type: 'transcript', role: 'model', text: 'One.'}); say({type: 'turn_complete'});
  assert.equal(roles().at(-1), 'typing'); // the second turn is still out
  // The row is not a transcript row: the log still keeps 40 of those under it.
  for (let i = 0; i < 45; i++) say({type: 'typed', label: 'w', pane_id: '%1', text: 'x'});
  assert.equal(log.children.length, 41); assert.equal(roles().at(-1), 'typing');
  // Any other error ends the session's turns, and so the dots.
  say({type: 'error', message: 'live session failed'});
  assert.equal(roles().at(-1), 'error');
  assert.ok(!roles().includes('typing'));
  // A dropped connection takes the queued turns with it, and ending clears the row.
  send('four');
  assert.equal(roles().at(-1), 'typing');
  say({type: 'status', status: 'reconnecting'});
  assert.ok(!roles().includes('typing'));
  say({type: 'status', status: 'listening'});
  // Typing instead of answering a card supersedes it: the card says so, and the dots
  // return for the new message rather than it sitting queued behind the card.
  say({type: 'propose', id: 'p2', text: 'Send to work'});
  send('never mind');
  assert.equal(roles().at(-1), 'propose');
  say({type: 'decided', id: 'p2', ok: null});
  const card = log.children.filter((row) => row.dataset.role === 'propose').at(-1);
  assert.equal(card.firstChild.textContent, 'Cancelled — you sent a new message');
  assert.equal(roles().at(-1), 'typing');
  send('five');
  $('voice-end').onclick();
  assert.ok(!roles().includes('typing'));
  assert.equal(bubble.classList.contains('working'), false);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True,
      "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_card_outlives_a_dropped_connection():
    """A phone drops the socket on every lock: the card stays open, a tap reconnects at once
    and goes on the new socket, and only the daemon (or ending the chat) expires a card."""
    _run_live(r"""
(async () => {
  const log = document.getElementById('voice-log');
  await live.refresh();
  document.getElementById('chat').onclick(); await flush();
  const say = (socket, message) => socket.onmessage({data: JSON.stringify(message)});
  const card = (id) => log.children.find((row) => row.dataset.id === id);
  say(sockets[0], {type: 'status', status: 'listening'});
  for (const id of ['p1', 'p2', 'p3']) {
    say(sockets[0], {type: 'propose', id, text: 'Send to work'});
    log.children.at(-1).dataset.id = id;
  }
  sockets[0].readyState = 3; sockets[0].onclose({code: 1006});
  assert.equal(card('p1').firstChild.textContent, 'Wants to act');
  card('p1').lastChild.children[0].onclick(); // Send, with the socket down
  assert.equal(card('p1').firstChild.textContent, 'Sending...');
  assert.equal(sockets.length, 2); // reconnecting now, not at the backoff's end
  // Only a chat's first connection is fresh: it drops cards an offline end left parked.
  assert.deepEqual(sockets.map((s) => /fresh=1/.test(s.url)), [true, false]);
  assert.equal(sockets[1].sent.length, 0); // nothing goes until the daemon is listening
  say(sockets[1], {type: 'status', status: 'listening'});
  // The untapped cards are checked too: a new message may have superseded one meanwhile.
  assert.deepEqual(sockets[1].sent.map(JSON.parse),
    [{action: 'approve', id: 'p1', ok: true}, {action: 'sync', ids: ['p2', 'p3']}]);
  say(sockets[1], {type: 'decided', id: 'p1', ok: true});
  assert.equal(card('p1').firstChild.textContent, 'Approved');
  // A tap lost with its socket goes again on the next one, until answered.
  card('p2').lastChild.children[1].onclick();
  sockets[1].readyState = 3; sockets[1].onclose({code: 1006});
  const backoff = [...timers]; timers.clear(); backoff.forEach((fn) => fn()); // its reconnect
  say(sockets[2], {type: 'status', status: 'listening'});
  assert.deepEqual(sockets[2].sent.map(JSON.parse),
    [{action: 'approve', id: 'p2', ok: false}, {action: 'sync', ids: ['p3']}]);
  say(sockets[2], {type: 'expired', id: 'p2'}); // parked too long, or a daemon restart
  assert.equal(card('p2').firstChild.textContent, 'Expired');
  assert.equal(card('p3').firstChild.textContent, 'Wants to act');
  document.getElementById('voice-end').onclick(); // ending the chat ends its cards
  assert.equal(card('p3').firstChild.textContent, 'Expired');
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_view_change_while_connecting_goes_in_a_new_handshake():
    """The daemon reads nothing from a socket until it is listening, so with a card waiting
    a view change then replaces the socket, whose handshake carries the new view; during a
    provider reconnect's backoff the daemon still reads it, so it goes as a frame at once."""
    _run_live(r"""
(async () => {
  const $ = (id) => document.getElementById(id);
  await live.refresh();
  $('chat').onclick(); await flush();
  const say = (socket, message) => socket.onmessage({data: JSON.stringify(message)});
  say(sockets[0], {type: 'status', status: 'listening'});
  $('voice-close').onclick(); // minimized while listening: a frame, no new socket
  assert.equal(sockets.length, 1);
  say(sockets[0], {type: 'propose', id: 'p1', text: 'Send to work'});
  sockets[0].readyState = 3; sockets[0].onclose({code: 1006});
  const backoff = [...timers]; timers.clear(); backoff.forEach((fn) => fn());
  assert.match(sockets[1].url, /[?&]viewing=0/);
  [...document.body.children][0].onclick(); // back in view while it connects
  assert.equal(sockets.length, 3); assert.equal(sockets[1].readyState, 3);
  assert.match(sockets[2].url, /[?&]viewing=1/);
  say(sockets[2], {type: 'status', status: 'listening'});
  say(sockets[2], {type: 'status', status: 'reconnecting'});
  $('voice-close').onclick(); // heard by live._hold: a frame, no socket churn
  assert.equal(sockets.length, 3);
  assert.deepEqual(sockets[2].viewing, [false]);
  // The retry's connect: that frame may have missed live._hold, so the handshake confirms it.
  say(sockets[2], {type: 'status', status: 'connecting'});
  assert.equal(sockets.length, 4); assert.match(sockets[3].url, /[?&]viewing=0/);
  say(sockets[3], {type: 'status', status: 'listening'});
  say(sockets[3], {type: 'status', status: 'reconnecting'});
  say(sockets[3], {type: 'status', status: 'connecting'}); // nothing sent while held: kept
  assert.equal(sockets.length, 4);
  [...document.body.children][0].onclick(); // unread again: a new handshake
  assert.equal(sockets.length, 5); assert.match(sockets[4].url, /[?&]viewing=1/);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_waiting_card_keeps_the_chat_reconnecting():
    """The daemon keeps a card half an hour, and the tunnel takes a minute to come back
    from its hourly drop: while a card waits, the chat keeps retrying past its usual
    limit and over a clean close, at a capped backoff, at once when the phone comes back
    online or into view (replacing a socket that may be half-open), and through a connect
    that never answers. With no card waiting it gives up as before."""
    _run_live(r"""
(async () => {
  const log = document.getElementById('voice-log');
  await live.refresh();
  document.getElementById('chat').onclick(); await flush();
  const say = (socket, message) => socket.onmessage({data: JSON.stringify(message)});
  const fail = (code = 1006) => { const s = sockets.at(-1); s.readyState = 3; s.onclose({code}); };
  const due = () => { const fns = [...timers]; timers.clear(); fns.forEach((fn) => fn()); };
  say(sockets[0], {type: 'status', status: 'listening'});
  say(sockets[0], {type: 'propose', id: 'p1', text: 'Send to work'});
  const card = log.children.at(-1);
  fail();
  for (let i = 0; i < 8; i++) { due(); fail(i ? 1006 : 1000); } // a minute of refused reconnects
  assert.equal(sockets.length, 9);
  assert.deepEqual([...timers].map((fn) => fn.ms), [16000]);
  assert.equal(card.firstChild.textContent, 'Wants to act');
  window.dispatchEvent(new Event('online'));
  assert.equal(sockets.length, 10); // at once, not at the backoff's end
  due(); // its connect deadline passes with no answer: a fresh one, not the end
  assert.equal(sockets.length, 11);
  assert.equal(sockets[9].readyState, 3);
  sockets[10].readyState = 0; document.hidden = true;
  document.dispatchEvent(new Event('visibilitychange')); // the view goes in a new handshake
  assert.equal(sockets.length, 12);
  document.hidden = false; document.dispatchEvent(new Event('visibilitychange'));
  assert.equal(sockets.length, 13); // back in view: at once too, once, over a connect begun offline
  assert.equal(sockets[11].readyState, 3);
  say(sockets[12], {type: 'status', status: 'listening'});
  assert.deepEqual(sockets[12].sent.map(JSON.parse), [{action: 'sync', ids: ['p1']}]);
  window.dispatchEvent(new Event('online')); // woken with a card waiting: an open socket
  assert.equal(sockets.length, 14);           // may be half-open, so it goes too
  assert.equal(sockets[12].readyState, 3);
  due(); // the replacement never answers: its deadline retries, whatever the old one said
  assert.equal(sockets.length, 15);
  assert.equal(sockets[13].readyState, 3);
  say(sockets[14], {type: 'status', status: 'listening'});
  say(sockets[14], {type: 'decided', id: 'p1', ok: false});
  window.dispatchEvent(new Event('online'));
  assert.equal(sockets.length, 15); // with none, it stays
  fail();
  for (let i = 0; i < 5; i++) { due(); fail(); }
  assert.equal(sockets.length, 20); // five tries, then the chat ends
  assert.match(status(), /disconnected/);
})().catch(error => {console.error(error); process.exitCode = 1;});
""", {"version": "v", "live_enabled": True, "live_models": [{"label": "Sonnet", "text": True}]})


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_late_continuous_voice_skips_silence_until_it_has_caught_up():
    """GPT-Live's stream never pauses, so after a stall only skipped silence can bring
    playback back to the text; speech, and a reply sent ahead of real time, play whole."""
    _run_live(r"""
let completed = false;
process.once('beforeExit', () => assert.ok(completed, 'playback test left a pending promise'));
(async () => {
  const say = (message) => sockets.at(-1).onmessage({data: JSON.stringify(message)});
  const open = async () => {
    await document.getElementById('voice-start').onclick();
    say({type: 'status', status: 'listening'});
    return contexts.at(-1);
  };
  // 100 ms of one level, in 1/32768ths.
  const chunk = (level, rate) =>
    Buffer.from(new Int16Array(rate / 10).fill(level).buffer).toString('base64');
  const stream = (level) =>
    say({type: 'audio', data: chunk(level, 16000), sample_rate: 16000, continuous: true});
  const ctx = await open();
  const lag = () => Math.max(0, ctx.played.at(-1).at + 0.1 - ctx.currentTime);
  // Chunk i is due at i / 10 s, each spoken one at its own level. Nothing arrives from
  // 5 s to 9 s, then all of it at once.
  const spoken = (i) => i % 30 < 18;
  const level = (i) => spoken(i) ? 1000 + i : i % 2 ? 60 : 0;
  const late = [];
  for (let i = 0; i < 300; i++) {
    ctx.currentTime = i >= 50 && i < 90 ? 9 : i / 10;
    stream(level(i)); late[i] = lag();
  }
  assert.equal(ctx.played.filter((s) => s.at < 5).length, 50); // on time: silence plays too
  assert.ok(late[89] > 2, 'the backlog still holds its speech');
  assert.ok(Math.max(...late.slice(180)) < 0.45, `still ${late.at(-1)} s behind`);
  const heard = ctx.played.map((s) => Math.round(s.level * 0x8000)).filter((v) => v >= 1000);
  assert.deepEqual(heard, [...Array(300).keys()].filter(spoken).map(level)); // every word, in order
  ctx.played.forEach((s, i, all) => assert.ok(!i || s.at > all[i - 1].at + 0.0999)); // no overlap
  // Speech with no silence in it is never cut, however late; an interruption drops it all.
  for (let i = 0; i < 40; i++) stream(5000);
  assert.ok(lag() > 4);
  const onset = new Int16Array(1600); onset[1500] = -5000; // quiet, then a word begins
  const count = ctx.played.length;
  say({type: 'audio', data: Buffer.from(onset.buffer).toString('base64'), sample_rate: 16000,
       continuous: true});
  assert.equal(ctx.played.length, count + 1);
  assert.equal(ctx.played.at(-1).buffer.getChannelData(0)[1500], -5000 / 0x8000);
  say({type: 'interrupted'});
  assert.ok(ctx.played.filter((s) => s.at + 0.1 > ctx.currentTime).every((s) => s.stopped));
  stream(5000); assert.equal(ctx.played.at(-1).at, ctx.currentTime);
  // Nothing piles up behind a suspended context's stopped clock.
  for (let i = 0; i < 9; i++) stream(5000);
  const before = ctx.played.length;
  ctx.denied = true; ctx.state = 'suspended';
  for (let i = 0; i < 20; i++) stream(5000);
  assert.equal(ctx.played.length, before);
  ctx.denied = false; ctx.state = 'running';
  stream(5000); assert.equal(ctx.played.at(-1).at, ctx.currentTime);
  // Nor does the queue outlive a suspension in which nothing arrived.
  for (let i = 0; i < 9; i++) stream(5000);
  ctx.denied = true; ctx.state = 'suspended'; ctx.onstatechange(); await flush();
  ctx.denied = false; ctx.state = 'running'; ctx.onstatechange(); await flush();
  assert.ok(ctx.played.filter((s) => s.at + 0.1 > ctx.currentTime).every((s) => s.stopped));
  stream(5000); assert.equal(ctx.played.at(-1).at, ctx.currentTime);
  // Even when the page comes back and resumes it before the suspension is announced.
  for (let i = 0; i < 9; i++) stream(5000);
  ctx.state = 'suspended'; document.dispatchEvent(new Event('visibilitychange')); await flush();
  ctx.onstatechange(); await flush();
  assert.ok(ctx.played.filter((s) => s.at + 0.1 > ctx.currentTime).every((s) => s.stopped));
  stream(5000); assert.equal(ctx.played.at(-1).at, ctx.currentTime);
  // A reconnect's new stream opens silent, which drains what the old one left.
  for (let i = 0; i < 30; i++) stream(5000);
  sockets.at(-1).onclose({code: 1006}); [...timers].forEach((fn) => fn());
  assert.equal(sockets.length, 2); say({type: 'status', status: 'listening'});
  for (let i = 0; i < 40; i++) { ctx.currentTime += 0.1; stream(0); }
  assert.ok(lag() < 0.45);
  document.getElementById('voice-start').onclick();
  // A 24 kHz reply sent all at once is a queue, not a delay: its pauses play as well.
  const burst = await open();
  for (let i = 0; i < 100; i++) say({type: 'audio', data: chunk(i % 5 ? 3000 : 0, 24000)});
  assert.equal(burst.played.length, 100);
  assert.ok(Math.abs(burst.played.at(-1).at - 9.9) < 1e-6);
  document.getElementById('voice-start').onclick();
  completed = true;
})().catch((error) => {console.error(error); process.exitCode = 1;});
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_user_speaking_drops_the_backlog_and_nothing_that_keeps_pace():
    """The phone queued seconds of voice behind what it was playing and, told nothing when the
    user talked over it, played them all out. Told the user is speaking, it drops what is
    queued past a moment from now, keeps what is playing, and plays on from there; with no
    backlog, or while muted, it drops nothing."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
const ctx = contexts[0], tenth = Buffer.alloc(3200).toString('base64');  // 100 ms at 16 kHz
const say = (type, data) => sockets[0].onmessage({data: JSON.stringify(
  data ? {type, data, sample_rate: 16000} : {type})});
ctx.currentTime = 0;
for (let i = 0; i < 40; i++) say('audio', tenth);  // four seconds queued after a stall
ctx.currentTime = 0.4;
say('user_speaking');
const kept = ctx.sources.filter((s) => !s.stopped);
assert.deepEqual(kept.map((s) => Math.round(s.startedAt * 10)), [0, 1, 2, 3, 4, 5, 6, 7]);
say('audio', tenth);  // the next words follow what plays, not the dropped four seconds
assert.ok(Math.abs(ctx.sources.at(-1).startedAt - 0.8) < 1e-9);
// Audio keeping pace (no backlog) loses nothing, and a muted phone drops nothing.
const playing = () => ctx.sources.filter((s) => !s.stopped).length;
ctx.currentTime = 0.75; let before = playing();
say('user_speaking');
assert.equal(playing(), before);
for (let i = 0; i < 20; i++) say('audio', tenth);  // a backlog again
await document.getElementById('voice-mute').onclick();
before = playing(); say('user_speaking');
assert.equal(playing(), before);
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_user_talking_over_live_ducks_then_stops_it_and_drops_the_rest_of_that_reply():
    """GPT-Live keeps streaming the reply the user talked over. The phone's mic ducks Live on
    the user's first loud frame, stops and flushes it a quarter second in, and drops what
    keeps arriving until the user has finished and the voice falls silent, or a moment
    passes; then it plays again. Mic audio comes in the worklet's 128-sample blocks."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], duck = ctx.gains[0], tap = worklets[0];
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const say = (level) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level), sample_rate: 16000})});
const playNow = (n) => { ctx.currentTime = ctx.sources.at(-n).startedAt + 0.01; };  // the
// last n chunks queued start playing now
const mic = (level, ms) => { for (let i = 0; i < ms * 16 / 128; i++) tap.port.onmessage(
  {data: new Float32Array(128).fill(level)}); };
ctx.currentTime = 0;
for (let i = 0; i < 30; i++) say(3000);  // three seconds of Live queued
assert.ok(ctx.sources.every((s) => s.to === duck) && duck.to === ctx.output,
          'playback goes through the duck to the output');
mic(0.001, 500);  // half a second of a quiet room
assert.equal(duck.gain.value, 1);
mic(0.05, 24);  // the user starts to talk: ducked at once, nothing stopped
assert.equal(duck.gain.value, 0.2);
assert.ok(ctx.sources.every((s) => !s.stopped));

mic(0.02, 260);  // quieter syllables, against the ducked voice, still count: a quarter second
assert.ok(ctx.sources.every((s) => s.stopped));  // in, everything is stopped
assert.ok(sockets[0].sent.some((m) => JSON.parse(m).action === 'talk_over'
                               && JSON.parse(m).act === 'duck'), 'the phone said it ducked');
assert.equal(duck.gain.value, 1);
let count = ctx.sources.length;
for (let i = 0; i < 5; i++) say(3000);  // the cut reply keeps streaming: dropped
mic(0.05, 400); mic(0.001, 320);  // the user finishes
say(3000);  // still that reply: dropped
assert.equal(ctx.sources.length, count, 'still dropped');
say(0);  // the voice falls silent between sentences: playing resumes from here
say(3000);
assert.equal(ctx.sources.length, count + 2, 'resumed after silence');
// It fell silent while the user was still talking: the next words are the new reply.
for (let i = 0; i < 10; i++) say(3000); playNow(10);
mic(0.05, 320); for (let i = 0; i < 4; i++) say(0);  // it stops for the user, 0.4 s
mic(0.05, 100); mic(0.001, 320);
count = ctx.sources.length; say(3000);
assert.equal(ctx.sources.length, count + 1, 'the reply after a pause plays');
// A cough ducks and comes back without stopping anything.
mic(0.001, 200); mic(0.05, 60); mic(0.001, 200);
assert.equal(duck.gain.value, 1);
assert.ok(!ctx.sources.at(-1).stopped);
// A voice that never falls silent plays again a moment after the user has finished.
for (let i = 0; i < 10; i++) say(3000); playNow(10);
mic(0.05, 300); mic(0.001, 320);
const stopped = ctx.sources.length;
say(3000); assert.equal(ctx.sources.length, stopped, 'dropped before the cap');
ctx.currentTime += 2; say(3000); assert.equal(ctx.sources.length, stopped + 1, 'after the cap');
// Muting mid-duck gives the voice back; muting mid-stop drops only for a moment.
for (let i = 0; i < 10; i++) say(3000); playNow(10);
mic(0.001, 200); mic(0.05, 40);
assert.equal(duck.gain.value, 0.2);
await document.getElementById('voice-mute').onclick();
assert.equal(duck.gain.value, 1);
mic(0.05, 400);  // muted: the mic hears nothing of the user
assert.ok(!ctx.sources.at(-1).stopped);
await document.getElementById('voice-mute').onclick();
// A question put to a quiet Live, even while it streams its own silence, drops nothing,
// though the user is still finishing it as the answer starts.
ctx.currentTime += 10; for (let i = 0; i < 20; i++) say(0);
mic(0.001, 400); mic(0.05, 600);
count = ctx.sources.length; say(3000);
assert.equal(ctx.sources.length, count + 1, 'a question to a quiet Live');
const answer = ctx.sources.at(-1);
ctx.currentTime = answer.startedAt + 0.01; mic(0.05, 72);  // the last of the question over it
assert.ok(ctx.currentTime > answer.startedAt && ctx.currentTime < answer.startedAt + 0.1 &&
          !answer.stopped, 'its answer is playing');
assert.equal(duck.gain.value, 0.2, 'lowered under the last words');
mic(0.001, 400);
assert.equal(duck.gain.value, 1, 'lowered for a moment at most');
// Stopped, then the voice falls silent, then a mute: the next words are the new reply.
ctx.currentTime += 10; for (let i = 0; i < 10; i++) say(3000); playNow(10);
mic(0.001, 200); mic(0.05, 300); for (let i = 0; i < 4; i++) say(0);
await document.getElementById('voice-mute').onclick();
count = ctx.sources.length; say(3000);
assert.equal(ctx.sources.length, count + 1, 'the reply after a pause, muted');
await document.getElementById('voice-mute').onclick();
// Unmuted, the room it learned still holds: the user talking at once is heard at once.
for (let i = 0; i < 10; i++) say(3000); playNow(10);
mic(0.05, 24); assert.equal(duck.gain.value, 0.2, 'heard straight after unmuting');
mic(0.05, 300);
// A dropped connection's new session starts clean: its first words play.
sockets[0].onclose({code: 1006}); [...timers].forEach((fn) => fn());
sockets.at(-1).onmessage({data: JSON.stringify({type: 'status', status: 'listening',
                                                frame_ms: 40, talk_over: 'phone'})});
count = ctx.sources.length;
sockets.at(-1).onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})});
assert.equal(ctx.sources.length, count + 1, 'a new connection plays');
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_live_s_own_voice_echoing_past_its_last_chunk_is_not_the_user():
    """A loud chunk that has finished playing still echoes for a moment, after onended took
    it off the queue, while a quiet one plays on; that echo neither ducks nor stops it."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], duck = ctx.gains[0], tap = worklets[0];
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const say = (level) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level), sample_rate: 16000})});
const mic = (level, ms) => { for (let i = 0; i < ms * 16 / 128; i++) tap.port.onmessage(
  {data: new Float32Array(128).fill(level)}); };
ctx.currentTime = 0; mic(0.001, 400);  // a quiet room, nothing playing
ctx.currentTime = 1; say(10000);  // a loud tenth of a second, then a long quiet stretch
for (let i = 0; i < 20; i++) say(300);
ctx.currentTime = 1.12; ctx.sources[0].onended?.();  // the loud one has played; it echoes on
mic(0.05, 80);
assert.equal(duck.gain.value, 1);
assert.ok(ctx.sources.every((s) => !s.stopped));
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_echo_handed_over_late_is_not_matched_with_what_plays_now():
    """A busy page hands over the loud chunk's echo half a second late, once a quiet one plays:
    compared with the quiet one it would sound like the user; it is skipped, and neither ducks
    nor stops it."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], duck = ctx.gains[0], tap = worklets[0];
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const say = (level) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level), sample_rate: 16000})});
const mic = (level, from, ms) => { for (let i = 1; i <= ms * 16 / 128; i++) tap.port.onmessage(
  {data: {samples: new Float32Array(128).fill(level), at: from + i * 128 / 16000}}); };
ctx.currentTime = 0.4; mic(0.001, 0, 400);  // a quiet room, nothing playing
ctx.currentTime = 1; say(10000);  // a loud tenth of a second, then a long quiet stretch
for (let i = 0; i < 20; i++) say(300);
ctx.currentTime = 1.6; ctx.sources[0].onended?.();
mic(0.05, 1, 80);  // its echo, captured while it played, handled at 1.6
assert.equal(duck.gain.value, 1);
assert.ok(ctx.sources.every((s) => !s.stopped));
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_speech_the_page_hands_over_late_reaches_live_but_stops_nothing():
    """A block handed over later than what played is kept for cannot be matched with it: a
    stalled page's speech reaches Live whole, and the reply plays on."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], tap = worklets[0];
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const mic = (level, from, ms) => { for (let i = 1; i <= ms * 16 / 128; i++) tap.port.onmessage(
  {data: {samples: new Float32Array(128).fill(level), at: from + i * 128 / 16000}}); };
ctx.currentTime = 0.4; mic(0.001, 0, 400);  // a quiet room, nothing playing
ctx.currentTime = 1;  // a reply, 1 to 7
for (let i = 0; i < 60; i++) sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})});
const audio = () => sockets[0].sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'audio');
const before = audio().length;
ctx.currentTime = 1.6; mic(0.3, 1.1, 288); mic(0.001, 1.388, 40);  // the room's sound flushes it
const pcm = audio().slice(before).flatMap((m) => [...new Int16Array(
  Uint8Array.from(Buffer.from(m.data, 'base64')).buffer)]);
const speech = pcm.filter((v) => v === 9830).length;  // 0.3 as PCM; the rest is the room's
const first = pcm.indexOf(9830);
assert.ok(speech === 288 * 16 && pcm.slice(first, first + speech).every((v) => v === 9830) &&
          pcm.every((v) => v === 9830 || v === 32), `the speech is sent whole: ${speech}`);
assert.ok(ctx.sources.every((s) => !s.stopped) && contexts[0].gains[0].gain.value === 1,
          'the reply plays on');
// Two short bursts with late audio between them are not one long enough to stop it.
const onTime = (level, from, ms) => {  // each block handled as it is captured
  for (let i = 1; i <= ms * 16 / 128; i++) {
    ctx.currentTime = from + i * 128 / 16000;
    tap.port.onmessage({data: {samples: new Float32Array(128).fill(level), at: ctx.currentTime}});
  }
};
onTime(0.001, 1.4, 400); onTime(0.3, 1.8, 192);
ctx.currentTime = 2.536; mic(0.001, 1.992, 384);  // handed over 160 ms late and more: skipped
onTime(0.3, 2.376, 72);
assert.ok(ctx.sources.every((s) => !s.stopped), 'two bursts, no stop');
// Stopped, the quiet that ends it is heard whole: a stretch the browser muted restarts it.
const acts = () => sockets[0].sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'talk_over')
  .map((m) => m.act);
onTime(0.001, 2.448, 400); onTime(0.3, 2.848, 300);
assert.equal(acts().at(-1), 'stop');
onTime(0.001, 3.148, 240);
const track = streams[0].getAudioTracks()[0];
track.muted = true; track.onmute(); ctx.currentTime = 3.548; track.muted = false;  // no blocks
track.onunmute();
ctx.currentTime = 3.56; mic(0, 3.492, 56);  // its last muted zeros, handed over after the unmute
onTime(0.001, 3.548, 280);  // under 300 ms of quiet heard since, with what it took to send
assert.equal(acts().at(-1), 'stop', 'not yet ended');
onTime(0.001, 3.828, 80);
assert.equal(acts().at(-1), 'ended');
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_late_captions_are_left_to_the_detector_and_the_echo_follows_the_volume():
    """With the phone's detector on, a late caption trims nothing; and the echo reference
    follows the volume the voice plays at, so a change mid-chunk does not make the restored
    voice duck itself. Along the way: openings held after a pause."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], duck = ctx.gains[0], tap = worklets[0];
const pcm = (level, n) => Buffer.from(new Int16Array(n).fill(level).buffer).toString('base64');
const say = (level, n = 1600) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: pcm(level, n), sample_rate: 16000})});
const playNow = (n) => { ctx.currentTime = ctx.sources.at(-n).startedAt + 0.01; };
const mic = (level, ms) => { for (let i = 0; i < ms * 16 / 128; i++) tap.port.onmessage(
  {data: new Float32Array(128).fill(level)}); };
ctx.currentTime = 0; mic(0.001, 400);
// A caption, with the phone's own detector on, trims nothing: it cannot tell a fresh reply
// from the cut one.
ctx.currentTime = 1; for (let i = 0; i < 10; i++) say(3000);
sockets[0].onmessage({data: JSON.stringify({type: 'user_speaking'})});
assert.ok(ctx.sources.slice(-10).every((s) => !s.stopped), 'a late caption trims nothing');
let count;
// An answer queued behind half a second of silence is not cut by the question still being
// finished while that silence plays.
ctx.currentTime = 3; for (let i = 0; i < 5; i++) say(0);
for (let i = 0; i < 5; i++) say(3000);
const answerAt = ctx.sources.at(-5).startedAt;
for (let t = answerAt - 0.5; t < answerAt + 0.07; t += 0.024) { ctx.currentTime = t; mic(0.2, 24); }
assert.ok(ctx.currentTime > answerAt, 'the answer is playing');
assert.ok(ctx.sources.slice(-5).every((s) => !s.stopped), 'and is not cut');
assert.equal(duck.gain.value, 0.2, 'only ducked while the user finishes');
mic(0.001, 320);
// The echo of Live's voice, learned at full volume.
const leak = (level) => 0.5 * level / 0x8000;  // a poor echo canceller
ctx.currentTime = 5; say(3000, 16000);  // one long second of voice
for (let t = 5; t < 5.5; t += 0.04) { ctx.currentTime = t; mic(leak(3000), 40); }
mic(0.4, 48); assert.equal(duck.gain.value, 0.2);  // a cough
ctx.currentTime = 6; say(3000, 16000);  // the next second is scheduled while ducked
ctx.currentTime = 6.1;  // and is playing when the cough proves to be nothing
mic(0.001, 200); assert.equal(duck.gain.value, 1, 'cough released');
ctx.currentTime = 6.3;  // the rest of that chunk plays at full volume: its echo is not the user
for (let t = 6.3; t < 6.7; t += 0.04) {
  ctx.currentTime = t; mic(leak(3000), 40);
  assert.equal(duck.gain.value, 1, 'restored voice does not duck itself');
}
// A question begun over the last of a reply and talked on through a second of its silence
// is not held against the next answer.
ctx.currentTime = 20; say(3000); for (let i = 0; i < 10; i++) say(0);
for (let i = 0; i < 3; i++) say(3000);
ctx.currentTime = 20.02; mic(0.2, 48);
for (let t = 20.1; t < 21.1; t += 0.024) { ctx.currentTime = t; mic(0.2, 24); }
ctx.currentTime = 21.15; mic(0.2, 24);  // 24 ms into the next answer
assert.ok(ctx.sources.slice(-3).every((s) => !s.stopped), 'the next answer plays');
mic(0.001, 400);
// After the cut reply has paused, a quick answer keeps its opening.
ctx.currentTime = 30; for (let i = 0; i < 5; i++) say(3000); playNow(5);
mic(0.2, 300); for (let i = 0; i < 4; i++) say(0); mic(0.001, 144);
count = ctx.sources.length; say(3000);  // held until the mic says the user has stopped
assert.equal(ctx.sources.length, count, 'held while the user may still be talking');
mic(0.001, 200);
assert.equal(ctx.sources.length, count + 1, 'the quick answer opens whole');
mic(0.001, 400);
// A paused sentence of the old reply resuming while the user talks on stays quiet.
ctx.currentTime = 35; for (let i = 0; i < 5; i++) say(3000); playNow(5);
mic(0.2, 300); for (let i = 0; i < 4; i++) say(0);
count = ctx.sources.length; say(3000); mic(0.2, 100);
for (let i = 0; i < 22; i++) say(3000);  // 2.2 s more of it while the user talks on
mic(0.2, 300);
assert.equal(ctx.sources.length, count, 'not while the user is talking');
mic(0.001, 400);
assert.equal(ctx.sources.length, count, 'nor once they stop');
mic(0.001, 400);
// A short pause, and the answer's first chunk before the mic has confirmed the quiet: kept,
// with the pauses inside it.
ctx.currentTime = 42; for (let i = 0; i < 5; i++) say(3000); playNow(5);
mic(0.2, 300); say(0); mic(0.001, 144);
count = ctx.sources.length;
say(3000); say(0, 800); say(3000);  // a word, 50 ms of silence, a word
mic(0.001, 300);
const answer = ctx.sources.slice(count);
assert.equal(answer.length, 3, 'the answer opens whole');
assert.ok(Math.abs(answer[2].startedAt - answer[0].startedAt - 0.15) < 1e-9, 'its pause kept');
mic(0.001, 400);
// An answer arriving in a burst while the quiet is being confirmed plays whole, and an empty
// chunk inside it costs nothing.
ctx.currentTime = 46; for (let i = 0; i < 5; i++) say(3000); playNow(5);
mic(0.2, 300); say(0); mic(0.001, 100);
count = ctx.sources.length;
for (let i = 0; i < 7; i++) { say(3000); if (i === 3) { say(0, 0); say(3000, 1601); } }
mic(0.001, 300);
assert.equal(ctx.sources.length, count + 7, 'the burst plays whole, past a bad chunk');
mic(0.001, 400);
// The old reply resuming just before a mute is not played by the mute.
ctx.currentTime = 50; for (let i = 0; i < 5; i++) say(3000); playNow(5);
mic(0.2, 300); say(0); count = ctx.sources.length; say(3000);
await document.getElementById('voice-mute').onclick();
assert.equal(ctx.sources.length, count, 'the mute plays nothing of it');
say(3000); assert.equal(ctx.sources.length, count, 'nor its next words');
await document.getElementById('voice-mute').onclick();
mic(0.001, 400);
// A short pause in the cut reply, then the user stops: the answer after it plays.
ctx.currentTime += 20; count = ctx.sources.length;
for (let i = 0; i < 5; i++) say(3000); playNow(5);
assert.equal(ctx.sources.length, count + 5, 'the reply to cut is queued');
mic(0.2, 300); assert.ok(ctx.sources.slice(-5).every((s) => s.stopped), 'and cut');
say(0); mic(0.001, 400);
count = ctx.sources.length; say(3000);
assert.equal(ctx.sources.length, count + 1, 'after a short pause too');
mic(0.001, 400);
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_gaps_stalls_and_a_muted_track_are_read_for_what_they_are():
    """A gap in the voice's audio is a pause; speech before a mic stall does not add to
    speech after it; zeros from a track the browser muted are not the user falling quiet; and
    each act the phone takes is reported with where in the mic stream it happened."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], tap = worklets[0], track = streams[0].getAudioTracks()[0];
let wall = 1e6; sandbox.Date = class extends Date { static now() { return wall; } };
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const say = (level) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level), sample_rate: 16000})});
const frames = (level, n) => { for (let i = 0; i < n * 3; i++) {  // n frames, 24 ms each
  tap.port.onmessage({data: new Float32Array(128).fill(level)}); wall += 8; } };
const playNow = (n) => { ctx.currentTime = ctx.sources.at(-n).startedAt + 0.01; };
ctx.currentTime = 0; frames(0.001, 20);
// The voice stops sending instead of sending silence; its answer comes 600 ms after the user.
for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12); frames(0.001, 15);  // stopped; the user finishes
wall += 600; let count = ctx.sources.length; say(3000);
assert.equal(ctx.sources.length, count + 1, 'the answer after a gap opens whole');
const acts = sockets[0].sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'talk_over');
assert.deepEqual(acts.map((m) => m.act), ['duck', 'stop', 'ended']);
assert.ok(acts.every((m) => Number.isInteger(m.mic_ms) && m.mic_ms > 0), 'each with its mic time');
// 192 ms of speech, a 3 s stall, 72 ms more: neither burst stops Live.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 8); wall += 3000; frames(0.2, 3); frames(0.001, 15);
assert.ok(ctx.sources.slice(-5).every((s) => !s.stopped), 'two short bursts across a stall');
// A browser-muted track: its zeros do not release a held reply.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12); say(0); frames(0.001, 2); count = ctx.sources.length; say(3000);  // held
track.muted = true; frames(0, 20);
assert.equal(ctx.sources.length, count, 'zeros from a muted track are not quiet');
track.muted = false;
frames(0.001, 20);
// Stopped, then the mic stalls: once it is heard again, its quiet ends the interruption.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12); wall += 3000; frames(0.001, 15); count = ctx.sources.length;
ctx.currentTime += 2; say(3000);  // past the 1.5 s window the user's finishing opened
assert.equal(ctx.sources.length, count + 1, 'a recovered mic reopens playback');
// After the user has finished, a delivery stall in the cut reply does not reopen it.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12);
for (let i = 0; i < 5; i++) { say(3000); frames(0.001, 3); }  // the reply comes on as they stop
count = ctx.sources.length; wall += 312; say(3000);
assert.equal(ctx.sources.length, count, 'a late chunk of the cut reply stays dropped');
frames(0.001, 80);
// A duck the stall undid is recorded as released.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 3); wall += 3000; frames(0.001, 2);
const last = sockets[0].sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'talk_over');
assert.deepEqual(last.slice(-2).map((m) => [m.act, 'late_ms' in m, 'mic_ms' in m]),
                 [['duck', true, true], ['release', false, false]], 'a reset carries no timing');
// mic_ms is mic.wav's clock: the audio that reached the server (none of what was dropped
// under backpressure) plus the batch still being gathered, and a new socket starts from zero.
frames(0.001, 20); ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
sockets[0].bufferedAmount = 1e9; frames(0.001, 20); frames(0.2, 2); frames(0.001, 8);
const blocked = sockets[0].sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'talk_over');
assert.ok(blocked.slice(-2).every((m) => !('mic_ms' in m)), 'no clock for audio never sent');
frames(0.001, 20); sockets[0].bufferedAmount = 0;
const sentBefore = sockets[0].sent.filter((m) => JSON.parse(m).action === 'audio').length;
frames(0.001, 5); frames(0.2, 2);
const dropped = sockets[0].sent.map((m) => JSON.parse(m));
assert.ok(dropped.filter((m) => m.action === 'audio').length > sentBefore, 'audio flows again');
const duck = dropped.filter((m) => m.action === 'talk_over').at(-1);
const lost = dropped.filter((m) => m.action === 'audio').reduce((n, m) => n + (m.lost_ms || 0), 0);
assert.ok(lost > 0 && duck.act === 'duck', 'a duck after a drop');
const upto = dropped.indexOf(duck);
const audio = dropped.slice(0, upto).filter((m) => m.action === 'audio');
const clock = audio.reduce((ms, m) => ms + Buffer.from(m.data, 'base64').length / 32, 0);
assert.ok(duck.mic_ms <= clock && clock - duck.mic_ms < 60,  // within the batch sent with it
          `on the recording's clock (${duck.mic_ms} vs ${clock})`);
frames(0.001, 30);
// A duck, then the socket drops before its batch is sent: the new recording gets neither
// that duck, nor a release for the reconnect, nor the old call's pending audio.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
for (let i = 0; i < 3; i++) tap.port.onmessage({data: new Float32Array(128).fill(0.3)});
tap.port.onmessage({data: new Float32Array(128).fill(0.3)});  // and part of a frame more
sockets[0].onclose({code: 1006}); [...timers].forEach((fn) => fn());
sockets.at(-1).onmessage({data: JSON.stringify({type: 'status', status: 'listening',
                                                frame_ms: 40, talk_over: 'phone'})});
const fresh = sockets.at(-1);
for (let i = 0; i < 5; i++) fresh.onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})}); playNow(5);
frames(0.001, 4);  // a quiet first batch on the new socket, with Live playing
const opening = fresh.sent.map((m) => JSON.parse(m));
assert.ok(!opening.some((m) => m.action === 'talk_over'),
          'no old marker, no reconnect release, no duck from an old partial frame');
const firstAudio = opening.find((m) => m.action === 'audio');
assert.ok(Buffer.from(firstAudio.data, 'base64').every((b, i) => i % 2 || Math.abs(
  Buffer.from(firstAudio.data, 'base64').readInt16LE(i)) < 100), 'no old speech in it');
for (let i = 0; i < 5; i++) fresh.onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})}); playNow(5);
frames(0.001, 10); frames(0.2, 2);
const first = fresh.sent.map((m) => JSON.parse(m)).find((m) => m.action === 'talk_over');
assert.equal(first.act, 'duck', 'the new recording starts with its own duck');
assert.ok(first && first.mic_ms < 1000, `a new socket's mic clock starts over (${first?.mic_ms})`);
// Stopped, the mic stalls, the user mutes: a delayed chunk of the old reply stays dropped.
frames(0.001, 20); ctx.currentTime += 10;
for (let i = 0; i < 5; i++) fresh.onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})});
playNow(5); frames(0.2, 12); wall += 3000;
await document.getElementById('voice-mute').onclick();
count = ctx.sources.length; fresh.onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})});
assert.equal(ctx.sources.length, count, 'a mute after a stall reopens nothing old');
await document.getElementById('voice-mute').onclick();
// A mute before the batch holding the triggering speech is sent: the marker has no clock.
frames(0.001, 20); ctx.currentTime += 10;
for (let i = 0; i < 5; i++) fresh.onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})});
playNow(5); frames(0.001, 1); tap.port.onmessage({data: new Float32Array(128).fill(0.3)});
tap.port.onmessage({data: new Float32Array(128).fill(0.3)});
tap.port.onmessage({data: new Float32Array(128).fill(0.3)});  // a frame of speech: a duck
await document.getElementById('voice-mute').onclick();
const told = fresh.sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'talk_over');
assert.deepEqual(told.slice(-2).map((m) => [m.act, 'mic_ms' in m, 'late_ms' in m]),
                 [['duck', false, true], ['release', false, false]],
                 'its speech never sent, and the mute placed nowhere, with no delay');
await document.getElementById('voice-mute').onclick();
// Ending the call right after a duck still tells it, before the stop.
frames(0.001, 20); ctx.currentTime += 10;
for (let i = 0; i < 5; i++) fresh.onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(3000), sample_rate: 16000})});
playNow(5); frames(0.001, 1);
for (let i = 0; i < 3; i++) tap.port.onmessage({data: new Float32Array(128).fill(0.3)});
document.getElementById('voice-start').onclick();  // ends the call
const end = fresh.sent.map((m) => JSON.parse(m)).slice(-2);
assert.deepEqual(end.map((m) => m.act || m.action), ['duck', 'stop'], 'told before the stop');
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_duck_is_placed_exactly_where_its_speech_ends_in_the_recording():
    """120 ms of quiet, then speech: the detector's first speech frame ends 144 ms into the
    mic stream, and that is the duck's mic_ms, told once its batch is sent."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], tap = worklets[0];
const tone = Buffer.from(new Int16Array(1600).fill(3000).buffer).toString('base64');
ctx.currentTime = 0;
for (let i = 0; i < 20; i++) sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone, sample_rate: 16000})});  // two seconds of Live
let cap = 0;  // the capture clock: each block stamped with when its last sample was captured
const block = (level) => tap.port.onmessage(
  {data: {samples: new Float32Array(128).fill(level), at: (cap += 128 / 16000)}});
for (let i = 0; i < 15; i++) block(0.001);  // 120 ms of quiet: three batches sent
for (let i = 0; i < 6; i++) block(0.3);  // speech, until its batch is sent
let duck = sockets[0].sent.map((m) => JSON.parse(m)).find((m) => m.action === 'talk_over');
assert.deepEqual(duck, {action: 'talk_over', act: 'duck', mic_ms: 144, late_ms: 0});
// (the page here keeps up: ctx.currentTime stays at 0, before every stamp)
// The same, with the page busy: the blocks are processed 100 ms after they were captured.
for (let i = 0; i < 40; i++) block(0.001);
ctx.currentTime = cap + 3 * 128 / 16000 + 0.1;  // the page handles its next blocks 100 ms late
for (let i = 0; i < 6; i++) block(0.3);
duck = sockets[0].sent.map((m) => JSON.parse(m)).filter((m) => m.action === 'talk_over').at(-1);
assert.ok(duck.act === 'duck' && Math.abs(duck.late_ms - 100) <= 10, `late by ${duck.late_ms}`);
// A partial frame of speech before a quick mute and unmute is not heard after it.
for (let i = 0; i < 40; i++) block(0.001);
await document.getElementById('voice-mute').onclick();  // a mute and unmute: frames start over
await document.getElementById('voice-mute').onclick();
const before = sockets[0].sent.length;
block(0.3); block(0.3);  // two thirds of a frame of speech
await document.getElementById('voice-mute').onclick();
await document.getElementById('voice-mute').onclick();
block(0.001); for (let i = 0; i < 10; i++) block(0.001);
assert.ok(!sockets[0].sent.slice(before).some((m) => JSON.parse(m).act === 'duck'),
          'no duck from speech before the mute');
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_real_worklet_stamps_capture_time_and_a_late_page_shows_its_delay():
    """lm-tap-at.js itself, on a render clock the test controls, its blocks handled 100 ms late
    from the first one on: the duck it causes says so."""
    worklet = (Path(__file__).resolve().parents[1] / "web" / "lm-tap-at.js").read_text()
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], tap = worklets[0];
let Processor; const scope = {sampleRate: 16000, currentTime: 0,
  AudioWorkletProcessor: class {
    constructor() { this.port = {postMessage: (m) => posted.push(m)}; }
  },
  registerProcessor: (name, cls) => { Processor = cls; }};
const posted = [], ends = [];  // what it posted; when each block's capture ended, by the test
vm.runInNewContext(""" + json.dumps(worklet) + r""", scope);
const processor = new Processor();
const render = (level) => {  // one render quantum, then the clock moves on
  processor.process([[new Float32Array(128).fill(level)]]); scope.currentTime += 128 / 16000;
  ends.push(scope.currentTime);
};
ctx.currentTime = 0;
const tone = Buffer.from(new Int16Array(1600).fill(3000).buffer).toString('base64');
for (let i = 0; i < 20; i++) sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone, sample_rate: 16000})});
for (let i = 0; i < 15; i++) render(0.001);
for (let i = 0; i < 6; i++) render(0.3);
posted.forEach((m, i) => {  // the page handles every block 100 ms after its capture
  ctx.currentTime = ends[i] + 0.1; tap.port.onmessage({data: m});
});
const duck = sockets[0].sent.map((m) => JSON.parse(m)).find((m) => m.action === 'talk_over');
assert.ok(duck.act === 'duck' && Math.abs(duck.late_ms - 100) <= 1, `late by ${duck.late_ms}`);
assert.equal(duck.mic_ms, 144);
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_server_without_the_stamped_worklet_gets_the_old_one():
    """A page loaded before a rollback finds no lm-tap-at.js, and taps the mic with lm-tap.js."""
    _run_live(r"""
missing.add('/lm-tap-at.js');
await document.getElementById('voice-start').onclick();
assert.equal(worklets[0].name, 'lm-tap');
assert.equal(sockets.length, 1);
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_reconnect_at_48khz_carries_no_old_speech_through_the_resampler():
    """At 48 kHz the mic is downsampled, and the filter keeps a little history: a new socket
    starts it afresh, so the new call's first quiet batch holds none of the old speech."""
    _run_live(r"""
Object.defineProperty(Context.prototype, 'sampleRate',
                      {get() { return 48000; }, set() {}, configurable: true});
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const tap = worklets[0];
const block = (level) => tap.port.onmessage({data: new Float32Array(128).fill(level)});
for (let i = 0; i < 40; i++) block(0.3);  // speech, sent in batches, the last partly gathered
sockets[0].onclose({code: 1006}); [...timers].forEach((fn) => fn());
sockets.at(-1).onmessage({data: JSON.stringify({type: 'status', status: 'listening',
                                                frame_ms: 40, talk_over: 'phone'})});
for (let i = 0; i < 30; i++) block(0);  // quiet
const first = sockets.at(-1).sent.map((m) => JSON.parse(m)).find((m) => m.action === 'audio');
const pcm = Buffer.from(first.data, 'base64');
let loudest = 0;
for (let i = 0; i < pcm.length; i += 2) loudest = Math.max(loudest, Math.abs(pcm.readInt16LE(i)));
assert.ok(loudest < 100, `old speech in the new call's first batch (${loudest})`);
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_what_is_held_across_a_mic_stall_is_not_replayed():
    """The phone stops capturing (suspended) while GPT-Live's audio keeps arriving. What was
    held for the user to finish is stale when the mic comes back: neither a long backlog nor
    a second's worth after a long stall plays, and no new hold starts until the mic returns.
    Mic input here ends on whole detector frames, so the limits, not speech, decide."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], tap = worklets[0];
let wall = 1e6; sandbox.Date = class extends Date { static now() { return wall; } };
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const say = (level) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level), sample_rate: 16000})});
const frames = (level, n) => { for (let i = 0; i < n * 3; i++) tap.port.onmessage(
  {data: new Float32Array(128).fill(level)}); };  // n frames of 384 samples
const playNow = (n) => { ctx.currentTime = ctx.sources.at(-n).startedAt + 0.01; };
ctx.currentTime = 0; frames(0.001, 20);
for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12); say(0);  // stopped; the reply pauses; then the mic stalls
let count = ctx.sources.length;
for (let i = 0; i < 50; i++) say(3000);  // five seconds arrive with no mic at all
say(0); for (let i = 0; i < 3; i++) say(3000);  // a pause in that backlog, then more of it
frames(0.001, 15);
assert.equal(ctx.sources.length, count, 'a long backlog is not played, nor its tail');
say(3000); assert.equal(ctx.sources.length, count, 'nor the first words after the mic returns');
// A second held, then a 30 s stall: stale.
ctx.currentTime += 10; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12); say(0); count = ctx.sources.length;
for (let i = 0; i < 10; i++) say(3000);
wall += 30000; say(0); for (let i = 0; i < 3; i++) say(3000);  // more after the deadline
frames(0.001, 15);
assert.equal(ctx.sources.length, count, 'nothing held across a long stall plays');
// A pause, then a 30 s stall with nothing held yet, then voice: the pause is stale too.
ctx.currentTime += 40; for (let i = 0; i < 5; i++) say(3000); playNow(5);
frames(0.2, 12); say(0); count = ctx.sources.length;
wall += 30000; for (let i = 0; i < 5; i++) say(3000);
frames(0.001, 15); say(3000);
assert.equal(ctx.sources.length, count, 'a pause from before the stall opens nothing');
// Held, then a stall with neither mic nor audio, then the mic returns quiet: nothing replays;
// nor does a mute in that state.
for (const end of ['mic', 'mute']) {
  ctx.currentTime += 40; for (let i = 0; i < 5; i++) say(3000); playNow(5);
  frames(0.2, 12); say(0); frames(0.001, 4); say(3000); say(3000);  // a held opening
  count = ctx.sources.length; wall += 30000;
  if (end === 'mic') frames(0.001, 15);
  else { await document.getElementById('voice-mute').onclick();
         await document.getElementById('voice-mute').onclick(); frames(0.001, 15); }
  assert.equal(ctx.sources.length, count, `nothing held before the stall plays (${end})`);
}
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_noise_mistaken_for_talking_drops_a_reply_for_seconds_at_most():
    """Whatever the mic hears after a stop, GPT-Live's voice plays again 4 s on: it does not
    talk over a speaking user, so a sound the detector cannot tell from speech (a strongly
    varying noise) cannot silence Live for longer."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening', frame_ms: 40,
                                            talk_over: 'phone'})});
const ctx = contexts[0], tap = worklets[0];
let wall = 1e6; sandbox.Date = class extends Date { static now() { return wall; } };
const tone = (level, n = 1600) =>
  Buffer.from(new Int16Array(n).fill(level).buffer).toString('base64');
const say = (level, n) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level, n), sample_rate: 16000})});
const frames = (level, n) => { for (let i = 0; i < n * 3; i++) tap.port.onmessage(
  {data: new Float32Array(128).fill(level)}); };
ctx.currentTime = 0; frames(0.001, 20);
for (let i = 0; i < 5; i++) say(3000); ctx.currentTime = ctx.sources.at(-5).startedAt + 0.01;
const noise = (n) => { for (let i = 0; i < n; i++) frames(i % 10 < 5 ? 0.3 : 0.12, 1); };
noise(12);  // stopped by a sound that swings like speech
let count = ctx.sources.length;
noise(80); say(3000);  // two seconds, the mic hearing it all along
assert.equal(ctx.sources.length, count, 'dropped while it may still be the user');
noise(95); say(3000);
assert.equal(ctx.sources.length, count + 1, 'played again 4 s on');
frames(0.001, 20);  // the noise stops
// An answer straddling the cutoff keeps its first words; a window opened by the noise
// subsiding still ends at the cutoff.
for (const end of ['straddle', 'window']) {
  ctx.currentTime += 20; for (let i = 0; i < 5; i++) say(3000);
  ctx.currentTime = ctx.sources.at(-5).startedAt + 0.01;
  noise(12); count = ctx.sources.length;  // stopped
  if (end === 'straddle') {
    noise(160); say(0); frames(0.001, 4); say(3000, 3200);  // near 4 s, held (0.2 s long)
    frames(0.001, 6); say(3000);  // past 4 s (0.1 s long)
    assert.equal(ctx.sources.length, count + 2, 'both chunks of the answer play');
    const [first, second] = ctx.sources.slice(-2);
    assert.ok(first.buffer.duration > second.buffer.duration && first.startedAt < second.startedAt,
              'the held words first');
    // Held as the mic crosses the cutoff, then the mic stalls: stale, so nothing plays.
    frames(0.001, 20); ctx.currentTime += 20; for (let i = 0; i < 5; i++) say(3000);
    ctx.currentTime = ctx.sources.at(-5).startedAt + 0.01;
    noise(12); noise(160); say(0); frames(0.001, 4); count = ctx.sources.length;
    say(3000); frames(0.001, 3);  // held, and past 4 s of listening
    wall += 3000; say(3000);  // the mic has been silent 3 s
    assert.equal(ctx.sources.length, count, 'nothing held across the stall plays');
    frames(0.3, 1); say(3000);  // the mic is back, the user talking: the old reply stays cut
    assert.equal(ctx.sources.length, count, 'nor the next chunk once the mic returns');
    frames(0.001, 20);
  } else {
    noise(150); frames(0.001, 15);  // the noise subsides at 3.6 s: a 1.5 s window opens
    frames(0.001, 2); say(3000);  // at 4.05 s
    assert.equal(ctx.sources.length, count + 1, 'the cutoff ends the window too');
  }
  frames(0.001, 20);
}
""")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_a_voice_with_its_own_interruption_event_is_left_to_it():
    """Gemini and OpenAI Realtime say when the user talks over them; the phone's own
    detector stays off, so it never drops the opening of their next reply."""
    _run_live(r"""
await document.getElementById('voice-start').onclick();
sockets[0].onmessage({data: JSON.stringify({type: 'status', status: 'listening'})});
const ctx = contexts[0], tap = worklets[0];
const tone = (level) => Buffer.from(new Int16Array(1600).fill(level).buffer).toString('base64');
const say = (level) => sockets[0].onmessage({data: JSON.stringify(
  {type: 'audio', data: tone(level), sample_rate: 24000})});
ctx.currentTime = 0;  // the voice is playing as the user talks
for (let i = 0; i < 10; i++) say(3000);
const block = (level, n) => { for (let i = 0; i < n; i++) tap.port.onmessage(
  {data: new Float32Array(128).fill(level)}); };
block(0.001, 60); block(0.2, 60);  // a quiet room, then the user talking loudly over it
assert.ok(ctx.sources.every((s) => !s.stopped) && ctx.gains[0].gain.value === 1);
sockets[0].onmessage({data: JSON.stringify({type: 'interrupted'})});
const count = ctx.sources.length; say(3000);
assert.equal(ctx.sources.length, count + 1);
""")
