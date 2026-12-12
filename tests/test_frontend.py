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
  console, AbortController, clearTimeout,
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
vm.runInContext(src + "\n;globalThis.__api = { loadHistory, looksLikeUrl, looksLikeAlias, parseShortId };", sandbox);
const expr = process.env.EXPR;
const result = expr ? vm.runInContext(expr, sandbox) : sandbox.__api.loadHistory();
process.stdout.write(JSON.stringify(result));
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


def evaluate(expr):
    import os

    env = {**os.environ, "APP_JS": str(ROOT / "frontend" / "app.js"), "EXPR": expr}
    out = subprocess.run(
        ["node", "-e", HARNESS], capture_output=True, text=True, env=env, timeout=30
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_frontend_url_validation_matches_server():
    assert evaluate('__api.looksLikeUrl("https://example.com/a")') is True
    assert evaluate('__api.looksLikeUrl("https://user:pass@example.com/")') is False
    assert evaluate('__api.looksLikeUrl("javascript:alert(1)")') is False
    assert evaluate('__api.looksLikeUrl("https://example.com/" + "a".repeat(2048))') is False


def test_frontend_alias_validation_matches_server():
    assert evaluate('__api.looksLikeAlias("my-link")') is True
    assert evaluate('__api.looksLikeAlias("-link")') is False
    assert evaluate('__api.looksLikeAlias("---")') is False
    assert evaluate('__api.looksLikeAlias("shorten")') is False
    assert evaluate('__api.looksLikeAlias("HEALTH")') is False


def test_history_keeps_valid_delete_token_and_drops_junk():
    raw = json.dumps(
        [
            {"shortUrl": "https://sho.rt/abc", "url": "https://example.com",
             "deleteToken": "a" * 43},
            {"shortUrl": "https://sho.rt/def", "url": "https://example.com",
             "deleteToken": "not a token!!"},
        ]
    )
    entries = load_history(raw)
    assert entries[0]["deleteToken"] == "a" * 43
    assert "deleteToken" not in entries[1]


def test_frontend_has_max_clicks_control():
    html = (ROOT / "frontend" / "index.html").read_text()
    assert 'id="max-clicks-input"' in html
    js = (ROOT / "frontend" / "app.js").read_text()
    assert "payload.maxClicks" in js
    assert "X-Delete-Token" in js


def test_parse_short_id_accepts_ids_and_urls():
    assert evaluate('__api.parseShortId("aB3xK9q")') == "aB3xK9q"
    assert evaluate('__api.parseShortId("https://sho.rt/aB3xK9q")') == "aB3xK9q"
    assert evaluate('__api.parseShortId("https://sho.rt/stats/my-link")') == "my-link"
    assert evaluate('__api.parseShortId("  my-link  ")') == "my-link"
    assert evaluate('__api.parseShortId("not a link!!")') is None
    assert evaluate('__api.parseShortId("")') is None
