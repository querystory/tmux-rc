import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../web/push.js", import.meta.url), "utf8").replace(/^export /gm, "");

// Boots the bell with the browser holding `held` (a subscription or null) under
// `permission`, the daemon answering subscribe POSTs from `answers` (true: ok), then taps
// it `taps` times. Returns the label after boot and after each tap, the requests sent and what was announced.
async function bell({ permission = "granted", held = true, answers = [true], taps = 1, grant = "granted", away, dropOnAsk = false, midSave, midUnsubscribe, pendingRead, stuck = false }) {
  const sent = [], said = [], listeners = {};
  let gate, answerRead;
  let sub = held ? { endpoint: "e1", toJSON: () => ({ endpoint: "e1" }), unsubscribe: async () => { if (stuck) throw new Error("stuck"); sub = null; return true; } } : null;
  const fresh = { endpoint: "e2", toJSON: () => ({ endpoint: "e2" }) };
  const button = { classList: { toggle() {} }, setAttribute() {} };
  const Notification = { permission, requestPermission: async () => { if (dropOnAsk) sub = null; return Notification.permission = grant; } };
  const ctx = {
    window: { PushManager: 1, Notification: 1 }, Notification, sessionStorage: null, crypto,
    URLSearchParams, Blob, matchMedia: () => ({ matches: true }), atob,
    Uint8Array, document: { hidden: false, addEventListener: (type, fn) => { listeners[type] = fn; } },
    navigator: { userAgent: "test", serviceWorker: { register: async () => {}, ready: Promise.resolve({
      pushManager: { getSubscription: async () => { const g = gate; gate = null; await g; return sub; }, subscribe: async () => (sub = fresh) } }) } },
    fetch: async (url) => {
      sent.push(url.replace("/api/push/", ""));
      if (url.endsWith("/unsubscribe")) await midUnsubscribe?.(() => { sub = null; }, listeners.visibilitychange);
      else if (url.endsWith("/subscribe") && sent.length > 1) await midSave?.(() => { sub = fresh; }, listeners.visibilitychange, answerRead);
      if (url.endsWith("config")) return { ok: true, json: async () => ({ public_key: "AAAA" }) };
      return { ok: url.endsWith("subscribe") && !url.endsWith("unsubscribe") ? answers.shift() ?? true : true };
    },
  };
  vm.runInNewContext(`${source}; globalThis.setupPush = setupPush;`, ctx);
  await ctx.setupPush(button, (text) => said.push(text));
  const labels = [button.title];
  if (away) { // the user leaves for the OS's settings, changes something there and comes back
    away(Notification, () => { sub = null; }, () => { sub = fresh; });
    await listeners.visibilitychange();
    labels.push(button.title);
  }
  if (pendingRead) { // a return whose read answers only once the tap is under way
    gate = new Promise((r) => { answerRead = r; });
    listeners.visibilitychange();
  }
  for (let i = 0; i < taps; i++) { await button.onclick(); labels.push(button.title); }
  return { labels, sent, said };
}

const OFF = "Notify me when a session needs me", ON = "Turn off notifications", REPAIR = "Reconnect notifications";

// Each case: what the bell is given, its label after boot and after each step, and the requests sent.
for (const [name, given, labels, sent] of [
  ["Off: the tap asks permission, subscribes and saves, then reads On",
    { permission: "default", held: false }, [OFF, ON], ["config", "subscribe"]],
  ["On: the boot re-post is acknowledged, and the tap turns notifications off",
    {}, [ON, OFF], ["subscribe", "unsubscribe"]],
  ["NeedsRepair: a failed boot re-post reads Reconnect, and the tap re-posts rather than unsubscribing",
    { answers: [false, false, true], taps: 2 }, [REPAIR, REPAIR, ON], ["subscribe", "subscribe", "subscribe"]],
  ["a first enable the daemon refuses leaves the subscription as NeedsRepair",
    { permission: "default", held: false, answers: [false] }, [OFF, REPAIR]],
  ["Orphaned: permission revoked in the OS reads Off, and the tap turns notifications back on", // reset in the OS, so it can be asked again
    { permission: "default" }, [OFF, ON], ["subscribe"]], // the held subscription is kept and saved, never unsubscribed
  ["a permission reset in the OS shows on return, and the tap replaces the subscription the browser dropped",
    { away: (n, drop) => { n.permission = "default"; drop(); } }, [ON, OFF, ON], ["subscribe", "config", "subscribe"]],
  ["Orphaned whose subscription the browser drops as permission returns subscribes afresh",
    { permission: "default", dropOnAsk: true }, [OFF, ON], ["config", "subscribe"]],
  ["a subscription replaced elsewhere and not yet saved shows Reconnect on return, not On",
    { away: (_n, _drop, replace) => replace() }, [ON, REPAIR, ON], ["subscribe", "subscribe"]], // the tap saves the replacement; nothing unsubscribes
  ["a subscription replaced while a save is out is not taken as saved",
    { answers: [false, true], midSave: async (replace, resume) => { replace(); await resume(); } }, [REPAIR, REPAIR]], // e1 was saved, e2 never was
  ["a return read still out when the tap starts cannot change what the tap saves",
    { answers: [false, true], pendingRead: true, midSave: async (replace, _resume, answerRead) => { replace(); answerRead(); await null; } },
    [REPAIR, REPAIR]], // e1 was saved; the e2 that read returned never was
  ["a browser that fails to unsubscribe after the daemon dropped it reads Reconnect, not On", { stuck: true }, [ON, REPAIR]],
]) test(name, async () => {
  const got = await bell(given);
  assert.deepEqual(got.labels, labels);
  if (sent) assert.deepEqual(got.sent, sent);
});

test("a return mid-tap leaves the tap acting on the subscription it started with", async () => {
  const { labels, said } = await bell({ midUnsubscribe: async (drop, resume) => { drop(); await resume(); } });
  assert.deepEqual(labels, [ON, OFF]);
  assert.equal(said.at(-1), "Notifications turned off");
});
