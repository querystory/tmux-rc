import assert from "node:assert/strict";
import { test } from "node:test";
import { linkifyText, renderCapture, renderCaptureLines } from "../web/terminal.js";

const hrefs = (html) => [...html.matchAll(/href="([^"]*)"/g)].map((m) => m[1]);

test("trailing sentence punctuation stays outside the link, exactly once", () => {
  for (const [text, href] of [
    ["see https://example.com/a.html, then", "https://example.com/a.html"],
    ["end https://x.y/z.", "https://x.y/z"],
    ["(https://x.y/z)", "https://x.y/z"],
    ["(https://x.y/z.),", "https://x.y/z"],
    ["**https://x.y/z**", "https://x.y/z"],
    ["https://x.y/z?q=1.", "https://x.y/z?q=1"],
    ["https://x.y/z/", "https://x.y/z/"],
    ["https://x.y/#frag", "https://x.y/#frag"],
    ["_https://x.y/z_.", "https://x.y/z"],
    ["https://example.com/resource_", "https://example.com/resource_"],
    ["https://x.y/a*b*, ok", "https://x.y/a*b*"],
  ]) {
    const a = `<a href="${href}" target="_blank" rel="noopener noreferrer">${href}</a>`;
    assert.equal(linkifyText(text), text.replace(href, a), text);
  }
});

test("a wrap-joined URL ending in a comma links without it", () => {
  const capture = "a".repeat(42) + " https://ex.com/very/long/pa\nth/end, " + "x".repeat(59) + "\nshort\n" + "z".repeat(71);
  const lines = renderCaptureLines(capture, {});
  assert.deepEqual(hrefs(lines.join("\n")), ["https://ex.com/very/long/path/end", "https://ex.com/very/long/path/end"]);
  assert.ok(lines[1].startsWith('<a href="https://ex.com/very/long/path/end"') && lines[1].includes("</a>, "), lines[1]);
});

test("a long hyperlink the program hard-wrapped links every row to its whole URL", () => {
  // Claude Code prints a long sign-in URL as an OSC 8 hyperlink and breaks it into rows
  // itself, indented two cells, each row its own hyperlink to the whole URL. Captured,
  // each row is "[fragment](url)" (tmux._materialize_links), and in a 123-column pane a
  // fragment is 121 cells: more than a label used to be allowed, so the rows showed raw.
  const url = "https://auth.example.com/o/oauth2/auth?response_type=code&client_id=1234.apps.example.com" +
    "&redirect_uri=https%3A%2F%2Fsdk.example.com%2Fcallback.html&scope=" +
    ["openid", ...["profile", "email", "storage.read", "storage.write", "compute", "reauth"]
      .map((s) => `https%3A%2F%2Fwww.example.com%2Fauth%2F${s}`)].join("%20") +
    "&state=Q7fJx2mR9pLw4TzN8vKc1A&access_type=offline&prompt=consent" +
    "&code_challenge=Zk3pQ9wXv7LmN2rT5yB8cF1gH4jK6sD0aE3uI9oP2qW&code_challenge_method=S256";
  const rows = url.match(/.{1,121}/g);
  assert.ok(rows.length >= 5 && rows[0].length === 121, "the shape under test");
  const plain = rows.map((row) => `  [${row}](${url})`).join("\n");
  // In color the row's own color opens before it, and the last row's reset lands inside it.
  const colored = rows.map((row, i) => `\x1b[39m  \x1b[94m[${row}${i === rows.length - 1 ? "\x1b[39m" : ""}](${url})`).join("\n");
  for (const [capture, color] of [[plain, false], [colored, true]]) {
    const lines = renderCaptureLines(capture, { color });
    assert.deepEqual(hrefs(lines.join("\n")), rows.map(() => url.replaceAll("&", "&amp;")), `color ${color}`);
    lines.forEach((line, i) => assert.ok(line.includes(`>${rows[i].replaceAll("&", "&amp;")}</a>`) &&
      !line.includes("[") && !line.includes("]("), line));
  }
});

test("an uncapped label stays linear on a long row of unmatched brackets, and may hold \"[\"", () => {
  // Labels take no length cap, so a failed match must not rescan the row from every "[",
  // in either path (SGR brings a "[" of its own at every color change).
  const t0 = Date.now();
  renderCapture("[".repeat(40000));
  renderCapture("\x1b[31m[x".repeat(20000), { color: true });
  renderCapture("[x\x1b[31mab".repeat(20000), { color: true });
  assert.ok(Date.now() - t0 < 1000, `${Date.now() - t0}ms`);
  assert.equal(renderCapture("see [a [b](https://e.com/x) [c]"),
    'see <a href="https://e.com/x" target="_blank" rel="noopener noreferrer">a [b</a> [c]');
});

test("a label may end in \"[\", and a URL it shows links where the label does, colored or not", () => {
  const a = (shown) => `<a href="https://target.example/x" target="_blank" rel="noopener noreferrer">${shown}</a>`;
  assert.equal(renderCapture("[array[](https://target.example/x)"), a("array["));
  assert.equal(renderCapture("[https://shown.example/x [b](https://target.example/x)"), a("https://shown.example/x [b"));
  // A color change inside the label brings its own "[": the label still opens at the first.
  assert.equal(renderCapture("[a \x1b[31m[b](https://target.example/x)", { color: true }), a("a [b"));
});
