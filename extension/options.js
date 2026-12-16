const DEFAULTS = {
  port: 9742,
  token: "",
  minSizeMb: 2,
  excludedDomains: ["localhost", "127.0.0.1"],
  excludedExts: ["html", "htm", "crx", "xpi", "txt", "svg"]
};

async function load() {
  const s = { ...DEFAULTS, ...(await chrome.storage.local.get(DEFAULTS)) };
  document.getElementById("port").value = s.port;
  document.getElementById("token").value = s.token;
  document.getElementById("minSizeMb").value = s.minSizeMb;
  document.getElementById("excludedDomains").value = (s.excludedDomains || []).join(", ");
  document.getElementById("excludedExts").value = (s.excludedExts || []).join(", ");
}

document.getElementById("save").addEventListener("click", async () => {
  const port = Number(document.getElementById("port").value) || 9742;
  const token = document.getElementById("token").value.trim();
  const minSizeMb = Number(document.getElementById("minSizeMb").value) || 0;
  const excludedDomains = document.getElementById("excludedDomains").value
    .split(",").map((x) => x.trim()).filter(Boolean);
  const excludedExts = document.getElementById("excludedExts").value
    .split(",").map((x) => x.trim().replace(/^\./, "")).filter(Boolean);
  await chrome.storage.local.set({ port, token, minSizeMb, excludedDomains, excludedExts });
  const msg = document.getElementById("msg");
  msg.style.color = "#22c55e";
  msg.textContent = "Saved!";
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

load();
