from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess

import aiohttp
from aiohttp import web

from speedforge_bridge.server import DownloadJob, DownloadQueueServer
from speedforge_core.adapter_stats import _stats_path
from speedforge_core.backends import HttpxH2BackendSession
from speedforge_core.benchmark import _compute_benchmark_ranges, run_bonding_benchmark
from speedforge_core.history import load_history
from speedforge_core.models import InterfaceInfo, MirrorTarget
from speedforge_core.scheduler import BDPScaler, ChunkTask, DownloadCoordinator, InterfaceRuntime
from speedforge_core.storage import RangeTracker
import speedforge_core.workers as workers_mod


def test_h2_dns_pinned_follows_redirects():
    async def scenario():
        async def handle_redir(request: web.Request) -> web.Response:
            raise web.HTTPFound("/final.bin")

        async def handle_final(request: web.Request) -> web.Response:
            return web.Response(body=b"REDIRECTED-OK")

        app = web.Application()
        app.router.add_get("/start.bin", handle_redir)
        app.router.add_get("/final.bin", handle_final)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        iface = InterfaceInfo("Wi-Fi", "127.0.0.1", 300, dns_servers=("1.1.1.1",))
        sess = HttpxH2BackendSession(
            iface=iface,
            limit=2,
            ssl_setting=False,
            timeout_sec=5.0,
            headers={},
            per_iface_dns=True,
        )
        # Pre-seed DNS cache so fake hostname resolves straight to loopback
        sess._dns_cache["cdn.local.test"] = "127.0.0.1"
        try:
            async with sess.request("GET", f"http://cdn.local.test:{port}/start.bin", allow_redirects=True) as resp:
                assert resp.status == 200
                assert await resp.read() == b"REDIRECTED-OK"
                assert resp.url == f"http://cdn.local.test:{port}/final.bin"
        finally:
            await sess.close()
            await runner.cleanup()

    asyncio.run(scenario())


def test_batch_endpoint_is_atomic_on_invalid_entry(tmp_path):
    async def scenario():
        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path,
            download_dir=tmp_path / "dl",
            candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            notify=False,
        )
        port = await srv.start()
        try:
            headers = {"Authorization": f"Bearer {srv.token}"}
            async with aiohttp.ClientSession() as client:
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads/batch",
                    headers=headers,
                    json={"urls": ["https://example.com/good.bin", "not-a-valid-url"], "auto_start": False},
                ) as resp:
                    assert resp.status == 400
            assert srv.jobs == {}
        finally:
            await srv.stop()

    asyncio.run(scenario())


def test_concurrent_iface_cap_reservation_never_overshoots():
    async def scenario():
        mb = 1024 * 1024
        chunks = [
            ChunkTask(1, 0, mb, 0, 0, retries=3),
            ChunkTask(2, mb, 2 * mb, mb, mb, retries=3),
        ]
        coord = DownloadCoordinator(
            total_size=2 * mb,
            tracker=RangeTracker(),
            chunks=chunks,
            allow_tail_split=False,
            max_net_retries=10,
        )
        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("5G", "10.0.0.2", 500),
            target_url="https://example.com/f",
            session=None,  # type: ignore[arg-type]
            task_id=0,  # type: ignore[arg-type]
            scaler=BDPScaler(2, 2),
            byte_cap=mb + 256 * 1024,
        )
        c1 = await coord.acquire_chunk(rt, slot_id=0)
        c2 = await coord.acquire_chunk(rt, slot_id=1)
        assert c1 is not None and c2 is not None
        assert c1.cap_reserved == mb
        assert c2.cap_reserved == 256 * 1024
        assert rt.reserved_cap_bytes == mb + 256 * 1024
        assert rt.remaining_cap_bytes == 0

        # Releasing unused reservation restores availability cleanly
        rt.release_cap_bytes(c2.cap_reserved)
        c2.cap_reserved = 0
        await coord.complete_or_requeue(c2, requeue=True)
        assert rt.remaining_cap_bytes == 256 * 1024

    asyncio.run(scenario())


def test_benchmark_handles_small_file_without_416():
    # File smaller than 2 x 16 MB gets partitioned cleanly inside [0, total_size - 1]
    assert _compute_benchmark_ranges(2, 16 * 1024 * 1024, 200 * 1024) == [
        (0, 102400 - 1),
        (102400, 204800 - 1),
    ]
    assert _compute_benchmark_ranges(2, 16 * 1024 * 1024, 4096) == [
        (0, 4095),
        (0, 4095),
    ]

    async def scenario():
        payload = b"Z" * (200 * 1024)

        async def handle_small(request: web.Request) -> web.Response:
            rng = request.headers.get("Range")
            if rng and rng.startswith("bytes="):
                s, e = rng[6:].split("-", 1)
                si, ei = int(s), int(e)
                if si >= len(payload):
                    return web.Response(status=416)
                ei = min(ei, len(payload) - 1)
                return web.Response(
                    body=payload[si : ei + 1],
                    status=206,
                    headers={"Content-Range": f"bytes {si}-{ei}/{len(payload)}"},
                )
            return web.Response(body=payload)

        app = web.Application()
        app.router.add_get("/small.bin", handle_small)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            res = await run_bonding_benchmark(
                [
                    InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
                    InterfaceInfo("5G", "127.0.0.1", 500),
                ],
                url=f"http://127.0.0.1:{port}/small.bin",
                duration_sec=1.0,
            )
            assert all(a["error"] == "" for a in res["adapters"])
            assert res["combined_bytes"] > 0
        finally:
            await runner.cleanup()

    asyncio.run(scenario())


def test_failover_retires_old_session_without_closing_immediately(monkeypatch):
    closed: list[str] = []

    class FakeSession:
        def __init__(self, name):
            self.name = name

        def update_cookies(self, c):
            pass

        async def close(self):
            closed.append(self.name)

    monkeypatch.setattr(workers_mod, "is_backend_available", lambda name: name == "curl_cffi")
    monkeypatch.setattr(workers_mod, "create_backend_session", lambda name, **kw: FakeSession(name))

    old_sess = FakeSession("aiohttp")
    rt = InterfaceRuntime(
        idx=0,
        info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
        target_url="https://example.com/f",
        session=old_sess,  # type: ignore[arg-type]
        task_id=0,  # type: ignore[arg-type]
        scaler=BDPScaler(2, 4),
        mirrors=[MirrorTarget("https://example.com/f", "https://example.com/f")],
    )
    switched = asyncio.run(
        workers_mod._try_failover_backend(rt, headers={}, ssl_setting=True, timeout_sec=5.0)
    )
    assert switched == "curl_cffi"
    assert closed == []
    assert rt.retired_sessions == [old_sess]


def test_resumed_job_elapsed_sec_persists_into_history(tmp_path):
    job = DownloadJob(
        id="j1",
        url="https://example.com/file.bin",
        filename="file.bin",
        output_path=str(tmp_path / "file.bin"),
        elapsed_sec=12.5,
    )
    restored = DownloadJob.from_dict(job.to_dict())
    assert restored.elapsed_sec == 12.5

    async def scenario():
        data = b"H" * 65536

        async def handle_file(request: web.Request) -> web.Response:
            rng = request.headers.get("Range")
            if rng and rng.startswith("bytes="):
                s, e = rng[6:].split("-", 1)
                si, ei = int(s), min(int(e), len(data) - 1)
                return web.Response(
                    body=data[si : ei + 1],
                    status=206,
                    headers={
                        "Content-Range": f"bytes {si}-{ei}/{len(data)}",
                        "Accept-Ranges": "bytes",
                    },
                )
            return web.Response(body=data, headers={"Accept-Ranges": "bytes"})

        app = web.Application()
        app.router.add_get("/file.bin", handle_file)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        srv = DownloadQueueServer(
            port=0,
            state_dir=tmp_path,
            download_dir=tmp_path / "dl",
            candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
            notify=False,
        )
        await srv.start()
        try:
            resumed = DownloadJob(
                id="resumed1",
                url=f"http://127.0.0.1:{port}/file.bin",
                filename="file.bin",
                output_path=str(tmp_path / "dl" / "file.bin"),
                status="queued",
                elapsed_sec=10.0,
            )
            srv.jobs[resumed.id] = resumed
            await srv._execute_job(resumed)
            hist = load_history(tmp_path)
            assert hist and hist[0]["elapsed_sec"] >= 10.0
        finally:
            await srv.stop()
            await runner.cleanup()

    asyncio.run(scenario())


def test_adapter_stats_isolated_from_real_home():
    env_dir = os.environ.get("SPEEDFORGE_STATE_DIR", "")
    assert env_dir
    assert Path(env_dir) != (Path.home() / ".dual_dl")
    assert _stats_path().parent == Path(env_dir)


def test_extension_manifests_alarms_badge_logic_and_global_txt_drop():
    chrom = json.loads(Path("extension/targets/chromium/manifest.json").read_text(encoding="utf-8"))
    ff = json.loads(Path("extension/targets/firefox/manifest.json").read_text(encoding="utf-8"))
    assert "alarms" in chrom["permissions"]
    assert "alarms" in ff["permissions"]

    index_html = Path("speedforge_bridge/web_ui/index.html").read_text(encoding="utf-8")
    assert "setBulkMode(true)" in index_html
    assert "e.dataTransfer?.files" in index_html

    # Verify clearing a tab badge never hides active global speed badge
    js_probe = r"""
const calls = [];
const chrome = {
  storage: { local: { get: async (d) => d }, session: { remove: async () => {}, set: async () => {} } },
  runtime: { onMessage: { addListener() {} }, onInstalled: { addListener() {} }, onStartup: { addListener() {} } },
  contextMenus: { removeAll() {}, create() {}, onClicked: { addListener() {} } },
  downloads: { onCreated: { addListener() {} } },
  tabs: { onRemoved: { addListener() {} }, onUpdated: { addListener() {} } },
  permissions: { contains: async () => false, onAdded: { addListener() {} } },
  notifications: { onClicked: { addListener() {} } },
  alarms: { create() {}, onAlarm: { addListener() {} } },
  action: {
    setBadgeText: (o) => calls.push(o),
    setBadgeBackgroundColor: () => {}
  }
};
const fs = require('fs');
const code = fs.readFileSync('extension/common/background.js', 'utf8');
eval(code);
calls.length = 0;
setGlobalSpeedBadge(24_000_000, 1);
updateBadge(5, []); // untouched tab must NOT get an empty override
if (calls.some(c => c.tabId === 5 && c.text === '')) throw new Error('Untouched tab cleared global badge!');
updateBadge(7, [{ url: 'https://x/a.m3u8' }]);
updateBadge(7, []); // cleared tab must restore '24M', never ''
const last7 = calls.filter(c => c.tabId === 7).pop();
if (!last7 || last7.text !== '24M') throw new Error('Expected restored 24M, got ' + JSON.stringify(last7));
console.log('BADGE_OK');
"""
    proc = subprocess.run(["node", "-e", js_probe], capture_output=True, text=True, check=True)
    assert "BADGE_OK" in proc.stdout
