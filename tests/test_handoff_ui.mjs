import assert from "node:assert/strict";
import test from "node:test";
import { BRIEF_LIMIT, byteLabel, targetChoices, vendorSummary, setupHandoff } from "../web/m/handoff.js";

test("vendorSummary discloses explicit evidence kind and 3-vendor vs 2-vendor", () => {
  const codex = { label: "Codex", vendor: "OpenAI" };
  const d = vendorSummary("claude", codex, "daemon", "Google Gemini (gemini-3.1-flash-lite)", 84_000, "transcript");
  assert.match(d, /84 kB transcript/);
  assert.match(d, /Google Gemini/);
  assert.match(d, /Zero tokens are spent on the source account/);

  // Explicit "transcript" with 0 bytes still discloses transcript (never falsely says terminal capture)
  const z = vendorSummary("omp", codex, "daemon", "Google Gemini (gemini-3.1-flash-lite)", 0, "transcript");
  assert.match(z, /saved transcript/);

  const t = vendorSummary("omp", codex, "target", null, 4096, "screen");
  assert.match(t, /visible screen plus up to 2,000 scrollback rows, capped at 32,000 characters/);
  assert.match(t, /no third vendor/);
  assert.equal(byteLabel(1_500_000), "1.5 MB");
});

test("targetChoices marks unavailable PATH and missing signed-in accounts", () => {
  const options = {
    source_harness: "claude",
    targets: [
      { key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true, target_compact: true },
      { key: "omp", label: "omp", vendor: "Anthropic/OpenAI", binary: "omp", available: false, profiled: false, target_compact: false },
      { key: "gemini", label: "Gemini CLI", vendor: "Google", binary: "gemini", available: true, profiled: false, target_compact: false },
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
      for (const m of v.matchAll(/id="(hf-[a-z]+)"/g)) {
        const el = new El("input", m[1]);
        if (v.includes(`id="${m[1]}"`) && v.includes(`${m[1]}" class="acct-msg err" role="alert" hidden`)) {
          el.hidden = true;
        }
        this._ids[`#${m[1]}`] = el;
      }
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

test("fallback opens configure without sending, review enforces 10 kB limit, and exit sends agent_token", async () => {
  const { byId, dlg } = makeDom();
  const calls = [];
  const launched = [];

  const handoff = setupHandoff({
    request: async (url) => {
      calls.push(["GET", url]);
      return {
        source_harness: "claude",
        session_id: "sess-1",
        agent_token: "claude:4243:100",
        can_exit: true,
        evidence_kind: "transcript",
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
      if (url.endsWith("/move") && body.mode === "native") {
        const err = new Error("Codex's importer refused it");
        err.status = 409;
        err.detail = "Codex's importer refused it";
        throw err;
      }
      if (url.endsWith("/move")) return { pane_id: "%77", warning: "history not saved" };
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

  // Switch to Full transcript -> trigger failure -> fallback button appears; native sends agent_token
  box.querySelector('[data-mode="native"]').onclick();
  await box.querySelector("[data-native-go]").onclick();
  const nativeCall = calls.find((c) => c[0] === "POST" && c[1].endsWith("/move") && c[2].mode === "native");
  assert.equal(nativeCall[2].agent_token, "claude:4243:100");
  assert.match(box.innerHTML, /Fall back to AI Handoff/);

  // Tapping fallback MUST NOT send any network request — it opens AI Handoff config first
  const callsBeforeFallback = calls.length;
  box.querySelector("[data-fallback]").onclick();
  assert.equal(calls.length, callsBeforeFallback, "fallback alone must not send transcript");
  assert.match(box.innerHTML, /Google Gemini/);
  assert.match(box.innerHTML, /Build handoff brief/);

  // Explicit user confirmation builds the preview
  await box.querySelector("[data-preview]").onclick();
  const prevCall = calls.find((c) => c[0] === "POST" && c[1].endsWith("handoff/preview"));
  assert.equal(prevCall[2].agent_token, "claude:4243:100");
  assert.equal(prevCall[2].expected_evidence, "transcript");

  // Review enforces 10 kB UTF-8 byte cap (including leading-dash prefix)
  const area = box.querySelector("#hf-brief");
  const overEl = box.querySelector("#hf-over");
  const launchBtn = box.querySelector("[data-launch]");
  assert.match(area.value, /Fix valve\.py/);
  area.value = "-" + "x".repeat(BRIEF_LIMIT - 2);
  area.oninput();
  assert.equal(launchBtn.disabled, true);
  assert.equal(overEl.hidden, false);

  // Back under limit enables Start and launches
  area.value = "Handoff from Claude Code:\nKeep brass valve.";
  area.oninput();
  assert.equal(launchBtn.disabled, false);
  assert.equal(overEl.hidden, true);
  await launchBtn.onclick();

  const moveCall = calls.find((c) => c[0] === "POST" && c[1].endsWith("/move") && c[2].mode === "handoff");
  assert.ok(moveCall, "expected handoff move POST");
  assert.match(moveCall[2].brief, /Keep brass valve/);
  assert.equal(moveCall[2].agent_token, "claude:4243:100");
  assert.match(byId.get("move-what").textContent, /history not saved/);

  // Done screen sends agent_token on Exit
  await byId.get("move-choices").children[1].onclick();
  const exitCall = calls.find((c) => c[0] === "POST" && c[1].endsWith("/exit"));
  assert.ok(exitCall, "expected exit POST");
  assert.equal(exitCall[2].agent_token, "claude:4243:100");
  assert.deepEqual(launched, ["%77"]);
});

test("Codex to Claude native mode warns about truncation and stale open() is ignored", async () => {
  const { byId } = makeDom();
  let resolveSlow;
  const slowReq = new Promise((res) => { resolveSlow = res; });

  const handoff = setupHandoff({
    request: (url) => {
      if (url.includes("%251")) return slowReq;
      return Promise.resolve({
        source_harness: "codex",
        session_id: "sess-2",
        agent_token: "codex:7000:200",
        evidence_kind: "transcript",
        size: 120_000,
        cwd: "/srv/greenhouse",
        native_targets: ["claude"],
        daemon_vendor: "Google Gemini (gemini-3.1-flash-lite)",
        targets: [
          { key: "claude", label: "Claude Code", vendor: "Anthropic", binary: "claude", available: true, profiled: true, target_compact: true, launcher: null },
        ],
      });
    },
    post: async () => ({ ok: true }),
    accounts: {
      refresh: async () => true,
      moveTargets: () => [{ dir: "/home/u/.claude", name: "Claude", sub: "~/.claude" }],
      chip: (p) => p.name,
    },
    licon: () => "",
    notice: () => {},
    paneUrl: (id, sub) => `/api/panes/${encodeURIComponent(id)}/${sub}`,
    openLaunched: () => {},
    NO_TIMEOUT: 0,
  });

  // Start slow open for %1, then supersede with %2
  const p1 = handoff.open({ pane_id: "%1", birth: "1", tool: "claude", session: "old" });
  const p2 = handoff.open({ pane_id: "%2", birth: "2", tool: "codex", session: "new" });
  await p2;
  resolveSlow({
    source_harness: "claude",
    targets: [{ key: "omp", label: "Stale omp", vendor: "Other", binary: "omp", available: true, profiled: false, target_compact: false }],
  });
  await p1;

  // Choices must still belong to %2 (Claude Code), NOT %1 (Stale omp)
  assert.match(byId.get("move-choices").children[0].innerHTML, /Claude Code/);

  // Pick Claude Code -> switch to Full transcript -> verify Codex->Claude truncation warning
  await byId.get("move-choices").children[0].onclick();
  const box = byId.get("move-handoff");
  box.querySelector('[data-mode="native"]').onclick();
  assert.match(box.innerHTML, /A long conversation keeps its first request and the newest turns that fit/);
});

test("pending slow launch returns Go to new window and withholds Exit the old pane", async () => {
  const { byId } = makeDom();
  const handoff = setupHandoff({
    request: async () => ({
      source_harness: "omp",
      session_id: "",
      agent_token: "omp:7001:201",
      evidence_kind: "screen",
      size: 1200,
      cwd: "/srv/greenhouse",
      native_targets: [],
      daemon_vendor: "Google Gemini (gemini-3.1-flash-lite)",
      targets: [
        { key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true, target_compact: true, launcher: null },
      ],
    }),
    post: async (url) => {
      if (url.endsWith("handoff/preview")) {
        return { brief: "Handoff from omp:\nCheck vent", bytes: 28, source_turns: 0, used_screen: true, truncated: false, vendors: ["OpenAI"] };
      }
      return { pane_id: "%88", started: false, warning: "Codex is still starting" };
    },
    accounts: {
      refresh: async () => true,
      moveTargets: () => [{ dir: "/home/u/.codex", name: "Codex", sub: "~/.codex" }],
      chip: (p) => p.name,
    },
    licon: () => "",
    notice: () => {},
    paneUrl: (id, sub) => `/api/panes/${encodeURIComponent(id)}/${sub}`,
    openLaunched: () => {},
    NO_TIMEOUT: 0,
  });

  await handoff.open({ pane_id: "%9", birth: "4242", tool: "omp", session: "work" });
  await byId.get("move-choices").children[0].onclick();
  const box = byId.get("move-handoff");
  await box.querySelector("[data-preview]").onclick();
  await box.querySelector("[data-launch]").onclick();

  assert.equal(byId.get("move-title").textContent, "Starting Codex");
  const choices = byId.get("move-choices").children;
  assert.equal(choices.length, 1);
  assert.match(choices[0].innerHTML, /Go to the new window/);
  assert.match(byId.get("move-what").textContent, /Codex is still starting/);
});

test("unsupported source harness (can_exit=false) hides Exit the old pane even when started", async () => {
  const { byId } = makeDom();
  const handoff = setupHandoff({
    request: async () => ({
      source_harness: "omp",
      session_id: "",
      agent_token: "omp:7002:202",
      can_exit: false,
      evidence_kind: "screen",
      size: 1200,
      cwd: "/srv/greenhouse",
      native_targets: [],
      daemon_vendor: "Google Gemini (gemini-3.1-flash-lite)",
      targets: [
        { key: "codex", label: "Codex", vendor: "OpenAI", binary: "codex", available: true, profiled: true, target_compact: true, launcher: null },
      ],
    }),
    post: async (url) => {
      if (url.endsWith("handoff/preview")) {
        return { brief: "Handoff from omp:\nCheck vent", bytes: 28, source_turns: 0, used_screen: true, truncated: false, vendors: ["OpenAI"] };
      }
      return { pane_id: "%89", started: true };
    },
    accounts: {
      refresh: async () => true,
      moveTargets: () => [{ dir: "/home/u/.codex", name: "Codex", sub: "~/.codex" }],
      chip: (p) => p.name,
    },
    licon: () => "",
    notice: () => {},
    paneUrl: (id, sub) => `/api/panes/${encodeURIComponent(id)}/${sub}`,
    openLaunched: () => {},
    NO_TIMEOUT: 0,
  });

  await handoff.open({ pane_id: "%9", birth: "4242", tool: "omp", session: "work" });
  await byId.get("move-choices").children[0].onclick();
  const box = byId.get("move-handoff");
  await box.querySelector("[data-preview]").onclick();
  await box.querySelector("[data-launch]").onclick();

  assert.equal(byId.get("move-title").textContent, "Moved to Codex");
  const choices = byId.get("move-choices").children;
  assert.equal(choices.length, 1);
  assert.match(choices[0].innerHTML, /Go to the new window/);
  assert.match(byId.get("move-what").textContent, /Close the old window manually/);
});
