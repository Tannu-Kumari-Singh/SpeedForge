const NATIVE_HOST_NAME = "com.dualdl.host";

const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: "",
  companionMode: "full",
  minSizeMb: 2,
  excludedDomains: ["localhost", "127.0.0.1"],
  excludedExts: ["html", "htm", "crx", "xpi", "txt", "svg"]
};

async function getSettings() {
  const stored = await chrome.storage.local.get(DEFAULT_SETTINGS);
  return { ...DEFAULT_SETTINGS, ...stored };
}

async function ensureDaemonViaNativeHost() {
  if (!chrome.runtime?.sendNativeMessage) {
    return { ok: false, reason: "unsupported" };
  }
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, {
      cmd: "ensure_daemon"
    });
    if (res && res.ok && res.token) {
      const creds = {
        port: Number(res.port) || 9742,
        token: res.token,
        companionMode: res.mode || "full"
      };
      await chrome.storage.local.set(creds);
      return { ok: true, credentials: creds };
    }
    return { ok: false, reason: "daemon_error", error: res?.error || "Failed to start daemon" };
  } catch (err) {
    const msg = String(err?.message || err || "").toLowerCase();
    const notInstalled =
      msg.includes("not found") ||
      msg.includes("specified native messaging host") ||
      msg.includes("exited");
    return {
      ok: false,
      reason: notInstalled ? "not_installed" : "error",
      error: msg
    };
  }
}

function getExtensionFromUrl(urlStr, filename) {
  const candidate = filename || (() => {
    try {
      return new URL(urlStr).pathname.split("/").pop() || "";
    } catch {
      return "";
    }
  })();
  const dot = candidate.lastIndexOf(".");
  return dot >= 0 ? candidate.slice(dot + 1).toLowerCase() : "";
}

function isExcludedDomain(urlStr, excludedDomains) {
  try {
    const host = new URL(urlStr).hostname.toLowerCase();
    return excludedDomains.some((d) => {
      const clean = d.trim().toLowerCase();
      return clean && (host === clean || host.endsWith("." + clean));
    });
  } catch {
    return true;
  }
}

async function isDaemonOnline(port) {
  try {
    const resp = await fetch(`http://127.0.0.1:${port}/api/health`, {
      signal: AbortSignal.timeout(1200)
    });
    if (!resp.ok) return false;
    const data = await resp.json();
    return Boolean(data && data.ok);
  } catch {
    return false;
  }
}

async function collectCookiesHeader(urlStr) {
  try {
    const cookies = await chrome.cookies.getAll({ url: urlStr });
    if (!cookies || cookies.length === 0) return "";
    return cookies.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch {
    return "";
  }
}

function notifyUser(title, message, idPrefix = "sf_info") {
  chrome.notifications.create(`${idPrefix}_${Date.now()}`, {
    type: "basic",
    iconUrl: "icons/icon128.png",
    title,
    message
  });
}

async function sendToDaemon({ url, filename, referer, settings }) {
  const cookieHeader = await collectCookiesHeader(url);
  const resp = await fetch(`http://127.0.0.1:${settings.port}/api/downloads`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${settings.token}`
    },
    body: JSON.stringify({
      url,
      filename: filename || undefined,
      cookies: cookieHeader || undefined,
      referer: referer || undefined,
      user_agent: navigator.userAgent,
      source: "extension",
      auto_start: true
    })
  });
  if (!resp.ok) {
    const text = await resp.text();
    throw new Error(`HTTP ${resp.status}: ${text}`);
  }
  return resp.json();
}

async function resolveReadySettings(allowAutoLaunch = true) {
  let settings = await getSettings();
  if (settings.token && (await isDaemonOnline(settings.port))) {
    return { settings, nativeResult: { ok: true } };
  }
  if (allowAutoLaunch) {
    const native = await ensureDaemonViaNativeHost();
    if (native.ok && native.credentials) {
      settings = { ...settings, ...native.credentials };
      if (await isDaemonOnline(settings.port)) {
        return { settings, nativeResult: native };
      }
    }
    return { settings: null, nativeResult: native };
  }
  return { settings: null, nativeResult: { ok: false, reason: "offline" } };
}

chrome.runtime.onInstalled.addListener(async (details) => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "dual_dl_send",
      title: "Download with SpeedForge (Wi-Fi + 5G)",
      contexts: ["link", "video", "audio"]
    });
  });

  const res = await ensureDaemonViaNativeHost();
  if (details.reason === "install" && !res.ok) {
    chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
  }
});

chrome.runtime.onStartup.addListener(async () => {
  await ensureDaemonViaNativeHost();
});

chrome.notifications.onClicked.addListener((notificationId) => {
  if (notificationId.startsWith("sf_setup")) {
    chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
  }
});

chrome.contextMenus.onClicked.addListener(async (info) => {
  if (info.menuItemId !== "dual_dl_send") return;
  const targetUrl = info.linkUrl || info.srcUrl;
  if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) return;

  const { settings, nativeResult } = await resolveReadySettings(true);
  if (!settings) {
    if (nativeResult.reason === "not_installed") {
      chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
      notifyUser(
        "SpeedForge Companion Needed",
        "Install the Windows Companion in the opened setup tab to bond Wi-Fi + 5G.",
        "sf_setup"
      );
    } else {
      notifyUser(
        "SpeedForge Offline",
        "Click this notification to open the SpeedForge setup guide.",
        "sf_setup"
      );
    }
    return;
  }

  try {
    const res = await sendToDaemon({
      url: targetUrl,
      filename: "",
      referer: info.pageUrl || "",
      settings
    });
    notifyUser("Queued in SpeedForge", res.job?.filename || targetUrl);
  } catch (err) {
    notifyUser("SpeedForge Error", String(err));
  }
});

chrome.downloads.onCreated.addListener(async (item) => {
  try {
    if (item.byExtensionId) return;
    const targetUrl = item.finalUrl || item.url;
    if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) return;

    const settings = await getSettings();
    if (!settings.enabled) return;
    if (isExcludedDomain(targetUrl, settings.excludedDomains)) return;

    const ext = getExtensionFromUrl(targetUrl, item.filename);
    if (ext && settings.excludedExts.map((e) => e.toLowerCase()).includes(ext)) return;

    const minBytes = Math.max(0, Number(settings.minSizeMb || 0)) * 1024 * 1024;
    if (item.fileSize && item.fileSize > 0 && item.fileSize < minBytes) return;

    const { settings: ready } = await resolveReadySettings(true);
    if (!ready) return;

    await chrome.downloads.cancel(item.id);
    await chrome.downloads.erase({ id: item.id });

    const leafName = item.filename ? item.filename.replace(/\\/g, "/").split("/").pop() : "";
    const res = await sendToDaemon({
      url: targetUrl,
      filename: leafName,
      referer: item.referrer || "",
      settings: ready
    });
    notifyUser("Sent to SpeedForge", res.job?.filename || leafName || targetUrl);
  } catch (err) {
    notifyUser("SpeedForge Hand-off Failed", String(err));
  }
});
