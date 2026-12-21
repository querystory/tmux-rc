import assert from "node:assert/strict";
import { test } from "node:test";
import { sendIntent, snoozeIntent, movedOn, pageMoved } from "../web/m/pane-model.js";

const panes = [{ pane_id: "%1", tool: "claude" }, { pane_id: "%2", tool: null }, { pane_id: "%3", tool: "codex" },
  { pane_id: "%4", tool: "constructor" }, { pane_id: "%5", tool: ["claude"] }];
const ask = (text, pane = "%1", intent = "send") => sendIntent({ intent, pane, text }, panes);

test("a line to an agent pane is asked, trimmed", () => {
  assert.deepEqual(ask(" merge #12 "), { pane: panes[0], text: "merge #12", asked: undefined, birth: undefined, changed: "" });
  assert.equal(ask("merge #12", "%3").pane, panes[2]);
  assert.equal(ask("é".repeat(500)).text.length, 500);
});

test("anything else is dropped", () => {
  assert.equal(ask("merge #12", "%2"), null); // a plain shell would run it
  assert.equal(ask("merge #12", "%4"), null); // every object's word, no agent's name
  assert.equal(ask("merge #12", "%5"), null); // not a name at all
  assert.equal(ask("merge #12", "%9"), null); // not in the feed
  assert.equal(ask("merge #12", "%1", "keys"), null);
  for (const bad of ["merge\n#12", "rm -rf /\r", "\u001b[2J", "ok‮", "a\u0000", "é".repeat(501), "  ", 12, null, undefined])
    assert.equal(ask(bad), null, JSON.stringify(bad));
  assert.equal(sendIntent(undefined, panes), null);
});

test("a page that names the question it was made for learns it is no longer asked", () => {
  const changed = (asked, prompt, waiting = !!prompt) => sendIntent({ intent: "send", pane: "%1", text: "yes", asked }, [{ ...panes[0], activity: waiting ? "waiting" : "idle", question: prompt && { prompt } }]).changed;
  assert.equal(changed("Merge?", "Merge?"), "");
  assert.match(changed("Merge?", "Delete the branch?"), /^Its question has changed/);
  assert.match(changed("Merge?", null), /^It has stopped asking/); // answered since
  assert.match(changed("", "Delete the branch?"), /^Its question has changed/); // asked nothing then
  assert.equal(changed("", null), "");
  const born = (birth) => sendIntent({ intent: "send", pane: "%1", text: "yes", asked: "", birth }, [{ ...panes[0], birth: "77" }]).changed;
  assert.equal(born("77"), "");
  assert.equal(born(""), ""); // the page could not say
  assert.match(born("12"), /^Another session/); // its id went to another pane
});

test("a pane that is gone has moved on, as has one asking nothing now", () => {
  assert.match(movedOn(undefined, { asked: "Merge?" }), /^It is gone/);
  assert.match(movedOn({ ...panes[0], activity: "running" }, { asked: "Merge?", birth: "" }), /^It has stopped asking/); // answered, now at work
  assert.equal(movedOn({ ...panes[0], activity: "waiting", question: { prompt: "Merge?" } }, { asked: "Merge?" }), "");
});

test("a page's pane moved on: a missing one once its machine listed its panes, an unread one by its process only", () => {
  const w = { asked: "Merge?", birth: "7" }, read = { ...panes[0], birth: "7", parsed_at: 1, activity: "waiting", question: { prompt: "Merge?" } };
  assert.equal(pageMoved(w, undefined, false), false); // its machine is reconnecting
  assert.equal(pageMoved(w, undefined, true), true);
  assert.equal(pageMoved(w, read, true), false);
  assert.equal(pageMoved(w, { ...read, activity: "running", question: null }, true), true);
  const unread = { ...panes[0], birth: "7" }; // no question yet, as it has not been read
  assert.equal(pageMoved(w, unread, true), false);
  assert.equal(pageMoved(w, { ...unread, birth: "8" }, true), true); // another process in it
  const failed = { ...read, activity: "unknown", question: null }; // a read that gave up
  assert.equal(pageMoved(w, failed, true), false);
  assert.equal(pageMoved(w, { ...failed, birth: "8" }, true), true);
  const ask = { ...w, ask: "a1" }; // the same words, a new question by the watcher's id
  assert.equal(pageMoved(ask, { ...read, ask_id: "a1" }, true), false);
  assert.equal(pageMoved(ask, { ...read, ask_id: "b2" }, true), true);
  const offer = { asked: "", birth: "7", ask: "o1" }, offered = { ...read, question: null, ask_id: "o1" }; // no question, an offer
  assert.equal(pageMoved(offer, offered, true), false);
  assert.equal(pageMoved(offer, { ...offered, activity: "idle", ask_id: undefined }, true), true); // taken
  assert.equal(pageMoved({ asked: "", birth: "7" }, { ...offered, activity: "idle", ask_id: undefined }, true), false); // never waited
});

test("a page's snooze opens only on the question it showed", () => {
  const waiting = { pane_id: "%1", tool: "claude", activity: "waiting", birth: "7", parsed_at: 1, ask_id: "a", question: { prompt: "Merge?" } };
  const seen = { snooze: "%1", asked: "Merge?", birth: "7", ask: "a" };
  assert.equal(snoozeIntent(seen, [waiting]), waiting);
  assert.equal(snoozeIntent(seen, [{ ...waiting, ask_id: "b", question: { prompt: "Deploy?" } }]), null);
  assert.equal(snoozeIntent(seen, [{ ...waiting, ask_id: "b" }]), null); // same words, a new question
  assert.equal(snoozeIntent({ snooze: "%1" }, [waiting]), null); // a page must say what it showed
  assert.equal(snoozeIntent({ snooze: "%1", birth: "7", ask: "a" }, [waiting]), null); // and its words
  assert.equal(snoozeIntent(seen, [{ ...waiting, birth: "8" }]), null);
  assert.equal(snoozeIntent(seen, [{ ...waiting, activity: "idle", question: null }]), null);
  assert.equal(snoozeIntent({ ...seen, snooze: "%2" }, [waiting]), null);
});
