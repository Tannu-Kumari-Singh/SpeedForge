const NATIVE_HOST_NAME = "com.dualdl.host";

const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: "",
  minSizeMb: 2,
  excludedDomains: ["localhost", "127.0.0.1"],
  excludedExts: ["html", "htm", "crx", "xpi", "txt", "svg"]
};

async function getSettings() {
  const stored = await chrome.storage.local.get(DEFAULT_SETTINGS);
  return { ...DEFAULT_SETTINGS, ...stored };
}

async function ensureDaemonViaNativeHost() {
  if (!chrome.runtime?.sendNativeMessage) return null;
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, {
      cmd: "ensure_daemon"
    });
    if (res && res.ok && res.token) {
      await chrome.storage.local.set({
        port: Number(res.port) || 9742,
        token: res.token
      });
      return { port: Number(res.port) || 9742, token: res.token };
    }
  } catch {
    // Native host not installed; fall back to manually configured daemon settings
  }
  return null;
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

function notifyUser(title, message) {
  chrome.notifications.create({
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
    return settings;
  }
  if (allowAutoLaunch) {
    const native = await ensureDaemonViaNativeHost();
    if (native) {
      settings = { ...settings, ...native };
      if (await isDaemonOnline(settings.port)) {
        return settings;
      }
    }
  }
  return null;
}

chrome.runtime.onInstalled.addListener(async () => {
  chrome.contextMenus.create({
    id: "dual_dl_send",
    title: "Download with SpeedForge (Wi-Fi + 5G)",
    contexts: ["link", "video", "audio"]
  });
  await ensureDaemonViaNativeHost();
});

chrome.runtime.onStartup.addListener(async () => {
  await ensureDaemonViaNativeHost();
});

chrome.contextMenus.onClicked.addListener(async (info) => {
  if (info.menuItemId !== "dual_dl_send") return;
  const targetUrl = info.linkUrl || info.srcUrl;
  if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) return;

  const ready = await resolveReadySettings(true);
  if (!ready) {
    const settings = await getSettings();
    if (!settings.token) {
      notifyUser("SpeedForge Setup Required", "Install Native Host or paste server token in options.");
      chrome.runtime.openOptionsPage();
    } else {
      notifyUser("SpeedForge Offline", "Start the local server: python dual_dl.py --server");
    }
    return;
  }

  try {
    const res = await sendToDaemon({
      url: targetUrl,
      filename: "",
      referer: info.pageUrl || "",
      settings: ready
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

    let settings = await getSettings();
    if (!settings.enabled) return;
    if (isExcludedDomain(targetUrl, settings.excludedDomains)) return;

    const ext = getExtensionFromUrl(targetUrl, item.filename);
    if (ext && settings.excludedExts.map((e) => e.toLowerCase()).includes(ext)) return;

    const minBytes = Math.max(0, Number(settings.minSizeMb || 0)) * 1024 * 1024;
    if (item.fileSize && item.fileSize > 0 && item.fileSize < minBytes) return;

    const ready = await resolveReadySettings(true);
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
