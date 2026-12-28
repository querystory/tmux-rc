import assert from "node:assert/strict";
import { test } from "node:test";
import { sendBlock } from "../web/m/composer.js";

test("a draft that can go has no reason", () => {
  assert.equal(sendBlock({ empty: false }), "");
});

test("each block names its reason, an in-flight send first", () => {
  assert.match(sendBlock({ sending: new Set(["%1"]), pane: "%1", available: false, empty: true }), /sending/);
  assert.match(sendBlock({ available: false, online: false, empty: false }), /Reconnecting/);
  assert.match(sendBlock({ available: false, empty: false }), /not available/);
  assert.match(sendBlock({ empty: true }), /Nothing to send/);
  assert.match(sendBlock({ secret: true, empty: true }), /password/);
});

test("a send in flight blocks only its own pane", () => {
  const sending = new Set(["%1"]);
  assert.match(sendBlock({ sending, pane: "%1", empty: false }), /sending/);
  assert.equal(sendBlock({ sending, pane: "%2", empty: false }), "");
});
