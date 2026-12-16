const NATIVE_HOST_NAME = "com.dualdl.host";
const DEFAULT_SETTINGS = {
  enabled: true,
  port: 9742,
  token: ""
};

async function tryNativePair() {
  if (!chrome.runtime?.sendNativeMessage) return null;
  try {
    const res = await chrome.runtime.sendNativeMessage(NATIVE_HOST_NAME, {
      cmd: "ensure_daemon"
    });
    if (res && res.ok && res.token) {
      const creds = { port: Number(res.port) || 9742, token: res.token };
      await chrome.storage.local.set(creds);
      return creds;
    }
  } catch {
    // Fallback to stored settings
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

async function apiCall(settings, path, method = "GET") {
  const resp = await fetch(`http://127.0.0.1:${settings.port}${path}`, {
    method,
    headers: { Authorization: `Bearer ${settings.token}` },
    signal: AbortSignal.timeout(2000)
  });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

async function refresh() {
  let settings = await getSettings();
  if (!settings.token) {
    const paired = await tryNativePair();
    if (paired) settings = { ...settings, ...paired };
  }
  const badge = document.getElementById("statusBadge");
  const tokenSetup = document.getElementById("tokenSetup");
  const ifacesBox = document.getElementById("ifacesBox");
  const jobsList = document.getElementById("jobsList");
  const speedTotal = document.getElementById("speedTotal");
  document.getElementById("toggleEnabled").checked = Boolean(settings.enabled);

  if (!settings.token) {
    tokenSetup.style.display = "block";
  } else {
    tokenSetup.style.display = "none";
  }

  try {
    const h = await fetch(`http://127.0.0.1:${settings.port}/api/health`, {
      signal: AbortSignal.timeout(1000)
    });
    if (!h.ok) throw new Error("down");
    badge.textContent = "Online";
    badge.className = "badge online";
  } catch {
    badge.textContent = "Offline";
    badge.className = "badge offline";
    ifacesBox.textContent = "Start server: python dual_dl.py --server";
    jobsList.innerHTML = "";
    speedTotal.textContent = "Offline";
    return;
  }

  if (!settings.token) {
    ifacesBox.textContent = "Daemon online — paste token above to connect.";
    return;
  }

  try {
    const [ifRes, dlRes] = await Promise.all([
      apiCall(settings, "/api/interfaces"),
      apiCall(settings, "/api/downloads")
    ]);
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
      jobsList.innerHTML = '<div class="empty">No downloads yet. Click a download link or right-click → Download with SpeedForge.</div>';
      return;
    }

    jobsList.innerHTML = "";
    for (const job of jobs) {
      const card = document.createElement("div");
      card.className = "job";

      const splitParts = Object.entries(job.interfaces || {}).map(
        ([name, st]) => `${name}: ${fmtBytes(st.bytes)} (${fmtSpeed(st.bps)})`
      );

      card.innerHTML = `
        <div class="job-top">
          <div class="job-name" title="${job.filename}">${job.filename}</div>
          <div class="job-status">${job.status}</div>
        </div>
        <div class="bar-bg"><div class="bar-fill" style="width:${job.progress_pct || 0}%"></div></div>
        <div class="job-meta">
          <span>${fmtBytes(job.completed_bytes)} / ${job.total_size ? fmtBytes(job.total_size) : "?"} (${job.progress_pct || 0}%)</span>
          <span>${job.status === "downloading" ? fmtSpeed(job.speed_bps) : ""}</span>
        </div>
        ${splitParts.length ? `<div class="iface-split">${splitParts.join(" | ")}</div>` : ""}
        ${job.error ? `<div class="iface-split" style="color:#ef4444;">${job.error}</div>` : ""}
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

      if (job.status === "downloading" || job.status === "queued") {
        addBtn("Pause", () => apiCall(settings, `/api/downloads/${job.id}/pause`, "POST"));
      }
      if (job.status === "paused" || job.status === "failed") {
        addBtn("Resume", () => apiCall(settings, `/api/downloads/${job.id}/resume`, "POST"));
      }
      if (job.status === "downloading" || job.status === "queued" || job.status === "paused") {
        addBtn("Cancel", () => apiCall(settings, `/api/downloads/${job.id}/cancel`, "POST"));
      } else {
        addBtn("Remove", () => apiCall(settings, `/api/downloads/${job.id}`, "DELETE"));
      }

      jobsList.appendChild(card);
    }
  } catch (err) {
    badge.textContent = "Auth Error";
    badge.className = "badge offline";
    ifacesBox.textContent = "Token rejected — verify token in Settings.";
  }
}

document.getElementById("toggleEnabled").addEventListener("change", async (e) => {
  await chrome.storage.local.set({ enabled: e.target.checked });
});

document.getElementById("saveQuickToken").addEventListener("click", async () => {
  const val = document.getElementById("quickToken").value.trim();
  if (val) {
    await chrome.storage.local.set({ token: val });
    refresh();
  }
});

document.getElementById("openOptions").addEventListener("click", (e) => {
  e.preventDefault();
  chrome.runtime.openOptionsPage();
});

refresh();
setInterval(refresh, 800);
