import assert from "node:assert/strict";
import { test } from "node:test";
import { catchUp, CATCH_UP_GRACE } from "../web/m/pane-model.js";

const now = 1_800_000_000_000, at = now - 120_000; // tapped two minutes ago
const pane = (over) => ({ pane_id: "%9", tool: "claude", activity: "running", state_since: at / 1000 + 5, ...over });
const state = (run, panes = [pane()], ms = now) => catchUp(run, panes, ms).state;

test("untapped, the button is Catch up", () => {
  assert.deepEqual(catchUp(null, []), { state: "idle", label: "Catch up" });
});

test("from the tap until its page lands, it is catching up", () => {
  assert.equal(catchUp({ at }, []).label, "Catching up…"); // the request still in flight
  assert.equal(state({ at, pane: "%9" }), "working");
  // idle since before the tap: the fresh agent has not been read yet
  assert.equal(state({ at, pane: "%9" }, [pane({ activity: "idle", state_since: at / 1000 - 600 })]), "working");
  // idle at its prompt while its subagents draw the page
  assert.equal(state({ at, pane: "%9" }, [pane({ activity: "idle", agents: 1 })]), "working");
});

test("its page landing makes it ready, however its session reads", () => {
  assert.deepEqual(catchUp({ at, pane: "%9", ready: true }, []), { state: "ready", label: "Catch up ready" });
});

test("quiet since the tap, it waits out a scratch scan before it says stopped", () => {
  const quiet = pane({ activity: "idle", state_since: now / 1000 - CATCH_UP_GRACE + 5 });
  assert.equal(state({ at, pane: "%9" }, [quiet]), "working");
  const s = catchUp({ at, pane: "%9" }, [quiet], now + 10_000);
  assert.equal(s.state, "stopped");
  assert.match(s.why, /without a page/);
});

test("its session closing, or the tap refused, stops it with the reason", () => {
  assert.match(catchUp({ t: at, at, pane: "%9" }, [], now).why, /closed/);
  assert.deepEqual(catchUp({ error: "It could not start: no agent" }, []),
                   { state: "stopped", label: "Catch up stopped", why: "It could not start: no agent" });
});

test("its session asking something says so", () => {
  assert.equal(state({ at, pane: "%9" }, [pane({ activity: "waiting", waiting_on: "user" })]), "asks");
  assert.equal(state({ at, pane: "%9" }, [pane({ activity: "waiting", waiting_on: "external" })]), "working");
});

test("a session not listed yet is given the launch grace from the tap before it counts as closed", () => {
  assert.equal(state({ t: now - 5000, at: 0, pane: "%9" }, []), "working"); // a run another tab started
  assert.equal(state({ t: now - 60_000, at, pane: "%9" }, []), "stopped");
});

test("a run joined after it went quiet stops, however late the tap", () => {
  const quiet = pane({ activity: "idle", state_since: now / 1000 - 40 });
  assert.equal(state({ t: now, at: now - 100_000, pane: "%9" }, [quiet]), "stopped");
  // the card of the process it replaced, quiet since before the run was asked for: still working
  assert.equal(state({ t: now, at: now - 30_000, pane: "%9" }, [quiet]), "working");
});

test("the card of the process a fresh run replaced says nothing of the run", () => {
  const old = pane({ activity: "waiting", waiting_on: "user", birth: "100" });
  assert.equal(state({ t: now, at, pane: "%9", birth: "200" }, [old]), "working");
  assert.equal(state({ t: now, at, pane: "%9", birth: "200" }, [{ ...old, birth: "200" }]), "asks");
});
