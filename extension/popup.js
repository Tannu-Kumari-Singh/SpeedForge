const NATIVE_HOST_NAME = "com.dualdl.host";
const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: "",
  companionMode: "full"
};

let manualBoxExpanded = false;

function escHtml(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

async function tryNativePair() {
  if (!chrome.runtime?.sendNativeMessage) return null;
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
      return creds;
    }
  } catch {
    // Companion missing or not yet registered
  }
  return null;
}

function fmtBytes(n) {
  if (!n || n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  let val = n;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
}

function fmtSpeed(bps) {
  if (!bps || bps <= 0) return "0.0 MB/s";
  const mbps = (bps * 8) / 1_000_000;
  const mbs = bps / (1024 * 1024);
  return `${mbs.toFixed(1)} MB/s (${mbps.toFixed(0)} Mbps)`;
}

async function getSettings() {
  return { ...DEFAULT_SETTINGS, ...(await chrome.storage.local.get(DEFAULT_SETTINGS)) };
}

async function apiCall(settings, path, method = "GET", body = null) {
  const headers = { Authorization: `Bearer ${settings.token}` };
  const opts = { method, headers, signal: AbortSignal.timeout(2500) };
  if (body !== null) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(`http://127.0.0.1:${settings.port}${path}`, opts);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

function openSetupTab() {
  chrome.tabs.create({ url: chrome.runtime.getURL("setup.html") });
}

function showOfflineState(hasToken) {
  const companionSetup = document.getElementById("companionSetup");
  const tokenSetup = document.getElementById("tokenSetup");
  const addBar = document.getElementById("addBar");
  const toolbarRow = document.getElementById("toolbarRow");
  const openDash = document.getElementById("openDash");

  companionSetup.style.display = "block";
  tokenSetup.style.display = manualBoxExpanded || hasToken ? "block" : "none";
  addBar.style.display = "none";
  toolbarRow.style.display = "none";
  openDash.style.display = "none";
}

async function refresh() {
  let settings = await getSettings();
  const badge = document.getElementById("statusBadge");
  const companionSetup = document.getElementById("companionSetup");
  const tokenSetup = document.getElementById("tokenSetup");
  const addBar = document.getElementById("addBar");
  const toolbarRow = document.getElementById("toolbarRow");
  const openDash = document.getElementById("openDash");
  const ifacesBox = document.getElementById("ifacesBox");
  const jobsList = document.getElementById("jobsList");
  const speedTotal = document.getElementById("speedTotal");

  document.getElementById("toggleEnabled").checked = Boolean(settings.enabled);

  let healthy = false;
  try {
    const h = await fetch(`http://127.0.0.1:${settings.port}/api/health`, {
      signal: AbortSignal.timeout(900)
    });
    healthy = h.ok;
  } catch {
    healthy = false;
  }

  if (!healthy || !settings.token) {
    const paired = await tryNativePair();
    if (paired) {
      settings = { ...settings, ...paired };
      healthy = true;
    }
  }

  if (!healthy) {
    badge.textContent = "Offline";
    badge.className = "badge offline";
    showOfflineState(Boolean(settings.token));
    ifacesBox.textContent = "";
    jobsList.innerHTML = "";
    speedTotal.textContent = "Offline";
    return;
  }

  if (!settings.token) {
    badge.textContent = "Setup Needed";
    badge.className = "badge offline";
    showOfflineState(false);
    ifacesBox.textContent = "Background engine online — complete pairing via Setup Guide or paste token.";
    return;
  }

  try {
    const [ifRes, dlRes, cfgRes] = await Promise.all([
      apiCall(settings, "/api/interfaces"),
      apiCall(settings, "/api/downloads"),
      apiCall(settings, "/api/settings").catch(() => null)
    ]);

    badge.textContent = "Online";
    badge.className = "badge online";
    companionSetup.style.display = "none";
    tokenSetup.style.display = "none";
    addBar.style.display = "flex";
    toolbarRow.style.display = "flex";
    openDash.style.display = "inline";
    openDash.onclick = (e) => {
      e.preventDefault();
      chrome.tabs.create({
        url: `http://127.0.0.1:${settings.port}/#token=${encodeURIComponent(settings.token)}`
      });
    };

    if (cfgRes?.settings?.default_download_dir) {
      const folder = cfgRes.settings.default_download_dir;
      const shortFolder = folder.length > 36 ? "..." + folder.slice(-33) : folder;
      const hint = document.getElementById("saveDirHint");
      hint.textContent = `Save to: ${shortFolder}`;
      hint.title = folder;
    }

    const ifaces = ifRes.interfaces || [];
    ifacesBox.textContent = ifaces.length
      ? "Adapters: " + ifaces.map((i) => `${i.name} (${i.ip})`).join(" + ")
      : "No active adapters detected";

    const jobs = dlRes.jobs || [];
    const totalBps = jobs
      .filter((j) => j.status === "downloading")
      .reduce((acc, j) => acc + (j.speed_bps || 0), 0);
    speedTotal.textContent = fmtSpeed(totalBps);

    if (!jobs.length) {
      jobsList.innerHTML =
        '<div class="empty">No downloads yet. Paste a URL above or click a download link in Edge.</div>';
      return;
    }

    jobsList.innerHTML = "";
    for (const job of jobs) {
      const card = document.createElement("div");
      card.className = "job";

      const splitParts = Object.entries(job.interfaces || {}).map(
        ([name, st]) => `${escHtml(name)}: ${fmtBytes(st.bytes)} (${fmtSpeed(st.bps)})`
      );
      const safePct = Math.max(0, Math.min(100, Number(job.progress_pct) || 0));
      const safeTitle = escHtml(job.filename || job.url);
      const safeStatus = escHtml(job.status);

      card.innerHTML = `
        <div class="job-top">
          <div class="job-name" title="${safeTitle}">${safeTitle}</div>
          <div class="job-status">${safeStatus}</div>
        </div>
        <div class="bar-bg"><div class="bar-fill" style="width:${safePct}%"></div></div>
        <div class="job-meta">
          <span>${fmtBytes(job.completed_bytes)} / ${job.total_size ? fmtBytes(job.total_size) : "?"} (${safePct}%)</span>
          <span>${job.status === "downloading" ? fmtSpeed(job.speed_bps) : ""}</span>
        </div>
        ${splitParts.length ? `<div class="iface-split">${splitParts.join(" | ")}</div>` : ""}
        ${job.error ? `<div class="iface-split" style="color:#ef4444;">${escHtml(job.error)}</div>` : ""}
        <div class="job-actions"></div>
      `;

      const actions = card.querySelector(".job-actions");
      const addBtn = (label, fn) => {
        const b = document.createElement("button");
        b.textContent = label;
        b.onclick = async () => {
          await fn();
          refresh();
        };
        actions.appendChild(b);
      };

      if (job.status === "awaiting_save") {
        addBtn("Start Here", () =>
          apiCall(settings, `/api/downloads/${job.id}/confirm`, "POST", { start_now: true })
        );
      }
      if (job.status === "downloading" || job.status === "queued") {
        addBtn("Pause", () => apiCall(settings, `/api/downloads/${job.id}/pause`, "POST"));
      }
      if (job.status === "paused" || job.status === "failed") {
        addBtn("Resume", () => apiCall(settings, `/api/downloads/${job.id}/resume`, "POST"));
      }
      if (job.status === "completed") {
        addBtn("Open Folder", () =>
          apiCall(settings, `/api/downloads/${job.id}/open-folder`, "POST")
        );
      }
      if (
        job.status === "downloading" ||
        job.status === "queued" ||
        job.status === "paused" ||
        job.status === "awaiting_save"
      ) {
        addBtn("Cancel", () => apiCall(settings, `/api/downloads/${job.id}/cancel`, "POST"));
      } else {
        addBtn("Remove", () => apiCall(settings, `/api/downloads/${job.id}`, "DELETE"));
      }

      jobsList.appendChild(card);
    }
  } catch {
    badge.textContent = "Auth Error";
    badge.className = "badge offline";
    manualBoxExpanded = true;
    showOfflineState(true);
    ifacesBox.textContent = "Token rejected — run Companion Setup Guide or update token below.";
  }
}

document.getElementById("toggleEnabled").addEventListener("change", async (e) => {
  await chrome.storage.local.set({ enabled: e.target.checked });
});

document.getElementById("openSetupBtn").addEventListener("click", openSetupTab);

document.getElementById("toggleManualLink").addEventListener("click", (e) => {
  e.preventDefault();
  manualBoxExpanded = !manualBoxExpanded;
  document.getElementById("tokenSetup").style.display = manualBoxExpanded ? "block" : "none";
});

document.getElementById("saveQuickToken").addEventListener("click", async () => {
  const val = document.getElementById("quickToken").value.trim();
  if (val) {
    await chrome.storage.local.set({ token: val });
    manualBoxExpanded = false;
    refresh();
  }
});

document.getElementById("quickAddBtn").addEventListener("click", async () => {
  const inp = document.getElementById("quickUrl");
  const rawUrl = inp.value.trim();
  if (!rawUrl) return;
  const settings = await getSettings();
  try {
    await apiCall(settings, "/api/downloads", "POST", {
      url: rawUrl,
      source: "extension",
      auto_start: true
    });
    inp.value = "";
    refresh();
  } catch (err) {
    document.getElementById("ifacesBox").textContent = `Add failed: ${err.message}`;
  }
});

document.getElementById("pauseAllBtn").addEventListener("click", async () => {
  const settings = await getSettings();
  try {
    const dlRes = await apiCall(settings, "/api/downloads");
    for (const j of dlRes.jobs || []) {
      if (j.status === "downloading" || j.status === "queued") {
        await apiCall(settings, `/api/downloads/${j.id}/pause`, "POST");
      }
    }
    refresh();
  } catch {}
});

document.getElementById("clearDoneBtn").addEventListener("click", async () => {
  const settings = await getSettings();
  try {
    const dlRes = await apiCall(settings, "/api/downloads");
    for (const j of dlRes.jobs || []) {
      if (j.status === "completed" || j.status === "cancelled" || j.status === "failed") {
        await apiCall(settings, `/api/downloads/${j.id}`, "DELETE");
      }
    }
    refresh();
  } catch {}
});

document.getElementById("openOptions").addEventListener("click", (e) => {
  e.preventDefault();
  chrome.runtime.openOptionsPage();
});

refresh();
setInterval(refresh, 800);
