/*
 * minify — frontend logic.
 *
 * SETUP: after `sam deploy`, paste the API base URL from the stack's
 * `ApiEndpoint` output here, then re-upload the frontend to the S3 bucket:
 *
 *     const API_BASE = "https://abc123.execute-api.us-east-1.amazonaws.com";
 */
const API_BASE = ""; // <-- set this after deploy (no trailing slash)

const form = document.getElementById("shorten-form");
const input = document.getElementById("url-input");
const aliasInput = document.getElementById("alias-input");
const expirySelect = document.getElementById("expiry-select");
const maxClicksInput = document.getElementById("max-clicks-input");
const button = document.getElementById("shorten-btn");
const formError = document.getElementById("form-error");
const result = document.getElementById("result");
const shortLinkEl = document.getElementById("short-link");
const targetLine = document.getElementById("target-line");
const copyBtn = document.getElementById("copy-btn");
const qrResult = document.getElementById("qr-result");
const qrCanvas = document.getElementById("qr-code");
const qrDownload = document.getElementById("qr-download");
const historySection = document.getElementById("history-section");
const historyList = document.getElementById("history-list");
const clearHistory = document.getElementById("clear-history");
const statsForm = document.getElementById("stats-form");
const statsInput = document.getElementById("stats-input");
const statsBtn = document.getElementById("stats-btn");
const statsError = document.getElementById("stats-error");
const statsResult = document.getElementById("stats-result");

const HISTORY_KEY = "minify:history";
const HISTORY_MAX = 8;

function apiBase() {
  const stored = localStorage.getItem("minify:apiBase");
  const base = (stored || API_BASE).trim().replace(/\/+$/, "");
  return base || null;
}

function setBusy(busy) {
  button.disabled = busy;
  button.classList.toggle("loading", busy);
}

function showError(message) {
  clearQr();
  formError.textContent = message;
  formError.hidden = false;
}

function hideError() {
  formError.hidden = true;
}

const RESERVED_ALIASES = new Set([
  "shorten", "api", "health", "healthz", "stats", "metrics", "admin",
  "login", "logout", "signup", "register", "www", "static", "assets",
  "docs", "help", "support", "about", "contact", "pricing", "terms",
  "privacy", "status", "blog", "index", "delete", "preview", "qr", "go",
  "link", "links", "create", "new", "edit", "remove", "dashboard",
  "account", "settings", "auth", "oauth", "callback", "webhook", "favicon",
]);

function looksLikeAlias(value) {
  // Mirror the server rules so obvious mistakes fail before a round trip.
  return (
    /^[A-Za-z0-9][A-Za-z0-9_-]{1,30}[A-Za-z0-9]$/.test(value) &&
    !RESERVED_ALIASES.has(value.toLowerCase())
  );
}

function looksLikeUrl(value) {
  if (typeof value !== "string" || value.length > 2048) return false;
  try {
    const u = new URL(value);
    if (u.protocol !== "http:" && u.protocol !== "https:") return false;
    if (!u.hostname || u.username || u.password) return false;
    return true;
  } catch {
    return false;
  }
}

function sanitizeHistory(value) {
  // localStorage is user-editable and survives across versions of this
  // page, so never trust its shape: a corrupt entry used to crash
  // rendering (entry.shortUrl.replace on a non-string), and a
  // javascript: shortUrl would become a clickable XSS link.
  if (!Array.isArray(value)) return [];
  const clean = [];
  const seen = new Set();
  for (const entry of value) {
    if (!entry || typeof entry !== "object") continue;
    const { shortUrl, url } = entry;
    if (typeof shortUrl !== "string" || typeof url !== "string") continue;
    if (shortUrl.length > 2048 || url.length > 2048) continue;
    if (!looksLikeUrl(shortUrl) || !looksLikeUrl(url)) continue;
    if (seen.has(shortUrl)) continue;
    seen.add(shortUrl);
    const entryOut = { shortUrl, url };
    if (typeof entry.deleteToken === "string" && /^[A-Za-z0-9_-]{16,128}$/.test(entry.deleteToken)) {
      entryOut.deleteToken = entry.deleteToken;
    }
    clean.push(entryOut);
    if (clean.length >= HISTORY_MAX) break;
  }
  return clean;
}

function loadHistory() {
  try {
    return sanitizeHistory(JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]"));
  } catch {
    return [];
  }
}

function saveHistory(entries) {
  localStorage.setItem(HISTORY_KEY, JSON.stringify(sanitizeHistory(entries)));
}

function renderHistory() {
  const entries = loadHistory();
  historySection.hidden = entries.length === 0;
  historyList.innerHTML = "";
  for (const entry of entries) {
    const li = document.createElement("li");

    const link = document.createElement("a");
    link.href = entry.shortUrl;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = entry.shortUrl.replace(/^https?:\/\//, "");

    const dest = document.createElement("span");
    dest.className = "dest";
    dest.title = entry.url;
    dest.textContent = entry.url.replace(/^https?:\/\//, "");

    li.append(link, dest);
    if (entry.deleteToken) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "history-delete";
      del.textContent = "Delete";
      del.title = "Delete this short link";
      del.addEventListener("click", () => deleteHistoryEntry(entry, del));
      li.appendChild(del);
    }
    historyList.appendChild(li);
  }
}

function pushHistory(shortUrl, url, deleteToken) {
  const entries = loadHistory().filter((e) => e.shortUrl !== shortUrl);
  const entry = { shortUrl, url };
  if (deleteToken) entry.deleteToken = deleteToken;
  entries.unshift(entry);
  saveHistory(entries);
  renderHistory();
}

async function deleteHistoryEntry(entry, button) {
  const base = apiBase();
  if (!base || !entry.deleteToken) return;
  let shortId;
  try {
    shortId = new URL(entry.shortUrl).pathname.split("/").filter(Boolean).pop();
  } catch {
    return;
  }
  if (!shortId) return;
  button.disabled = true;
  try {
    const response = await fetch(`${base}/${encodeURIComponent(shortId)}`, {
      method: "DELETE",
      headers: { "X-Delete-Token": entry.deleteToken },
    });
    if (response.status !== 204 && response.status !== 404) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.error || `Server returned ${response.status}.`);
    }
    saveHistory(loadHistory().filter((e) => e.shortUrl !== entry.shortUrl));
    renderHistory();
  } catch (err) {
    button.disabled = false;
    showError(err.message || "Could not delete that link.");
  }
}

function clearQr() {
  qrResult.hidden = true;
  qrCanvas.width = 0;
  qrDownload.removeAttribute("href");
  qrDownload.removeAttribute("download");
}

function renderQr(shortUrl, shortId) {
  const grid = qrMatrix(shortUrl);
  const scale = 8, margin = 4; // Leave four white modules around every edge.
  const side = grid.length + 2 * margin;
  qrCanvas.width = qrCanvas.height = side * scale;
  // Use an integer number of CSS pixels per module when the card has room.
  qrCanvas.style.width = `${side * Math.round(192 / side)}px`;
  const ctx = qrCanvas.getContext("2d");
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, qrCanvas.width, qrCanvas.height);
  ctx.fillStyle = "#000";
  grid.forEach((row, y) => row.forEach((dark, x) => {
    if (dark) ctx.fillRect((x + margin) * scale, (y + margin) * scale, scale, scale);
  }));
  qrDownload.href = qrCanvas.toDataURL("image/png");
  qrDownload.download = `qr-${shortId}.png`;
  qrResult.hidden = false;
}

function resetResult() {
  hideError();
  result.hidden = true;
  clearQr();
}

let activeRequest = null;
form.addEventListener("reset", () => {
  activeRequest?.abort();
  activeRequest = null;
  setBusy(false);
  resetResult();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (activeRequest) return; // double Enter / double click mints one link
  resetResult();

  const raw = input.value.trim();
  if (!looksLikeUrl(raw)) {
    showError("That doesn't look like a valid http(s) URL.");
    input.focus();
    return;
  }

  const base = apiBase();
  if (!base) {
    showError("API not configured yet — set API_BASE in app.js after deploying.");
    return;
  }

  const alias = aliasInput.value.trim();
  if (alias && !looksLikeAlias(alias)) {
    showError("Alias must be 3-32 characters: letters, numbers, - or _, starting and ending with a letter or number, and not a reserved word.");
    aliasInput.focus();
    return;
  }

  const expiresIn = expirySelect.value ? Number(expirySelect.value) : undefined;
  const maxClicksRaw = maxClicksInput.value.trim();
  const maxClicks = maxClicksRaw ? Number(maxClicksRaw) : undefined;
  if (maxClicks !== undefined && (!Number.isInteger(maxClicks) || maxClicks < 1 || maxClicks > 1000000)) {
    showError("Max clicks must be a whole number between 1 and 1,000,000.");
    maxClicksInput.focus();
    return;
  }
  // Capture the label now: the select can change while the request flies.
  const expiryLabel = expiresIn
    ? expirySelect.options[expirySelect.selectedIndex].textContent
    : null;

  const controller = new AbortController();
  activeRequest = controller;
  setBusy(true);
  try {
    const payload = { url: raw };
    if (alias) payload.alias = alias;
    if (expiresIn) payload.expiresIn = expiresIn;
    if (maxClicks) payload.maxClicks = maxClicks;
    const timer = setTimeout(() => controller.abort(), 15000);
    let response;
    try {
      response = await fetch(`${base}/shorten`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new Error("The request timed out. Check your connection and try again.");
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
    const data = await response.json().catch(() => ({}));
    if (activeRequest !== controller) return; // The form was reset during the request.
    if (!response.ok) {
      throw new Error(data.error || `Server returned ${response.status}.`);
    }

    shortLinkEl.href = data.shortUrl;
    shortLinkEl.textContent = data.shortUrl.replace(/^https?:\/\//, "");
    targetLine.textContent = `→ ${raw}`;
    if (data.expiresAt && expiryLabel) {
      targetLine.textContent += ` · expires in ${expiryLabel.toLowerCase()}`;
    }
    if (data.maxClicks) {
      targetLine.textContent += ` · stops after ${data.maxClicks} click${data.maxClicks === 1 ? "" : "s"}`;
    }
    result.hidden = false;
    copyBtn.textContent = "Copy";
    copyBtn.classList.remove("copied");
    try {
      renderQr(data.shortUrl, data.shortId);
    } catch {
      // A missing canvas context or oversized code must not break copying or history.
      clearQr();
    }
    pushHistory(data.shortUrl, raw, data.deleteToken);
  } catch (err) {
    if (activeRequest === controller) showError(err.message || "Something went wrong. Try again.");
  } finally {
    if (activeRequest === controller) {
      activeRequest = null;
      setBusy(false);
    }
  }
});

copyBtn.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(shortLinkEl.href);
    copyBtn.textContent = "Copied";
    copyBtn.classList.add("copied");
    setTimeout(() => {
      copyBtn.textContent = "Copy";
      copyBtn.classList.remove("copied");
    }, 1600);
  } catch {
    // Clipboard API unavailable (non-secure context): select the link instead.
    const range = document.createRange();
    range.selectNode(shortLinkEl);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }
});

clearHistory.addEventListener("click", () => {
  localStorage.removeItem(HISTORY_KEY);
  renderHistory();
});

input.addEventListener("input", hideError);
aliasInput.addEventListener("input", hideError);
maxClicksInput.addEventListener("input", hideError);
renderHistory();

function parseShortId(value) {
  // Accept a bare id, a full short URL, or a stats URL for the same link.
  const raw = String(value || "").trim();
  if (/^[A-Za-z0-9_-]{1,32}$/.test(raw)) return raw;
  try {
    const parts = new URL(raw).pathname.split("/").filter(Boolean);
    const last = parts[parts.length - 1] || "";
    return /^[A-Za-z0-9_-]{1,32}$/.test(last) ? last : null;
  } catch {
    return null;
  }
}

function formatStatsDate(value) {
  if (!value) return "never";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

statsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  statsError.hidden = true;
  statsResult.hidden = true;
  const shortId = parseShortId(statsInput.value);
  if (!shortId) {
    statsError.textContent = "Paste a short link or its id.";
    statsError.hidden = false;
    statsInput.focus();
    return;
  }
  const base = apiBase();
  if (!base) {
    statsError.textContent = "API not configured yet: set API_BASE in app.js after deploying.";
    statsError.hidden = false;
    return;
  }
  statsBtn.disabled = true;
  try {
    const response = await fetch(`${base}/stats/${encodeURIComponent(shortId)}`);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `Server returned ${response.status}.`);
    }
    const rows = [
      ["Target", data.targetUrl],
      ["Clicks", String(data.clickCount)],
      ["Created", formatStatsDate(data.createdAt)],
      ["Last click", formatStatsDate(data.lastClickedAt)],
    ];
    if (data.expiresAt) {
      rows.push(["Expires", new Date(data.expiresAt * 1000).toLocaleString()]);
    }
    if (data.maxClicks) {
      rows.push(["Clicks left", `${data.clicksRemaining} of ${data.maxClicks}`]);
    }
    statsResult.innerHTML = "";
    for (const [term, value] of rows) {
      const dt = document.createElement("dt");
      dt.textContent = term;
      const dd = document.createElement("dd");
      dd.textContent = value == null ? "" : String(value);
      statsResult.append(dt, dd);
    }
    statsResult.hidden = false;
  } catch (err) {
    statsError.textContent = err.message || "Could not load stats.";
    statsError.hidden = false;
  } finally {
    statsBtn.disabled = false;
  }
});
