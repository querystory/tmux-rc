import assert from "node:assert/strict";
import test from "node:test";
import { byteLabel, targetChoices, vendorSummary, setupHandoff } from "../web/m/handoff.js";

test("vendorSummary discloses 3-vendor daemon vs 2-vendor target-only clearly", () => {
  const codex = { label: "Codex", vendor: "OpenAI" };
  const d = vendorSummary("claude", codex, "daemon", "Google Gemini (gemini-3.1-flash-lite)", 84_000);
  assert.match(d, /84 kB transcript/);
  assert.match(d, /Google Gemini/);
  assert.match(d, /Zero tokens are spent on the source account/);

  const t = vendorSummary("omp", codex, "target", null, 0);
  assert.match(t, /terminal capture/);
  assert.match(t, /no third vendor/);
  assert.equal(byteLabel(1_500_000), "1.5 MB");
});

test("targetChoices marks unavailable PATH and missing signed-in accounts", () => {
  const options = {
    source_harness: "claude",
    targets: [
      { key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true, target_compact: true },
      { key: "omp", label: "omp", vendor: "Anthropic/OpenAI", binary: "omp", available: false, profiled: false, target_compact: false },
      { key: "gemini", label: "Gemini CLI", vendor: "Google", binary: "gemini", available: true, profiled: false, target_compact: true },
    ],
  };
  const none = targetChoices(options, () => [], "%1");
  assert.equal(none[0].disabled, true);
  assert.match(none[0].reason, /No signed-in Codex account/);
  assert.equal(none[1].disabled, true);
  assert.match(none[1].reason, /omp not on PATH/);
  assert.equal(none[2].disabled, false);

  const some = targetChoices(options, () => [{ dir: "/home/u/.codex", name: "Work", sub: "~/.codex" }], "%1");
  assert.equal(some[0].disabled, false);
  assert.equal(some[0].accounts.length, 1);
});

// Minimal DOM stub matching the few elements setupHandoff uses.
function makeDom() {
  const byId = new Map();
  class El {
    constructor(tag = "div", id = "") {
      this.tagName = tag.toUpperCase();
      this.id = id;
      this.hidden = false;
      this.inert = false;
      this.disabled = false;
      this.value = "";
      this.textContent = "";
      this.dataset = {};
      this.children = [];
      this.listeners = {};
      this._html = "";
      if (id) byId.set(id, this);
    }
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
    dispatch(ev) { (this.listeners[ev] || []).forEach((fn) => fn()); }
    after(child) { this._after = child; if (child.id) byId.set(child.id, child); }
    replaceChildren(...kids) { this.children = kids; }
    showModal() { this.open = true; }
    close() { this.open = false; this.dispatch("close"); }
    focus() {}
    get firstElementChild() { return this.children[0] || null; }
    set innerHTML(v) {
      this._html = v;
      this._buttons = {};
      for (const m of v.matchAll(/data-(mode|comp)="([^"]+)"/g)) {
        const b = new El("button"); b.dataset[m[1]] = m[2];
        this._buttons[`[data-${m[1]}="${m[2]}"]`] = b;
      }
      for (const attr of ["back", "preview", "native-go", "fallback", "rebuild", "launch"]) {
        if (v.includes(`data-${attr}`)) this._buttons[`[data-${attr}]`] = new El("button");
      }
      this._ids = {};
      for (const m of v.matchAll(/id="(hf-[a-z]+)"/g)) this._ids[`#${m[1]}`] = new El("input", m[1]);
    }
    get innerHTML() { return this._html; }
    querySelector(sel) {
      if (sel === "small") return (this._small ||= new El("small"));
      return this._buttons?.[sel] || this._ids?.[sel] || null;
    }
    querySelectorAll(sel) {
      if (sel === "[data-mode]") return Object.entries(this._buttons || {}).filter(([k]) => k.startsWith("[data-mode=")).map(([, v]) => v);
      if (sel === "[data-comp]") return Object.entries(this._buttons || {}).filter(([k]) => k.startsWith("[data-comp=")).map(([, v]) => v);
      return [];
    }
  }
  const dlg = new El("dialog", "move-dialog");
  new El("h2", "move-title");
  new El("p", "move-what");
  new El("div", "move-choices");
  globalThis.document = {
    getElementById: (id) => byId.get(id) || null,
    createElement: (tag) => new El(tag),
  };
  return { byId, dlg };
}

test("setupHandoff flows through AI Handoff edit+launch and native-fail fallback", async () => {
  const { byId, dlg } = makeDom();
  const calls = [];
  let failNative = true;
  const launched = [];

  const handoff = setupHandoff({
    request: async (url) => {
      calls.push(["GET", url]);
      return {
        source_harness: "claude",
        session_id: "sess-1",
        size: 64_000,
        cwd: "/srv/greenhouse",
        native_targets: ["codex"],
        daemon_vendor: "Google Gemini (gemini-3.1-flash-lite)",
        targets: [
          { key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true, target_compact: true, launcher: null },
        ],
      };
    },
    post: async (url, body) => {
      calls.push(["POST", url, body]);
      if (url.endsWith("handoff/preview")) {
        return {
          brief: "Handoff from Claude Code:\nFix valve.py",
          bytes: 38,
          source_turns: 14,
          used_screen: false,
          truncated: false,
          vendors: ["Anthropic", "Google Gemini", "OpenAI"],
        };
      }
      if (url.endsWith("/move") && body.mode === "native" && failNative) {
        const err = new Error("Codex's importer refused it");
        err.status = 409;
        err.detail = "Codex's importer refused it";
        throw err;
      }
      if (url.endsWith("/move")) return { pane_id: "%77" };
      return { ok: true };
    },
    accounts: {
      refresh: async () => true,
      moveTargets: () => [{ dir: "/home/u/.codex", name: "Codex", sub: "~/.codex" }],
      chip: (p) => p.name,
    },
    licon: () => "",
    notice: () => {},
    paneUrl: (id, sub) => `/api/panes/${encodeURIComponent(id)}/${sub}`,
    openLaunched: (id) => launched.push(id),
    NO_TIMEOUT: 0,
  });

  await handoff.open({ pane_id: "%9", birth: "4242", tool: "claude", session: "work" });
  assert.equal(dlg.open, true);

  // Pick Codex -> defaults to AI Handoff
  await byId.get("move-choices").children[0].onclick();
  const box = byId.get("move-handoff");
  assert.equal(box.hidden, false);
  assert.match(box.innerHTML, /Build handoff brief/);

  // Switch to Full transcript -> trigger failure -> verify one-tap fallback button appears
  box.querySelector('[data-mode="native"]').onclick();
  await box.querySelector("[data-native-go]").onclick();
  assert.match(box.innerHTML, /Fall back to AI Handoff/);

  // Tap fallback -> builds preview -> edit brief -> launch
  await box.querySelector("[data-fallback]").onclick();
  const area = box.querySelector("#hf-brief");
  assert.match(area.value, /Fix valve\.py/);
  area.value += "\nKeep brass valve.";
  area.oninput();
  await box.querySelector("[data-launch]").onclick();

  const moveCall = calls.find((c) => c[0] === "POST" && c[1].endsWith("/move") && c[2].mode === "handoff");
  assert.ok(moveCall, "expected handoff move POST");
  assert.match(moveCall[2].brief, /Keep brass valve/);

  // Done screen offers Go to new window & Exit old pane
  await byId.get("move-choices").children[1].onclick();
  const exitCall = calls.find((c) => c[0] === "POST" && c[1].endsWith("/exit"));
  assert.ok(exitCall, "expected exit POST");
  assert.deepEqual(launched, ["%77"]);
});
