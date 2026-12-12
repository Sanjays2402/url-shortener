"""Frontend logic tests: run frontend/app.js under Node with DOM stubs."""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const store = { "minify:history": process.env.HISTORY_JSON || "[]" };
function el() {
  return {
    addEventListener() {}, classList: { toggle() {}, remove() {}, add() {} },
    appendChild() {}, append() {}, focus() {}, options: [], selectedIndex: 0,
    value: "", hidden: false, textContent: "", innerHTML: "", disabled: false,
  };
}
const sandbox = {
  console,
  localStorage: {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  },
  document: {
    getElementById: () => el(),
    createElement: () => el(),
    createRange: () => ({ selectNode() {} }),
  },
  window: { getSelection: () => ({ removeAllRanges() {}, addRange() {} }) },
  navigator: {},
  setTimeout,
  URL,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
const src = fs.readFileSync(process.env.APP_JS, "utf8");
vm.runInContext(src + "\n;globalThis.__loadHistory = loadHistory;", sandbox);
process.stdout.write(JSON.stringify(sandbox.__loadHistory()));
"""


def load_history(raw):
    import os

    env = {**os.environ, "APP_JS": str(ROOT / "frontend" / "app.js"), "HISTORY_JSON": raw}
    out = subprocess.run(
        ["node", "-e", HARNESS], capture_output=True, text=True, env=env, timeout=30
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_history_round_trips_valid_entries():
    raw = json.dumps([{"shortUrl": "https://sho.rt/abc", "url": "https://example.com/long"}])
    assert load_history(raw) == [
        {"shortUrl": "https://sho.rt/abc", "url": "https://example.com/long"}
    ]


def test_history_survives_corrupt_storage():
    assert load_history("not json{{") == []
    assert load_history('{"shortUrl": "https://sho.rt/abc"}') == []  # not an array
    assert load_history("[null, 42, \"x\", {}]") == []
    assert load_history('[{"shortUrl": 123, "url": "https://example.com"}]') == []


def test_history_drops_dangerous_and_duplicate_entries():
    raw = json.dumps(
        [
            {"shortUrl": "javascript:alert(1)", "url": "https://example.com"},
            {"shortUrl": "https://sho.rt/abc", "url": "javascript:alert(1)"},
            {"shortUrl": "https://sho.rt/abc", "url": "https://example.com/a"},
            {"shortUrl": "https://sho.rt/abc", "url": "https://example.com/a"},
        ]
    )
    assert load_history(raw) == [{"shortUrl": "https://sho.rt/abc", "url": "https://example.com/a"}]
