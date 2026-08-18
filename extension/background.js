// Upsurge Grab — service worker.
// Watches network traffic for media, keeps a per-tab catch list, and
// relays download requests to the daemon — 127.0.0.1 by default, or
// whatever address the user pointed the extension at.

const DEFAULT_BASE = "http://127.0.0.1:8899";

const MEDIA_EXT = /\.(m3u8|mpd|mp4|m4v|webm|mkv|mov|flv|ts|m4s|mp3|m4a|aac|wav|ogg)(\?|$)/i;
const MEDIA_MIME = /^(video|audio)\/|mpegurl|application\/dash\+xml|octet-stream/i;
const IGNORE = /(doubleclick|googlesyndication|google-analytics|scorecardresearch|adservice|\/ads?\/|beacon|analytics)/i;

// tabId -> Map(dedupeKey -> catch)
const catches = new Map();

// ---------------------------------------------------------------- sniffing

chrome.webRequest.onBeforeSendHeaders.addListener(
  (d) => {
    if (d.tabId < 0 || IGNORE.test(d.url)) return;
    if (!MEDIA_EXT.test(d.url)) return;
    remember(d.tabId, {
      url: d.url,
      referer: headerOf(d.requestHeaders, "referer"),
      kind: /\.(m3u8|mpd)(\?|$)/i.test(d.url) ? "manifest" : "file",
      ext: (d.url.match(MEDIA_EXT) || [, "bin"])[1].toLowerCase(),
      size: 0,
      at: Date.now(),
    });
  },
  { urls: ["<all_urls>"] },
  ["requestHeaders", "extraHeaders"]
);

chrome.webRequest.onHeadersReceived.addListener(
  (d) => {
    if (d.tabId < 0 || IGNORE.test(d.url)) return;
    const type = headerOf(d.responseHeaders, "content-type") || "";
    const len = parseInt(headerOf(d.responseHeaders, "content-length") || "0", 10);
    if (!MEDIA_EXT.test(d.url) && !MEDIA_MIME.test(type)) return;
    if (/octet-stream/i.test(type) && !MEDIA_EXT.test(d.url)) return;
    if (len && len < 200 * 1024 && !/mpegurl|dash/i.test(type)) return; // skip thumbs/segments

    remember(d.tabId, {
      url: d.url,
      kind: /mpegurl|dash/i.test(type) ? "manifest" : "file",
      ext: (d.url.match(MEDIA_EXT) || [, guessExt(type)])[1],
      size: len,
      mime: type.split(";")[0],
      at: Date.now(),
    });
  },
  { urls: ["<all_urls>"] },
  ["responseHeaders", "extraHeaders"]
);

function remember(tabId, item) {
  if (!catches.has(tabId)) catches.set(tabId, new Map());
  const map = catches.get(tabId);
  // Collapse HLS/DASH segment spam onto the parent path.
  const key = item.kind === "manifest" ? item.url : item.url.split("?")[0];
  const prev = map.get(key);
  if (prev && prev.size >= item.size) return;
  map.set(key, { ...prev, ...item });
  if (map.size > 60) map.delete(map.keys().next().value);
  paint(tabId);
}

function paint(tabId) {
  const n = catches.get(tabId)?.size || 0;
  chrome.action.setBadgeText({ tabId, text: n ? String(n) : "" });
  chrome.action.setBadgeBackgroundColor({ tabId, color: "#E8A33D" });
  chrome.tabs.sendMessage(tabId, { type: "GRAB_COUNT", count: n }).catch(() => {});
}

chrome.tabs.onRemoved.addListener((id) => catches.delete(id));
chrome.tabs.onUpdated.addListener((id, info) => {
  if (info.status === "loading" && info.url) {
    catches.delete(id);
    paint(id);
  }
});

// ---------------------------------------------------------------- daemon address

// Address and token live in chrome.storage.local so the same extension can talk
// to the daemon on this Mac or to a tunnel in front of it. Memoised because
// every relayed call needs them and storage reads are async.
let conf = null;
let pairFailedAt = 0;

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && ("daemonUrl" in changes || "daemonToken" in changes)) conf = null;
});

async function settings() {
  if (!conf) {
    const s = await chrome.storage.local.get(["daemonUrl", "daemonToken"]);
    conf = {
      base: cleanBase(s.daemonUrl) || DEFAULT_BASE,
      token: String(s.daemonToken || "").trim(),
    };
  }
  return conf;
}

// scheme optional, trailing path dropped — the daemon lives at the origin
function cleanBase(value) {
  const raw = String(value || "").trim();
  if (!raw) return "";
  try {
    return new URL(/^https?:\/\//i.test(raw) ? raw : "http://" + raw).origin;
  } catch {
    return "";
  }
}

async function keepToken(token) {
  conf = { ...(await settings()), token };
  await chrome.storage.local.set({ daemonToken: token });
}

const LOOPBACK = /^https?:\/\/(127(\.\d+){3}|\[::1\]|localhost)(:\d+)?$/i;

// /pair only answers to loopback callers, so this succeeds on the machine
// running the daemon and is hopeless through a tunnel — there the user pastes
// the token into the popup instead. The cooldown stops a daemon that refuses
// us from being asked again on every single call, each costing its 0.4s toll.
async function pair(base, token) {
  if (!LOOPBACK.test(base)) return null;
  if (Date.now() - pairFailedAt < 10_000) return null;
  try {
    const r = await fetch(base + "/pair", {
      headers: token ? { "X-Grab-Token": token } : {},
    });
    const data = await r.json().catch(() => ({}));
    if (r.ok && data.token) {
      pairFailedAt = 0;
      return String(data.token);
    }
  } catch {
    // offline; treated the same as a refusal
  }
  pairFailedAt = Date.now();
  return null;
}

async function ensurePaired() {
  const s = await settings();
  if (s.token) return s.token;
  const token = await pair(s.base, s.token);
  if (token) await keepToken(token);
  return token;
}

// ---------------------------------------------------------------- messages

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    const tabId = msg.tabId ?? sender.tab?.id;
    switch (msg.type) {
      case "GET_CATCHES":
        reply({ items: [...(catches.get(tabId)?.values() || [])].sort((a, b) => b.size - a.size) });
        break;

      case "PROBE":
        reply(await api("/probe", { url: msg.url, headers: msg.headers }));
        break;

      case "DOWNLOAD":
        reply(await api("/download", msg.payload));
        break;

      case "JOBS":
        reply(await api("/jobs", null, "GET"));
        break;

      case "HEALTH":
        reply(await api("/health", null, "GET"));
        break;

      case "GET_SETTINGS": {
        const s = await settings();
        reply({ base: s.base, token: s.token, default_base: DEFAULT_BASE });
        break;
      }

      case "SET_SETTINGS": {
        const base = cleanBase(msg.base) || DEFAULT_BASE;
        const token = String(msg.token || "").trim();
        conf = { base, token };
        pairFailedAt = 0; // a new address deserves a fresh pairing attempt
        await chrome.storage.local.set({ daemonUrl: base, daemonToken: token });
        reply({ ok: true, base, token });
        break;
      }

      case "OPEN_DASHBOARD":
        chrome.tabs.create({ url: await dashboardUrl() });
        reply({ ok: true });
        break;

      default:
        reply({ error: "Unknown message" });
    }
  })();
  return true; // keep the channel open for the async reply
});

// The dashboard takes ?token= on first load and strips it out of the URL
// itself, which is the only way a tunnelled tab can learn the token.
async function dashboardUrl(params) {
  const { base, token } = await settings();
  const u = new URL(base + "/");
  if (token) u.searchParams.set("token", token);
  for (const [k, v] of Object.entries(params || {})) u.searchParams.set(k, v);
  return u.toString();
}

async function api(path, body, method) {
  const { base, token: known } = await settings();
  // loopback in "auto" mode never refuses us, so nothing would ever teach the
  // worker the token — fetch it before the first call instead, and the day the
  // user sets require_token: true nothing here notices
  const token = known || (await ensurePaired()) || "";
  let r = await call(base, token, path, body, method);

  // a 401, or /health's cut-down "auth" body: the token is missing or stale,
  // so pair once against the daemon and replay the call
  if (r.needsAuth) {
    const fresh = await pair(base, token);
    if (fresh && fresh !== token) {
      await keepToken(fresh);
      r = await call(base, fresh, path, body, method);
    }
  }

  // codes, not prose, so the popup and the floating panel can each say it
  // their own way — and always name the address that refused
  if (r.offline) return { code: "OFFLINE", base, error: `Can't reach the daemon at ${base}.` };
  if (r.needsAuth) return { code: "AUTH", base, error: "The daemon needs a token." };
  if (r.status === 403) return { code: "LOCAL", base, error: r.data?.detail || "Refused by the daemon." };
  if (!r.ok) return { code: "HTTP", base, error: r.data?.detail || `Daemon returned ${r.status}` };
  return r.data;
}

async function call(base, token, path, body, method) {
  const headers = { "Content-Type": "application/json" };
  if (token) headers["X-Grab-Token"] = token; // header, never ?token= — that lands in logs
  try {
    const res = await fetch(base + path, {
      method: method || (body ? "POST" : "GET"),
      headers,
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    return {
      ok: res.ok,
      status: res.status,
      data,
      // /health answers 200 with {auth:"token"} instead of refusing outright
      needsAuth: res.status === 401 || (res.ok && data.auth === "token"),
    };
  } catch {
    return { offline: true };
  }
}

// ---------------------------------------------------------------- right-click

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "grab-link",
    title: "Download with Upsurge Grab",
    contexts: ["link", "video", "audio", "page"],
  });
  ensurePaired();
});

// the worker is torn down constantly; pair again on the browser's own start so
// the first download of the session isn't the thing that discovers the token
chrome.runtime.onStartup.addListener(ensurePaired);

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const url = info.linkUrl || info.srcUrl || info.pageUrl;
  if (!url) return;
  chrome.tabs.sendMessage(tab.id, { type: "GRAB_OPEN_FOR", url }).catch(async () =>
    chrome.tabs.create({ url: await dashboardUrl({ add: url }) })
  );
});

function headerOf(list, name) {
  const h = (list || []).find((x) => x.name.toLowerCase() === name);
  return h?.value;
}

function guessExt(mime) {
  if (/mp4/.test(mime)) return "mp4";
  if (/webm/.test(mime)) return "webm";
  if (/mpegurl/.test(mime)) return "m3u8";
  if (/dash/.test(mime)) return "mpd";
  if (/mpeg|mp3/.test(mime)) return "mp3";
  return "bin";
}
