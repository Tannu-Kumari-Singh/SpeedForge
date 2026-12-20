const NATIVE_HOST_NAME = "com.dualdl.host";
const DEFAULTS = {
  port: 9742,
  token: "",
  minSizeMb: 2,
  mediaSnifferEnabled: false,
  excludedDomains: ["localhost", "127.0.0.1"],
  excludedExts: ["html", "htm", "crx", "xpi", "txt", "svg"]
};

async function load() {
  const s = { ...DEFAULTS, ...(await chrome.storage.local.get(DEFAULTS)) };
  document.getElementById("port").value = s.port;
  document.getElementById("token").value = s.token;
  document.getElementById("minSizeMb").value = s.minSizeMb;
  document.getElementById("mediaSnifferEnabled").checked = Boolean(s.mediaSnifferEnabled);
  document.getElementById("excludedDomains").value = (s.excludedDomains || []).join(", ");
  document.getElementById("excludedExts").value = (s.excludedExts || []).join(", ");
}

document.getElementById("save").addEventListener("click", async () => {
  const port = Number(document.getElementById("port").value) || 9742;
  const token = document.getElementById("token").value.trim();
  const minSizeMb = Number(document.getElementById("minSizeMb").value) || 0;
  let mediaSnifferEnabled = document.getElementById("mediaSnifferEnabled").checked;
  if (mediaSnifferEnabled && chrome.permissions?.request) {
    try {
      const ok = await chrome.permissions.request({ permissions: ["webRequest"] });
      if (!ok) {
        mediaSnifferEnabled = false;
        document.getElementById("mediaSnifferEnabled").checked = false;
      } else {
        chrome.runtime.sendMessage({ cmd: "enable_sniffer" }).catch(() => {});
      }
    } catch {
      mediaSnifferEnabled = false;
    }
  }
  const excludedDomains = document.getElementById("excludedDomains").value
    .split(",").map((x) => x.trim()).filter(Boolean);
  const excludedExts = document.getElementById("excludedExts").value
    .split(",").map((x) => x.trim().replace(/^\./, "")).filter(Boolean);
  await chrome.storage.local.set({
    port,
    token,
    minSizeMb,
    mediaSnifferEnabled,
    excludedDomains,
    excludedExts
  });
  const msg = document.getElementById("msg");
  msg.style.color = "#22c55e";
  msg.textContent = "Saved!";
});

document.getElementById("pairCompanion").addEventListener("click", async () => {
  const msg = document.getElementById("msg");
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, { cmd: "ensure_daemon" });
    if (res && res.ok && res.token) {
      const port = Number(res.port) || 9742;
      await chrome.storage.local.set({ port, token: res.token, companionMode: res.mode || "full" });
      document.getElementById("port").value = port;
      document.getElementById("token").value = res.token;
      msg.style.color = "#22c55e";
      msg.textContent = "Companion paired and online!";
      return;
    }
    throw new Error(res?.error || "Companion did not return credentials");
  } catch (err) {
    msg.style.color = "#ef4444";
    msg.textContent = `Not paired (${err.message}). Click Companion Setup Guide.`;
  }
});

document.getElementById("testConn").addEventListener("click", async () => {
  const port = Number(document.getElementById("port").value) || 9742;
  const token = document.getElementById("token").value.trim();
  const msg = document.getElementById("msg");
  try {
    const resp = await fetch(`http://127.0.0.1:${port}/api/interfaces`, {
      headers: { Authorization: `Bearer ${token}` },
      signal: AbortSignal.timeout(2000)
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const data = await resp.json();
    msg.style.color = "#22c55e";
    msg.textContent = `Connected! ${(data.interfaces || []).length} adapter(s) ready.`;
  } catch (err) {
    msg.style.color = "#ef4444";
    msg.textContent = `Failed: ${err.message}`;
  }
});

document.getElementById("openSetup").addEventListener("click", () => {
  chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
});

load();
