"""Frontend logic tests: run frontend/app.js under Node with DOM stubs."""

import hashlib
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const store = { "minify:history": process.env.HISTORY_JSON || "[]" };
function el() {
  return {
    addEventListener(type, handler) { this[type] = handler; },
    removeAttribute(name) { delete this[name]; },
    classList: { toggle() {}, remove() {}, add() {} }, style: {},
    appendChild() {}, append() {}, focus() {}, options: [], selectedIndex: 0,
    value: "", hidden: false, textContent: "", innerHTML: "", disabled: false,
  };
}
const sandbox = {
  console, AbortController, clearTimeout, TextEncoder,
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
const qr = path.join(path.dirname(process.env.APP_JS), "qr.js");
vm.runInContext(fs.readFileSync(qr, "utf8"), sandbox);
vm.runInContext(src + "\n;globalThis.__api = { loadHistory, looksLikeUrl, looksLikeAlias, parseShortId };", sandbox);
const expr = process.env.EXPR;
const result = expr ? vm.runInContext(expr, sandbox) : sandbox.__api.loadHistory();
Promise.resolve(result).then(value => process.stdout.write(JSON.stringify(value)));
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


def test_qr_markup_in_result():
    html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    card = html.split('id="result"', 1)[1].split("</section>", 1)[0]
    assert '<canvas id="qr-code"' in card
    assert 'id="qr-download"' in card and "Download PNG" in card
    assert 'target="_blank" rel="noopener"' in card
    assert html.index('src="qr.js"') < html.index('src="app.js"')


def test_qr_matrices():
    # Reference matrices decoded with OpenCV. Cover one block and mixed-length
    # blocks with version information, without a scanner dependency in CI.
    cases = {
        "https://sho.rt/prod/Flyer-24":
            "a8d886dd719e72734255d87232b6e568a19cac6312c33dbf8d401c691b9ac754",
        "https://example.org/" + "s" * 180 + "/Flyer-24":
            "bce3cb2acc5001580b1f3cdc5d80cd776f7d638a2d314ae6cadd544307b798b8",
    }
    for url, expected in cases.items():
        pixels = evaluate(f"qrMatrix({json.dumps(url)}).flat()")
        assert hashlib.sha256(bytes(pixels)).hexdigest() == expected


def test_qr_uses_api_url_and_clears_on_submit_error_and_reset():
    states = evaluate(r"""
      (async () => {
        localStorage.setItem("minify:apiBase", "https://api.example.org");
        input.value = "https://example.org/destination";
        aliasInput.value = "Flyer-24";
        maxClicksInput.value = "5";
        expirySelect.value = "3600";
        expirySelect.options = [{ textContent: "1 hour" }];
        const submit = () => form.submit({ preventDefault() {} });
        let target, painted = false;
        const encode = qrMatrix;
        qrMatrix = url => { target = url; return encode(url); };
        qrCanvas.getContext = () => ({ fillRect() { painted = true; } });
        qrCanvas.toDataURL = type => painted ? "data:" + type : "";
        const cleared = () => qrResult.hidden && !qrCanvas.width &&
          !qrDownload.href && !qrDownload.download;
        const states = {};
        let data = { shortId: "Flyer-24", shortUrl: "https://sho.rt/prod/Flyer-24",
                     maxClicks: 5, expiresAt: 12345 };
        globalThis.fetch = async () => ({ ok: true, json: async () => data });
        await submit();
        states.alias = [target, qrDownload.download, qrDownload.href, qrResult.hidden];
        data = { shortId: "aB3xK9q", shortUrl: "https://sho.rt/aB3xK9q" };
        aliasInput.value = "";
        const next = submit();
        states.pending = cleared();
        await next;
        states.generated = [target, qrDownload.download, qrResult.hidden];
        form.reset();
        states.reset = cleared();
        const pending = submit();
        form.reset();
        await pending;
        states.lateResponse = cleared() && result.hidden;
        await submit();
        input.value = "invalid";
        await submit();
        states.invalid = cleared() && !formError.hidden;
        input.value = "https://example.org/again";
        await submit();
        globalThis.fetch = async () => { throw new Error("Offline"); };
        await submit();
        states.offline = cleared() && !formError.hidden;
        return states;
      })()
    """)
    assert states == {
        "alias": ["https://sho.rt/prod/Flyer-24", "qr-Flyer-24.png", "data:image/png", False],
        "pending": True,
        "generated": ["https://sho.rt/aB3xK9q", "qr-aB3xK9q.png", False],
        "reset": True,
        "lateResponse": True,
        "invalid": True,
        "offline": True,
    }
