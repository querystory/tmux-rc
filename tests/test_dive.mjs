// Where Dive's picture sits, and which desktop point a finger on it means (web/m/dive.js).
import assert from "node:assert/strict";
import { test } from "node:test";
import { fitted } from "../web/m/dive.js";
import { demo, demoTest, edit } from "./helpers/demo.mjs";

const DESK = { w: 1120, h: 700 }, PHONE = { w: 390, h: 390 };

test("following a point near an edge never shows past the desktop's own edge", () => {
  const view = fitted({ scale: 390 / 440, x: 10, y: 690 }, PHONE, DESK);
  assert.deepEqual([view.x, view.y], [220, 480]); // half a view in from each edge it is near
});

test("zoomed all the way out, the whole desktop shows, centered", () => {
  const view = fitted({ scale: 0, x: 0, y: 0 }, PHONE, DESK);
  assert.deepEqual(view, { scale: 390 / 1120, x: 560, y: 350 });
});

// A phone's Dive on a stubbed socket: `sent` is what it told the daemon, `daemon` speaks to it.
async function dived(api) {
  const sent = [];
  let daemon;
  const socket = (ws) => { daemon = ws; ws.onMessage((m) => sent.push(JSON.parse(m))); ws.send(JSON.stringify({ type: "status", status: "listening", frame_ms: 40 })); };
  const page = await api.open(demo.PHONE, "light", "", socket, async (p) => {
    await p.addInitScript(() => { navigator.mediaDevices.getUserMedia = async () => new AudioContext().createMediaStreamDestination().stream; });
    await edit(p, "**/api/version", (v) => { Object.assign(v, { live_enabled: true, live_models: [{ label: "GPT-Live 1.2", hint: "" }], dive: { unavailable: null } }); });
  });
  await demo.start(page, "voice");
  assert.ok(await page.locator("#voice-dialog #launch-kind").isVisible());
  await page.getByText("Dive", { exact: true }).click();
  await page.waitForFunction(() => /Listening/.test(document.querySelector("#voice-status").textContent));
  const say = (message) => daemon.send(JSON.stringify(message));
  const frame = async (n, color) => ({ type: "dive_frame", n, jpeg: await page.evaluate((color) => {
    const c = new OffscreenCanvas(1120, 700), pen = c.getContext("2d"); pen.fillStyle = color; pen.fillRect(0, 0, 1120, 700);
    return c.convertToBlob({ type: "image/jpeg" }).then((b) => b.arrayBuffer()).then((b) => btoa(String.fromCharCode(...new Uint8Array(b))));
  }, color) });
  say(await frame(7, "#000"));
  await page.waitForFunction(() => document.querySelector("#dive canvas").width === 1120);
  const told = async (action, n = 1) => { // once it has all come over the socket
    for (let i = 0; i < 50 && sent.filter((m) => m.action === action).length < n; i++) await page.waitForTimeout(50);
    return sent.filter((m) => m.action === action);
  };
  return { page, say, told, frame };
}

demoTest("a phone sees where Dive acts, answers its card, takes over with a finger, and stops it", async (api) => {
  const { page, say, told, frame } = await dived(api);
  assert.equal((await told("dive_seen")).length, 1); // so the next picture may come
  assert.ok(await page.locator("#voice-dialog #launch-kind").isHidden()); // the picture gets its room
  say({ type: "dive_at", x: 1000, y: 600, press: true });
  const stage = page.locator("#dive"), box = await stage.boundingBox();
  const seen = async () => { const p = await page.locator(".dive-pointer").boundingBox(); return p.x >= box.x && p.x + p.width <= box.x + box.width && p.y >= box.y && p.y + p.height <= box.y + box.height; };
  await page.waitForFunction(() => !document.querySelector(".dive-pointer").hidden);
  assert.ok(await seen());

  say({ type: "dive_ask", id: "a", did: "Merge both", to: "refunds · shop-api", asks: "Merge both?", words: "Merge both", request: "POST /x" });
  await page.waitForFunction(() => /POST \/x/.test(document.querySelector(".dive-ask").textContent)); // its words may not say what it does
  say({ type: "dive_ask", id: "a", did: "Send", to: "refunds · shop-api", asks: "Merge both?", plain: true, words: "line\n".repeat(90), request: "POST /x" });
  await page.waitForFunction(() => /line/.test(document.querySelector(".dive-ask").textContent));
  // Who gets it and what it asked lead.
  const card = await page.locator(".dive-ask").innerText();
  assert.match(card, /^Allow this for refunds · shop-api\?\nIt asks: Merge both\?\nButton: Send\nSends: line/);
  assert.doesNotMatch(card, /POST/); // said in words above
  assert.equal((await told("dive_shown")).at(-1).id, "a");
  await page.locator(".dive-ask").hover();
  await page.mouse.wheel(0, 200); // reads on in a long card, and is no scroll of the desktop
  await page.waitForFunction(() => document.querySelector(".dive-ask").scrollTop > 0);
  assert.equal((await told("dive_hand", 0)).length, 0);
  await page.locator(".dive-ask").getByText("Cancel", { exact: true }).click();
  assert.deepEqual(await told("dive_answer"), [{ action: "dive_answer", id: "a", ok: false }]);
  assert.ok(await page.locator(".dive-ask").isHidden());

  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.down();
  say(await frame(8, "#fff")); // drawn while the finger is down
  await page.waitForFunction(() => document.querySelector("#dive canvas").getContext("2d").getImageData(400, 400, 1, 1).data[0] > 200);
  await page.mouse.up();
  const [tap] = await told("dive_hand");
  assert.ok(Math.abs(tap.x - (1120 - 220)) < 30, JSON.stringify(tap)); // the zoomed view's middle, not the picture's
  assert.equal(tap.by, undefined);
  assert.equal(tap.n, 7); // the picture it was made on

  await page.locator("#voice-dialog").press("Escape");
  assert.equal((await told("stop", 0)).length, 0);
  await page.locator("#voice-dialog").press("Escape");
  await page.waitForFunction(() => document.querySelector("#dive").hidden);
  assert.equal((await told("stop")).length, 1);
});
