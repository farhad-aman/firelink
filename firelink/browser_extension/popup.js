const box = document.getElementById("catch");
const statusEl = document.getElementById("status");

chrome.storage.local.get("catchDownloads").then(({ catchDownloads }) => {
  box.checked = Boolean(catchDownloads);
});
box.addEventListener("change", () => {
  chrome.storage.local.set({ catchDownloads: box.checked });
});

chrome.runtime.sendMessage({ type: "ping" }, (reply) => {
  if (chrome.runtime.lastError || !reply || !reply.ok) {
    const detail = (reply && reply.message) || (chrome.runtime.lastError && chrome.runtime.lastError.message) || "";
    const missing = !detail || /not connected|not found|forbidden|specified native messaging host/i.test(detail);
    statusEl.className = "err";
    statusEl.textContent = missing
      ? "● Not connected — run firelink browser install"
      : `● Error: ${detail}`;
    return;
  }
  statusEl.className = "ok";
  statusEl.textContent = "● Connected to firelink";
});
