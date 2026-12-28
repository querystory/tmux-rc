// The demo's Chromium starts off the session bus (a desktop portal leak, see _shell in
// openbus/scratch_sidecars.py), with the rest of the environment as it was. Needs the
// Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("the demo browser launches off the session bus", { skip: !demo && "no Playwright" }, async () => {
  const saved = { ...process.env };
  Object.assign(process.env, { DBUS_SESSION_BUS_ADDRESS: "unix:path=/inherited", TMUXRC_KEPT: "1" });
  demo.chromium.launch = async (options) => options; // shadows the prototype's: no browser
  try {
    const { env } = await demo.launch();
    assert.equal(env.DBUS_SESSION_BUS_ADDRESS, "disabled:");
    assert.equal(env.TMUXRC_KEPT, "1");
    assert.equal(process.env.DBUS_SESSION_BUS_ADDRESS, "unix:path=/inherited"); // only the child's
  } finally {
    delete demo.chromium.launch;
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});
