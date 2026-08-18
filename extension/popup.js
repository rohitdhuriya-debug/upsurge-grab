const send = (m) => new Promise((r) => chrome.runtime.sendMessage(m, r));

(async () => {
  const stat = document.getElementById("stat");
  const msg = document.getElementById("msg");
  const health = await send({ type: "HEALTH" });

  if (health?.error) {
    stat.className = "stat down";
    msg.textContent = "Daemon offline";
    document.getElementById("hint").textContent =
      "Run start.bat (or start.sh) to bring the download manager up on port 8899.";
  } else {
    stat.className = "stat up";
    msg.textContent = "Connected on 127.0.0.1:8899";
    const q = await send({ type: "JOBS" });
    const jobs = q?.jobs || [];
    const live = jobs.filter((j) => j.status === "running").length;
    document.getElementById("jobs").textContent =
      jobs.length ? `${live} downloading · ${jobs.length} in the queue` : "Queue is empty";
  }
})();

document.getElementById("dash").addEventListener("click", () =>
  send({ type: "OPEN_DASHBOARD" }).then(() => window.close()));

document.getElementById("show").addEventListener("click", async () => {
  await chrome.storage.local.set({ hidden: false });
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  chrome.tabs.reload(tab.id);
  window.close();
});
