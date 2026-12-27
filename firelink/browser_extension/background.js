const HOST = "io.firelink.host";
const SENDABLE = /^(https?|ftps?|sftp|magnet):/i;
const CATCHABLE = /^(https?|ftps?|sftp):/i;
const HANDBACK_KEY = "handedBack";
const HANDBACK_TTL_MS = 60_000;
let badgeTimer = null;
const memoryHandedBack = {};

async function loadHandedBack() {
  if (chrome.storage.session) {
    const data = await chrome.storage.session.get(HANDBACK_KEY);
    return data[HANDBACK_KEY] || {};
  }
  return memoryHandedBack;
}

async function saveHandedBack(map) {
  if (chrome.storage.session) {
    await chrome.storage.session.set({ [HANDBACK_KEY]: map });
    return;
  }
  for (const key of Object.keys(memoryHandedBack)) delete memoryHandedBack[key];
  Object.assign(memoryHandedBack, map);
}

async function markHandedBack(url) {
  const now = Date.now();
  const existing = await loadHandedBack();
  const map = {};
  for (const [key, ts] of Object.entries(existing)) {
    if (now - ts < HANDBACK_TTL_MS) map[key] = ts;
  }
  map[url] = now;
  await saveHandedBack(map);
}

async function consumeHandedBack(urls) {
  const now = Date.now();
  const existing = await loadHandedBack();
  const map = {};
  let matched = false;
  for (const [key, ts] of Object.entries(existing)) {
    if (now - ts >= HANDBACK_TTL_MS) continue;
    if (urls.includes(key)) {
      matched = true;
    } else {
      map[key] = ts;
    }
  }
  if (matched) await saveHandedBack(map);
  return matched;
}

function flashBadge(ok) {
  if (!chrome.action || !chrome.action.setBadgeText) return;
  if (badgeTimer) clearTimeout(badgeTimer);
  chrome.action.setBadgeText({ text: ok ? "✓" : "!" });
  chrome.action.setBadgeBackgroundColor({ color: ok ? "#2e9f63" : "#d94f4f" });
  badgeTimer = setTimeout(() => {
    chrome.action.setBadgeText({ text: "" });
    badgeTimer = null;
  }, 3000);
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: "link", title: "Download with firelink", contexts: ["link"] });
    chrome.contextMenus.create({ id: "media", title: "Download with firelink", contexts: ["video", "audio", "image"] });
    chrome.contextMenus.create({ id: "page", title: "Download this page with firelink", contexts: ["page"] });
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  let url = "";
  if (info.menuItemId === "media") {
    url = info.srcUrl || info.linkUrl || info.pageUrl;
  } else if (info.menuItemId === "link") {
    url = info.linkUrl || info.srcUrl || info.pageUrl;
  } else {
    url = info.pageUrl || (tab ? tab.url : "");
  }
  const referrer = info.frameUrl || (tab ? tab.url : "");
  const cookieStoreId = tab && tab.cookieStoreId ? tab.cookieStoreId : "";
  send(url, referrer, Boolean(tab && tab.incognito), "", cookieStoreId);
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.type !== "ping") return false;
  chrome.runtime.sendNativeMessage(HOST, { action: "ping" }, (reply) => {
    if (chrome.runtime.lastError || !reply) {
      const detail = chrome.runtime.lastError ? chrome.runtime.lastError.message : "";
      sendResponse({ ok: false, message: detail || "not connected" });
      return;
    }
    sendResponse({ ok: Boolean(reply.ok), message: reply.message || "connected" });
  });
  return true;
});

async function interceptDownload(item) {
  if (item.byExtensionId === chrome.runtime.id) return false;
  const url = item.finalUrl || item.url;
  if (!CATCHABLE.test(url)) return false;
  const candidates = [item.url, item.finalUrl].filter(Boolean);
  if (await consumeHandedBack(candidates)) return false;
  const { catchDownloads } = await chrome.storage.local.get("catchDownloads");
  if (!catchDownloads) return false;
  try {
    await chrome.downloads.cancel(item.id);
  } catch (error) {
    return false;
  }
  try {
    await chrome.downloads.erase({ id: item.id });
  } catch (error) {
    console.warn("firelink could not erase cancelled download:", error);
  }
  const result = await send(url, item.referrer, Boolean(item.incognito), item.filename || "", item.cookieStoreId || "");
  if (!result.ok && !result.skipped && !item.incognito) {
    await markHandedBack(url);
    chrome.downloads.download({ url });
  }
  return true;
}

if (chrome.downloads.onDeterminingFilename) {
  chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
    interceptDownload(item).then((handled) => {
      if (!handled) suggest();
    }).catch((error) => {
      console.error("firelink intercept failed:", error);
      suggest();
    });
    return true;
  });
} else {
  chrome.downloads.onCreated.addListener((item) => {
    interceptDownload(item).catch((error) => {
      console.error("firelink intercept failed:", error);
    });
  });
}

async function cookieHeader(url, incognito, cookieStoreId = "") {
  try {
    const query = { url };
    if (cookieStoreId) {
      query.storeId = cookieStoreId;
    } else if (incognito) {
      const stores = await chrome.cookies.getAllCookieStores();
      const privateStore = stores.find((s) => s.id === "firefox-private" || s.id === "1");
      if (!privateStore) return "";
      query.storeId = privateStore.id;
    }
    let cookies;
    try {
      cookies = await chrome.cookies.getAll({ ...query, partitionKey: {} });
    } catch (error) {
      cookies = await chrome.cookies.getAll(query);
    }
    return cookies.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch (error) {
    console.warn("firelink could not read cookies:", error);
    return "";
  }
}

async function send(url, referrer, incognito = false, filename = "", cookieStoreId = "") {
  if (!url || !SENDABLE.test(url)) {
    flashBadge(false);
    notify("firelink", "Only http, https, ftp, ftps, sftp and magnet links can be sent.");
    return { ok: false, skipped: false };
  }
  const message = {
    url,
    referrer: referrer || "",
    cookies: /^magnet:/i.test(url) ? "" : await cookieHeader(url, incognito, cookieStoreId),
    userAgent: navigator.userAgent,
  };
  if (filename) message.filename = filename;
  return new Promise((resolve) => {
    chrome.runtime.sendNativeMessage(HOST, message, (reply) => {
      if (chrome.runtime.lastError || !reply) {
        const errText = chrome.runtime.lastError ? chrome.runtime.lastError.message : "";
        const missing = !errText || /not found|forbidden|specified native messaging host/i.test(errText);
        flashBadge(false);
        notify(
          "firelink is not connected",
          missing
            ? "Run `firelink browser install` in a terminal, then try again."
            : errText
        );
        resolve({ ok: false, skipped: false });
        return;
      }
      flashBadge(Boolean(reply.ok || reply.skipped));
      notify(
        reply.ok ? "Sent to firelink" : reply.skipped ? "Skipped by firelink" : "firelink could not take it",
        reply.message || url
      );
      resolve({ ok: Boolean(reply.ok), skipped: Boolean(reply.skipped) });
    });
  });
}

function notify(title, message) {
  chrome.notifications.create({ type: "basic", iconUrl: "icon128.png", title, message: message || "" });
}
