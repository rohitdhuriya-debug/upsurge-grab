// Upsurge Grab — service worker.
// Watches network traffic for media, keeps a per-tab catch list, and
// relays download requests to the local daemon.

const DAEMON = "http://127.0.0.1:8899";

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

      case "OPEN_DASHBOARD":
        chrome.tabs.create({ url: DAEMON + "/" });
        reply({ ok: true });
        break;

      default:
        reply({ error: "Unknown message" });
    }
  })();
  return true; // keep the channel open for the async reply
});

async function api(path, body, method) {
  try {
    const r = await fetch(DAEMON + path, {
      method: method || (body ? "POST" : "GET"),
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) return { error: data.detail || `Daemon returned ${r.status}` };
    return data;
  } catch {
    return { error: "OFFLINE" };
  }
}

// ---------------------------------------------------------------- right-click

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.create({
    id: "grab-link",
    title: "Download with Upsurge Grab",
    contexts: ["link", "video", "audio", "page"],
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const url = info.linkUrl || info.srcUrl || info.pageUrl;
  if (!url) return;
  chrome.tabs.sendMessage(tab.id, { type: "GRAB_OPEN_FOR", url }).catch(() =>
    chrome.tabs.create({ url: DAEMON + "/?add=" + encodeURIComponent(url) })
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
