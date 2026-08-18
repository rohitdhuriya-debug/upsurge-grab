const send = (m) => new Promise((r) => chrome.runtime.sendMessage(m, r));
const $ = (id) => document.getElementById(id);

let conf = { base: "", token: "" };

(async () => {
  conf = (await send({ type: "GET_SETTINGS" })) || conf;
  $("base").value = conf.base || "";
  $("token").value = conf.token || "";
  refresh();
})();

async function refresh() {
  const stat = $("stat"), msg = $("msg"), hint = $("hint");
  stat.className = "stat";
  msg.textContent = "Checking the daemon…";
  $("jobs").textContent = "—";
  hint.textContent = "";

  const health = await send({ type: "HEALTH" });
  const where = hostOf(health?.base || conf.base);

  if (health?.code === "AUTH") {
    stat.className = "stat down";
    msg.textContent = "Token needed";
    hint.textContent =
      `${where} is refusing calls without a token. Paste the token the daemon printed at startup below.`;
    return;
  }
  if (health?.error) {
    stat.className = "stat down";
    msg.textContent = "Daemon offline";
    hint.textContent = health.code === "OFFLINE"
      ? `Nothing answered at ${where}. Start the download manager, or fix the address below.`
      : health.error;
    return;
  }

  stat.className = "stat up";
  msg.textContent = "Connected on " + where;
  // reached over a tunnel: the desktop-only actions stay on the Mac itself
  if (health?.local === false) hint.textContent = "Reached over the network — Reveal in Finder only works on the Mac.";

  const q = await send({ type: "JOBS" });
  const jobs = q?.jobs || [];
  const live = jobs.filter((j) => j.status === "running").length;
  $("jobs").textContent =
    jobs.length ? `${live} downloading · ${jobs.length} in the queue` : "Queue is empty";
}

$("dash").addEventListener("click", () =>
  send({ type: "OPEN_DASHBOARD" }).then(() => window.close()));

$("show").addEventListener("click", async () => {
  await chrome.storage.local.set({ hidden: false });
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  chrome.tabs.reload(tab.id);
  window.close();
});

$("save").addEventListener("click", async () => {
  const saved = $("saved");
  saved.className = "";
  saved.textContent = "Saving…";

  const res = await send({ type: "SET_SETTINGS", base: $("base").value, token: $("token").value });
  $("base").value = res?.base || "";
  await refresh();

  // on this Mac the worker may have paired itself during that health check,
  // so read the token back rather than leaving a stale field behind
  const now = await send({ type: "GET_SETTINGS" });
  conf = now || conf;
  $("token").value = conf.token || "";
  saved.className = $("stat").classList.contains("up") ? "good" : "bad";
  saved.textContent = $("stat").classList.contains("up")
    ? "Saved — talking to " + hostOf(conf.base) + "."
    : "Saved, but the daemon didn't answer.";
});

function hostOf(base) {
  try { return new URL(base).host; } catch { return base || "the daemon"; }
}
