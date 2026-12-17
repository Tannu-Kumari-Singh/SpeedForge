import asyncio
import json
from pathlib import Path
import socket
import tkinter as tk

import aiohttp
from aiohttp import web
import pytest

from dual_dl_core import (
    DEFAULT_EDGE_EXTENSION_ID,
    DownloadError,
    DownloadQueueServer,
    InterfaceInfo,
    SpeedForgeDesktopApp,
    derive_default_filename,
    install_native_host,
    load_settings,
    pick_category_subfolder,
    record_recent_folder,
    save_settings,
    try_focus_running_instance,
    validate_save_dir,
)
from dual_dl_core.desktop_ui import format_bytes, format_speed


ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Phase 1: Persistent Settings & Save Folder Validation
# ---------------------------------------------------------------------------


def test_validate_save_dir_and_settings_roundtrip(tmp_path):
    custom_dir = validate_save_dir(tmp_path / "Movies" / "2026")
    assert custom_dir.exists() and custom_dir.is_dir()

    file_target = tmp_path / "existing.txt"
    file_target.write_text("hi", encoding="utf-8")
    with pytest.raises(DownloadError):
        validate_save_dir(file_target)
    with pytest.raises(DownloadError):
        validate_save_dir("\\\\.\\NUL")

    state_dir = tmp_path / "state"
    cfg = load_settings(state_dir, fallback_download_dir=tmp_path / "dl")
    assert cfg.ask_where_to_save is True
    record_recent_folder(cfg, custom_dir)
    record_recent_folder(cfg, custom_dir)
    assert len(cfg.recent_folders) == 1

    cfg.auto_category_folders = True
    save_settings(cfg, state_dir)

    reloaded = load_settings(state_dir)
    assert reloaded.recent_folders == [str(custom_dir)]
    assert reloaded.auto_category_folders is True

    iso_dir = pick_category_subfolder(custom_dir, "ubuntu.iso", reloaded)
    assert iso_dir == custom_dir / "ISOs" and iso_dir.is_dir()


# ---------------------------------------------------------------------------
# Phase 1/2: Daemon Save-As Confirmation, Browse API & Single-Instance Focus
# ---------------------------------------------------------------------------


def test_daemon_save_dir_confirm_browse_and_show_window(tmp_path):
    payload = b"SPEEDFORGE-SAVE-FOLDER-OK-" * 4096

    async def serve_file(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        total = len(payload)
        if not rng:
            return web.Response(
                body=payload,
                status=200,
                headers={"Accept-Ranges": "bytes", "Content-Length": str(total)},
            )
        spec = rng.replace("bytes=", "")
        start_s, end_s = spec.split("-", 1)
        start = int(start_s)
        end = int(end_s) if end_s else total - 1
        end = min(end, total - 1)
        chunk = payload[start : end + 1]
        return web.Response(
            status=206,
            body=chunk,
            headers={
                "Content-Range": f"bytes {start}-{end}/{total}",
                "Content-Length": str(len(chunk)),
                "Accept-Ranges": "bytes",
            },
        )

    async def scenario():
        app = web.Application()
        app.router.add_get("/installer.bin", serve_file)
        http_runner = web.AppRunner(app)
        await http_runner.setup()
        site = web.TCPSite(http_runner, "127.0.0.1", 0)
        await site.start()
        file_port = site._server.sockets[0].getsockname()[1]

        prompted_jobs: list[str] = []
        shown_calls: list[bool] = []
        custom_dest = tmp_path / "CustomDest"
        picked_dir = tmp_path / "PickedByExplorer"
        picked_dir.mkdir()

        srv = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "DefaultDL",
            state_dir=tmp_path / "state",
            notify=False,
            candidates_override=[InterfaceInfo("Loop1", "127.0.0.1", 1000)],
            manual_ips=True,
            confirm_save_handler=lambda job: prompted_jobs.append(job.id),
            show_window_handler=lambda: shown_calls.append(True),
            browse_handler=lambda _init: str(picked_dir),
        )
        port = await srv.start()
        try:
            base = f"http://127.0.0.1:{port}"
            hdrs = {"Authorization": f"Bearer {srv.token}"}
            async with aiohttp.ClientSession(headers=hdrs) as client:
                # 1. Simulate incoming Edge extension link without save_dir -> pauses in awaiting_save
                async with client.post(
                    f"{base}/api/downloads",
                    json={"url": f"http://127.0.0.1:{file_port}/installer.bin", "cookies": "a=1"},
                ) as resp:
                    assert resp.status == 201
                    job_id = (await resp.json())["job"]["id"]

                assert job_id in prompted_jobs
                assert srv.jobs[job_id].status == "awaiting_save"

                # 2. Browse endpoint invokes handler & records recent folder
                async with client.post(f"{base}/api/browse-folder", json={}) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["folder"] == str(picked_dir)

                # 3. Confirm custom save_dir + renamed file -> completes into CustomDest
                async with client.post(
                    f"{base}/api/downloads/{job_id}/confirm",
                    json={"save_dir": str(custom_dest), "filename": "renamed_setup.bin", "start_now": True},
                ) as resp:
                    assert resp.status == 200
                    assert (await resp.json())["job"]["status"] in ("queued", "downloading")

                for _ in range(60):
                    j = srv.jobs[job_id]
                    if j.status == "completed":
                        break
                    assert j.status != "failed", j.error
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError("Confirmed download did not finish in time")

                saved = custom_dest / "renamed_setup.bin"
                assert saved.exists()
                assert saved.read_bytes() == payload
                assert not (tmp_path / "DefaultDL" / "renamed_setup.bin").exists()

                # 4. Unsafe save_dir rejected
                async with client.post(
                    f"{base}/api/downloads",
                    json={"url": f"http://127.0.0.1:{file_port}/installer.bin", "save_dir": "\\\\.\\NUL"},
                ) as resp:
                    assert resp.status == 400

                # 5. Update persistent settings and test single-instance show-window
                async with client.post(
                    f"{base}/api/settings",
                    json={"default_download_dir": str(picked_dir), "ask_where_to_save": False},
                ) as resp:
                    assert resp.status == 200
                    sdata = (await resp.json())["settings"]
                    assert sdata["default_download_dir"] == str(picked_dir)
                    assert sdata["ask_where_to_save"] is False

                ok = await asyncio.to_thread(
                    try_focus_running_instance,
                    port=port,
                    state_dir=tmp_path / "state",
                )
                assert ok is True
                assert shown_calls == [True]
        finally:
            await srv.stop()
            await http_runner.cleanup()

        assert try_focus_running_instance(port=port, state_dir=tmp_path / "state") is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Phase 2/3: Edge CRX ID Native Host Default & Desktop GUI Widget Smoke Check
# ---------------------------------------------------------------------------


def test_edge_store_id_default_in_native_host(tmp_path):
    written = install_native_host(state_dir=tmp_path, register_windows_registry=False)
    edge_manifest = json.loads(written["edge_manifest"].read_text(encoding="utf-8"))
    assert f"chrome-extension://{DEFAULT_EDGE_EXTENSION_ID}/" in edge_manifest["allowed_origins"]

    packaged_edge = json.loads(
        (ROOT / "packaging" / "com.dualdl.host.edge.json").read_text(encoding="utf-8")
    )
    assert f"chrome-extension://{DEFAULT_EDGE_EXTENSION_ID}/" in packaged_edge["allowed_origins"]


def test_desktop_ui_helpers_and_window_smoke(tmp_path):
    assert format_bytes(1536) == "1.5 KB"
    assert format_speed(5 * 1024 * 1024) == "5.0 MB/s"
    assert derive_default_filename("https://example.com/path/archive%20v1.zip") == "archive v1.zip"
    assert derive_default_filename("magnet:?xt=urn:btih:123&dn=Fedora+ISO") == "Fedora ISO"

    app = SpeedForgeDesktopApp(
        port=0,
        download_dir=tmp_path / "dl",
        state_dir=tmp_path / "state",
        start_minimized=True,
    )
    root = tk.Tk()
    root.withdraw()
    try:
        app._build_main_window(root)
        app._refresh_ui()
        assert app._tree is not None
        assert app._canvas is not None
    finally:
        root.destroy()


def test_extension_preservation_for_extensionless_urls_and_custom_names(tmp_path):
    from dual_dl_core.storage import extract_filename, resolve_output_paths

    # 1. MIME-type extension inference when URL & Content-Disposition lack an extension
    assert extract_filename("https://cdn.example.com/stream/12345", None, "video/mp4") == "12345.mp4"
    assert extract_filename("https://cdn.example.com/get", None, "application/zip") == "get.zip"

    # 2. Custom name without extension automatically keeps server-detected extension
    final_p, _, _ = resolve_output_paths(
        str(tmp_path / "My Custom Video"), "movie_1080p.mkv", overwrite=False, restart=False
    )
    assert final_p == tmp_path / "My Custom Video.mkv"

    # 3. End-to-end daemon job on extensionless URL + Content-Disposition + extensionless custom filename
    payload = b"ZIP-CONTENT-" * 2048

    async def handle_dl(request: web.Request) -> web.Response:
        rng = request.headers.get("Range")
        total = len(payload)
        hdrs = {
            "Accept-Ranges": "bytes",
            "Content-Disposition": 'attachment; filename="bundle_release.zip"',
            "Content-Type": "application/zip",
        }
        if not rng:
            return web.Response(body=payload, status=200, headers={**hdrs, "Content-Length": str(total)})
        start_s, end_s = rng.replace("bytes=", "").split("-", 1)
        start = int(start_s)
        end = min(int(end_s) if end_s else total - 1, total - 1)
        chunk = payload[start : end + 1]
        return web.Response(
            status=206,
            body=chunk,
            headers={**hdrs, "Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(len(chunk))},
        )

    async def scenario():
        app = web.Application()
        app.router.add_get("/download", handle_dl)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        file_port = site._server.sockets[0].getsockname()[1]

        srv = DownloadQueueServer(
            port=0,
            download_dir=tmp_path / "dl",
            state_dir=tmp_path / "state",
            notify=False,
            candidates_override=[InterfaceInfo("Loop1", "127.0.0.1", 1000)],
            manual_ips=True,
        )
        port = await srv.start()
        try:
            async with aiohttp.ClientSession(headers={"Authorization": f"Bearer {srv.token}"}) as client:
                # Case A: Blank filename on /download -> uses server Content-Disposition ("bundle_release.zip")
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads",
                    json={"url": f"http://127.0.0.1:{file_port}/download", "save_dir": str(tmp_path / "out_a")},
                ) as resp:
                    jid_a = (await resp.json())["job"]["id"]

                # Case B: User types custom name "my_backup" (no extension) -> saves "my_backup.zip"
                async with client.post(
                    f"http://127.0.0.1:{port}/api/downloads",
                    json={
                        "url": f"http://127.0.0.1:{file_port}/download",
                        "filename": "my_backup",
                        "save_dir": str(tmp_path / "out_b"),
                    },
                ) as resp:
                    jid_b = (await resp.json())["job"]["id"]

                for _ in range(60):
                    if srv.jobs[jid_a].status == "completed" and srv.jobs[jid_b].status == "completed":
                        break
                    await asyncio.sleep(0.1)

                assert srv.jobs[jid_a].filename == "bundle_release.zip"
                assert (tmp_path / "out_a" / "bundle_release.zip").read_bytes() == payload
                assert srv.jobs[jid_b].filename == "my_backup.zip"
                assert (tmp_path / "out_b" / "my_backup.zip").read_bytes() == payload
        finally:
            await srv.stop()
            await runner.cleanup()

    asyncio.run(scenario())
