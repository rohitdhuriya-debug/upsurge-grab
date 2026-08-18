// Upsurge Grab — floating tab.
// Renders inside a shadow root so no page stylesheet can touch it.

(() => {
  if (window.__upsurgeGrab) return;
  window.__upsurgeGrab = true;

  const host = document.createElement("div");
  host.id = "upsurge-grab-host";
  host.style.cssText = "position:fixed;z-index:2147483647;top:0;left:0;width:0;height:0;";
  const root = host.attachShadow({ mode: "closed" });
  document.documentElement.appendChild(host);

  root.innerHTML = `
  <style>
    :host, * { box-sizing:border-box; }
    .wrap{
      position:fixed; right:18px; top:33vh;
      font-family:"Space Grotesk",system-ui,-apple-system,sans-serif;
      color:#171714; -webkit-font-smoothing:antialiased; line-height:1.5;
      --line:#E8E8E2; --soft:#F1F1EC; --sunk:#F5F5F1; --tint:#FDF6EA;
      --muted:#71716A; --faint:#A3A39B;
      --accent:#B9701A; --fill:#E8A33D; --ok:#15795A; --fail:#B3261E;
      --ease:cubic-bezier(.22,.61,.36,1);
    }
    .pill{
      display:flex; align-items:center; cursor:grab;
      background:#FFF; border:1px solid var(--line); border-radius:99px;
      box-shadow:0 1px 2px rgba(23,23,20,.05), 0 12px 30px -14px rgba(23,23,20,.35);
      user-select:none; opacity:.72;
      transition:opacity .2s var(--ease), border-color .2s var(--ease), box-shadow .2s var(--ease);
    }
    .wrap:hover .pill, .wrap.open .pill, .wrap.armed .pill{
      opacity:1; box-shadow:0 1px 2px rgba(23,23,20,.06), 0 18px 40px -16px rgba(23,23,20,.4);
    }
    .wrap.armed .pill{ border-color:var(--fill); background:var(--tint); }
    .pill:active{ cursor:grabbing; }
    .grip{
      width:13px; align-self:stretch; margin:7px 0 7px 7px; border-radius:99px;
      background:repeating-linear-gradient(0deg,transparent 0 3px,#D8D8D1 3px 4px);
    }
    .btn{
      background:none;border:0;color:inherit;font:inherit;cursor:pointer;
      padding:9px 13px; font-size:12.5px; font-weight:600;
      display:flex; align-items:center; gap:8px; white-space:nowrap;
      transition:color .15s var(--ease);
    }
    .btn:hover{ color:var(--accent); }
    .btn:focus-visible{ outline:2px solid var(--fill); outline-offset:-2px; border-radius:99px; }
    .dot{ width:6px;height:6px;border-radius:50%;background:#C9C9C1; flex:none; transition:all .2s; }
    .wrap.armed .dot{ background:var(--fill); box-shadow:0 0 0 3px rgba(232,163,61,.2); }
    .count{
      background:var(--fill);color:#2A1B06;border-radius:99px;padding:1px 7px;
      font-size:11px;font-weight:700; font-variant-numeric:tabular-nums;
    }
    .x{ padding:9px 12px 9px 10px; font-size:12px; color:var(--faint); }
    .x:hover{ color:var(--fail); }

    .panel{
      position:absolute; right:0; top:calc(100% + 10px); width:394px; max-width:88vw;
      background:#FFF; border:1px solid var(--line); border-radius:14px;
      box-shadow:0 1px 2px rgba(23,23,20,.05), 0 28px 60px -22px rgba(23,23,20,.45);
      overflow:hidden; display:none;
    }
    .wrap.open .panel{ display:block; animation:rise .22s var(--ease) both; }
    @keyframes rise{ from{ opacity:0; transform:translateY(-6px) } }
    .head{
      display:flex;align-items:center;justify-content:space-between;gap:10px;
      padding:12px 15px; border-bottom:1px solid var(--soft); background:var(--sunk);
    }
    .brand{ font-size:12px; color:var(--muted); }
    .brand b{ color:#171714; font-weight:700; }
    .link{ background:none;border:0;color:var(--muted);font:inherit;font-size:12px;cursor:pointer;
           font-weight:500; transition:color .15s; }
    .link:hover{ color:var(--accent); }

    .row{ display:flex; gap:8px; padding:13px 15px; }
    input{
      flex:1; min-width:0; background:#FFF; border:1px solid var(--line); border-radius:9px;
      color:#171714; font:inherit; font-size:13px; padding:10px 11px;
      transition:border-color .16s var(--ease), box-shadow .16s var(--ease);
    }
    input::placeholder{ color:var(--faint); }
    input:focus{ outline:none; border-color:var(--fill); box-shadow:0 0 0 3px rgba(232,163,61,.16); }
    .go{
      background:var(--fill); color:#2A1B06; border:1px solid #DE9422; border-radius:9px; cursor:pointer;
      font:inherit; font-size:12.5px; font-weight:600; padding:0 15px;
      transition:background .16s var(--ease);
    }
    .go:hover{ background:#EFAE4E; }
    .go:disabled{ opacity:.45; cursor:default; }

    .list{ max-height:336px; overflow-y:auto; }
    .list::-webkit-scrollbar{ width:9px; }
    .list::-webkit-scrollbar-thumb{ background:#DDDDD6; border:2px solid #FFF; border-radius:99px; }

    .item{
      display:flex; align-items:center; gap:11px; padding:11px 15px;
      border-bottom:1px solid var(--soft); cursor:pointer; background:none;
      border-left:0;border-right:0;border-top:0; width:100%; text-align:left;
      color:inherit; font:inherit; transition:background .14s var(--ease);
    }
    .item:hover{ background:var(--tint); }
    .item:hover .q{ color:var(--accent); }
    .item:focus-visible{ outline:2px solid var(--fill); outline-offset:-2px; }
    .q{ font-size:13.5px; font-weight:600; min-width:78px; transition:color .14s; }
    .meta{ font-size:11.5px; color:var(--muted); flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
           font-family:"JetBrains Mono",ui-monospace,Menlo,monospace; }
    .sz{ font-size:11.5px; color:var(--muted); font-variant-numeric:tabular-nums; }
    .tag{
      font-size:10.5px; color:var(--muted); background:var(--sunk); border:1px solid var(--line);
      border-radius:99px; padding:1px 7px;
    }

    .note{ padding:15px; font-size:13px; color:var(--muted); line-height:1.65; }
    .note b{ color:#171714; font-weight:600; }
    .err{ color:var(--fail); }
    .ok{ color:var(--ok); }
    .warn{ color:var(--accent); }
    .title{
      padding:12px 15px; font-size:13px; font-weight:600; border-bottom:1px solid var(--soft);
      overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
    }
    .bar{ height:2px; background:var(--soft); overflow:hidden; }
    .bar i{ display:block; height:100%; width:32%; background:var(--fill); animation:slide 1s linear infinite; }
    @keyframes slide{ from{transform:translateX(-100%)} to{transform:translateX(420%)} }
    @media (prefers-reduced-motion: reduce){
      .bar i{ animation:none; width:100%; opacity:.6 }
      .wrap.open .panel{ animation:none }
    }
  </style>

  <div class="wrap" part="wrap">
    <div class="pill">
      <div class="grip" data-drag></div>
      <button class="btn" id="open"><span class="dot"></span>Grab<span class="count" id="count" hidden>0</span></button>
      <button class="btn x" id="hide" title="Hide until reload">✕</button>
    </div>

    <div class="panel">
      <div class="head">
        <span class="brand"><b>Upsurge Grab</b> · <span id="status">checking…</span></span>
        <button class="link" id="dash">Queue ↗</button>
      </div>
      <div class="row">
        <input id="url" placeholder="Paste a link, or use this page" spellcheck="false" />
        <button class="go" id="analyze">Analyze</button>
      </div>
      <div class="bar" id="bar" hidden><i></i></div>
      <div id="body"><div class="note">Hit <b>Analyze</b> to read every quality this page offers.</div></div>
    </div>
  </div>`;

  const $ = (s) => root.querySelector(s);
  const wrap = $(".wrap"), body = $("#body"), input = $("#url"), bar = $("#bar");
  let lastProbe = null;

  // ---------- position, persisted ----------
  chrome.storage.local.get(["pos", "hidden"], (s) => {
    if (s.hidden) host.style.display = "none";
    if (s.pos) {
      wrap.style.top = s.pos.top;
      wrap.style.right = s.pos.right;
    }
  });

  // ---------- drag ----------
  let drag = null;
  root.querySelector("[data-drag]").addEventListener("pointerdown", (e) => {
    const r = wrap.getBoundingClientRect();
    drag = { dx: e.clientX - r.right, dy: e.clientY - r.top };
    e.target.setPointerCapture(e.pointerId);
  });
  root.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const right = Math.max(4, window.innerWidth - (e.clientX - drag.dx));
    const top = Math.min(Math.max(4, e.clientY - drag.dy), window.innerHeight - 60);
    wrap.style.right = right + "px";
    wrap.style.top = top + "px";
  });
  root.addEventListener("pointerup", () => {
    if (!drag) return;
    drag = null;
    chrome.storage.local.set({ pos: { top: wrap.style.top, right: wrap.style.right } });
  });

  // ---------- open / close ----------
  $("#open").addEventListener("click", () => {
    wrap.classList.toggle("open");
    if (wrap.classList.contains("open")) {
      if (!input.value) input.value = location.href;
      ping();
      showCatches();
    }
  });
  $("#hide").addEventListener("click", () => {
    host.style.display = "none";
    chrome.storage.local.set({ hidden: true });
  });
  $("#dash").addEventListener("click", () => send({ type: "OPEN_DASHBOARD" }));
  document.addEventListener("click", (e) => {
    if (!host.contains(e.target)) wrap.classList.remove("open");
  }, true);

  // ---------- daemon status ----------
  async function ping() {
    const r = await send({ type: "HEALTH" });
    const el = $("#status");
    if (r?.code === "AUTH") {
      el.textContent = "needs a token";
      el.className = "warn";
    } else if (r?.error) {
      el.textContent = "daemon offline";
      el.className = "err";
    } else {
      el.textContent = "connected";
      el.className = "ok";
    }
  }

  // the daemon refuses for reasons the user can act on, so name the reason and
  // the address instead of dumping whatever object came back
  function problem(r) {
    const where = `<b>${esc(hostOf(r.base))}</b>`;
    if (r.code === "OFFLINE")
      return `Can't reach the daemon at ${where}. Start it, or fix the address in the Upsurge Grab popup.`;
    if (r.code === "AUTH")
      return `The daemon at ${where} wants a token. Open Upsurge Grab in the toolbar and paste the
              token it printed at startup.`;
    if (r.code === "LOCAL")
      return `That one only works on the machine running the daemon.`;
    return esc(r.error || "The daemon didn't say why it refused.");
  }

  // ---------- sniffed media ----------
  async function showCatches() {
    const r = await send({ type: "GET_CATCHES" });
    const items = (r?.items || []).filter((i) => i.kind === "manifest" || i.size > 400_000);
    if (!items.length) return;
    body.innerHTML =
      `<div class="title">Caught on this page — ${items.length}</div><div class="list">` +
      items.map((i, n) => `
        <button class="item" data-catch="${n}">
          <span class="q">${esc(i.kind === "manifest" ? "Stream" : i.ext.toUpperCase())}</span>
          <span class="meta">${esc(short(i.url))}</span>
          <span class="sz">${i.size ? bytes(i.size) : "—"}</span>
        </button>`).join("") + "</div>";
    body.querySelectorAll("[data-catch]").forEach((b) =>
      b.addEventListener("click", () => {
        input.value = items[+b.dataset.catch].url;
        analyze();
      }));
  }

  // ---------- analyze ----------
  $("#analyze").addEventListener("click", analyze);
  input.addEventListener("keydown", (e) => e.key === "Enter" && analyze());

  async function analyze() {
    const url = input.value.trim();
    if (!url) return;
    bar.hidden = false;
    body.innerHTML = `<div class="note">Reading available qualities…</div>`;
    const r = await send({ type: "PROBE", url });
    bar.hidden = true;

    if (r?.error) {
      body.innerHTML = `<div class="note ${r.code === "AUTH" ? "warn" : "err"}">${problem(r)}</div>`;
      return;
    }
    if (r.kind === "playlist") {
      body.innerHTML = `<div class="note"><b>${esc(r.title)}</b><br/>${r.count} videos.
        <br/><br/>Open the queue to pull the whole playlist.</div>`;
      return;
    }

    lastProbe = { url, kind: r.kind, title: r.title };
    const fmts = r.formats || [];
    body.innerHTML =
      `<div class="title">${esc(r.title)}</div><div class="list">` +
      fmts.map((f, n) => `
        <button class="item" data-fmt="${n}">
          <span class="q">${esc(f.label)}</span>
          <span class="meta">${esc([f.ext, f.vcodec, f.acodec].filter(Boolean).join(" · "))}</span>
          ${f.tbr ? `<span class="tag">${f.tbr}k</span>` : ""}
          <span class="sz">${f.filesize ? bytes(f.filesize) : "—"}</span>
        </button>`).join("") + "</div>";

    body.querySelectorAll("[data-fmt]").forEach((b) =>
      b.addEventListener("click", () => queue(fmts[+b.dataset.fmt])));
  }

  async function queue(fmt) {
    const r = await send({
      type: "DOWNLOAD",
      payload: {
        url: lastProbe.url,
        kind: lastProbe.kind,
        selector: fmt.selector === "direct" ? null : fmt.selector,
        title: lastProbe.title,
        audio_only: fmt.type === "audio",
      },
    });
    body.innerHTML = r?.error
      ? `<div class="note ${r.code === "AUTH" ? "warn" : "err"}">${problem(r)}</div>`
      : `<div class="note ok">Queued <b>${esc(fmt.label)}</b>.
         <button class="link" id="d2">Open the queue ↗</button></div>`;
    const d2 = $("#d2");
    if (d2) d2.addEventListener("click", () => send({ type: "OPEN_DASHBOARD" }));
  }

  // ---------- from the service worker ----------
  chrome.runtime.onMessage.addListener((m) => {
    if (m.type === "GRAB_COUNT") {
      const c = $("#count");
      c.hidden = !m.count;
      c.textContent = m.count;
      wrap.classList.toggle("armed", m.count > 0);
    }
    if (m.type === "GRAB_OPEN_FOR") {
      host.style.display = "";
      wrap.classList.add("open");
      input.value = m.url;
      analyze();
    }
  });

  const send = (msg) => new Promise((res) => chrome.runtime.sendMessage(msg, res));
  const bytes = (n) => {
    const u = ["B", "KB", "MB", "GB"];
    let i = 0;
    while (n >= 1024 && i < 3) { n /= 1024; i++; }
    return n.toFixed(i ? 1 : 0) + " " + u[i];
  };
  const short = (u) => { try { const p = new URL(u); return p.hostname + p.pathname.slice(-34); } catch { return u.slice(0, 46); } };
  const hostOf = (b) => { try { return new URL(b).host; } catch { return b || "the daemon"; } };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
})();
