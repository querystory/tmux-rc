"""Parse the web modules as ES modules, with the real parser.

`node --check <file>.js` does NOT do this: for a bare .js file it checks
CommonJS-ish syntax and blesses files the browser refuses to load. A stray
brace shipped that way once — the app parsed under node --check and died in
Chrome with 'Missing catch or finally after try', showing Connecting… forever.
vm.SourceTextModule parses with node's ESM grammar, the one that matters, and one
node process checks every file.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "web"


# Parses each file as an ES module without running it; prints every file that fails.
CHECK = """const vm = require("vm"), fs = require("fs");
for (const f of process.argv.slice(1)) {
  try { new vm.SourceTextModule(fs.readFileSync(f, "utf8"), {identifier: f}); }
  catch (e) { console.error(`${f}: ${e}`); process.exitCode = 1; }
}"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_modules_parse_as_esm():
    names = ["terminal.js", "push.js", "live-close.js", "live-chat.js", "sw.js", "m/app.js",
             "m/overscroll.js", "m/drag-dismiss.js", "m/keys.js", "m/composer.js", "m/live.js",
             "m/resample.js", "m/pane-model.js"]
    res = subprocess.run(
        ["node", "--experimental-vm-modules", "--no-warnings", "-e", CHECK,
         *(str(WEB / n) for n in names)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
