from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from speedforge_core.adapter_stats import compute_weighted_workers, resolve_iface_byte_cap
from speedforge_core.backends import CurlCffiBackendSession
from speedforge_core.models import DownloadError, InterfaceInfo, MirrorTarget, ProbeResult
from speedforge_core.probe import select_canonical_probe
from speedforge_core.resolver import InterfaceAwareResolver
from speedforge_core.scheduler import BDPScaler, DownloadCoordinator, InterfaceRuntime
from speedforge_core.storage import RangeTracker
from speedforge_core.streams import parse_dash_mpd, parse_hls_master_extended
from speedforge_core.torrents import _format_listen_addr
import speedforge_core.workers as workers_mod
import speedforge_core.resolver as resolver_mod


def test_issue4_concurrent_presigned_refresh_reuses_fresh_url(monkeypatch):
    calls = 0

    async def fake_probe(url, iface, headers, ssl, timeout_sec, backend="auto", **kw):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return ProbeResult(
            final_url="https://cdn.example/fresh.bin?sig=new",
            total_size=1024,
            supports_ranges=True,
            filename="fresh.bin",
            etag="",
            last_modified="",
            content_type="application/octet-stream",
            status=206,
            cookies={},
        )

    monkeypatch.setattr(workers_mod, "probe_url_on_interface", fake_probe)

    async def scenario():
        mirror = MirrorTarget(
            source_url="https://cdn.example/file",
            final_url="https://cdn.example/old.bin?sig=exp",
        )
        rt = InterfaceRuntime(
            idx=0,
            info=InterfaceInfo("Wi-Fi", "127.0.0.1", 300),
            target_url=mirror.final_url,
            session=type("S", (), {"update_cookies": lambda *a: None})(),  # type: ignore[arg-type]
            task_id=0,  # type: ignore[arg-type]
            scaler=BDPScaler(2, 4),
            mirrors=[mirror],
        )
        coord = DownloadCoordinator(
            total_size=1024, tracker=RangeTracker(), chunks=[], allow_tail_split=False, max_net_retries=5
        )
        stale = mirror.final_url
        r1, r2 = await asyncio.gather(
            workers_mod._refresh_presigned_mirror(
                rt, mirror, mirror.source_url, coord, {}, True, 5.0, "aiohttp", stale_url=stale
            ),
            workers_mod._refresh_presigned_mirror(
                rt, mirror, mirror.source_url, coord, {}, True, 5.0, "aiohttp", stale_url=stale
            ),
        )
        assert r1 is True and r2 is True
        assert calls == 1
        assert mirror.final_url == "https://cdn.example/fresh.bin?sig=new"

    asyncio.run(scenario())


def test_issue5_select_canonical_probe_rejects_non_range_interface():
    p_range = ProbeResult(
        final_url="https://e/f",
        total_size=1000,
        supports_ranges=True,
        filename="f",
        etag='"abc"',
        last_modified="",
        content_type="application/octet-stream",
        status=206,
    )
    p_no_range = ProbeResult(
        final_url="https://e/f",
        total_size=1000,
        supports_ranges=False,
        filename="f",
        etag='"abc"',
        last_modified="",
        content_type="application/octet-stream",
        status=200,
    )
    canonical, compat, rejected = select_canonical_probe(
        [
            (InterfaceInfo("Wi-Fi", "10.0.0.1", 100), p_range),
            (InterfaceInfo("5G", "10.0.0.2", 500), p_no_range),
        ]
    )
    assert canonical.supports_ranges is True
    assert [i.name for i, _ in compat] == ["Wi-Fi"]
    assert [i.name for i, _ in rejected] == ["5G"]


def test_issue9_exact_adapter_name_beats_substring():
    eth = InterfaceInfo("Ethernet", "10.0.0.1", 100)
    eth2 = InterfaceInfo("Ethernet 2", "10.0.0.2", 500)
    caps = {"Ethernet": 500, "Ethernet 2": 2000}
    assert resolve_iface_byte_cap(eth, caps) == 500
    assert resolve_iface_byte_cap(eth2, caps) == 2000

    wmap = {"Ethernet": 2, "Ethernet 2": 8}
    assert workers_mod.resolve_iface_initial_workers(eth, 4, wmap) == 2
    assert workers_mod.resolve_iface_initial_workers(eth2, 4, wmap) == 8
    weighted = compute_weighted_workers([eth, eth2], 4, 12, explicit_map=wmap)
    assert weighted[eth.ip] == 2
    assert weighted[eth2.ip] == 8


def test_issue11_resolver_uses_doh_when_dns_servers_empty(monkeypatch):
    async def fake_doh(host, qtype=1, endpoint=""):
        return ["203.0.113.9"], 60

    monkeypatch.setattr(resolver_mod, "query_doh", fake_doh)

    async def scenario():
        r = InterfaceAwareResolver(InterfaceInfo("Manual", "127.0.0.1", 100, dns_servers=()), use_doh=True)
        try:
            res = await r.resolve("cdn.example", 443)
            assert res and res[0]["host"] == "203.0.113.9"
        finally:
            await r.close()

    asyncio.run(scenario())


def test_issue13_hls_late_audio_and_dash_skips_subtitles():
    master = (
        "#EXTM3U\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720,AUDIO="aud"\n'
        "video.m3u8\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",DEFAULT=YES,URI="audio.m3u8"\n'
    )
    v_url, a_url, _subs = parse_hls_master_extended(master, "https://cdn.example/master.m3u8")
    assert v_url == "https://cdn.example/video.m3u8"
    assert a_url == "https://cdn.example/audio.m3u8"

    mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">
  <Period>
    <AdaptationSet contentType="text" mimeType="text/vtt">
      <Representation id="sub" bandwidth="100"><BaseURL>subs.vtt</BaseURL></Representation>
    </AdaptationSet>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000" height="720"><BaseURL>v.mp4</BaseURL></Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
    tracks = parse_dash_mpd(mpd, "https://cdn.example/manifest.mpd")
    assert "video" in tracks
    assert tracks["video"][0].url == "https://cdn.example/v.mp4"


def test_issue14_torrent_ipv6_listen_brackets():
    assert _format_listen_addr("192.168.1.5") == "192.168.1.5:0"
    assert _format_listen_addr("2001:db8::1") == "[2001:db8::1]:0"


def test_issue10_curl_cffi_respects_per_iface_dns_false(monkeypatch):
    seen_kw = {}

    class FakeAsyncSession:
        def __init__(self, **kw):
            seen_kw.update(kw)

    import curl_cffi.requests as cr

    monkeypatch.setattr(cr, "AsyncSession", FakeAsyncSession)
    CurlCffiBackendSession(
        iface=InterfaceInfo("Wi-Fi", "192.168.1.2", 300, dns_servers=("1.1.1.1",)),
        limit=2,
        ssl_setting=True,
        timeout_sec=10.0,
        headers={},
        per_iface_dns=False,
    )
    assert "dns" not in seen_kw


def test_issue18_webui_error_unwrapping_and_dataset_matching():
    html = Path("speedforge_bridge/web_ui/index.html").read_text(encoding="utf-8")
    assert "let errMsg = raw || `HTTP ${resp.status}`;" in html
    assert "cb.dataset.name = iface.name;" in html
    assert "sp.textContent.startsWith(i.name)" not in html
    assert "lastAskWhereToSave" not in html
    assert "extract_media," in html


def test_issue14_api_rejects_local_torrent_path_and_issue18_confirm_fields(tmp_path):
    from speedforge_bridge.server import DownloadQueueServer

    srv = DownloadQueueServer(
        port=0,
        state_dir=tmp_path,
        download_dir=tmp_path / "dl",
        candidates_override=[InterfaceInfo("Wi-Fi", "127.0.0.1", 300)],
        notify=False,
    )
    with pytest.raises(DownloadError, match="http://"):
        srv._build_job_from_dict({"url": r"C:\secret\file.torrent"})
    job, _ = srv._build_job_from_dict({"url": "https://example.com/file.bin", "auto_start": False})
    srv.jobs[job.id] = job
    updated = srv.confirm_job_destination(
        job.id,
        save_dir=tmp_path / "dl",
        start_now=False,
        mirrors=["https://m2.example.com/file.bin"],
        extract=True,
        extract_media=True,
        allowed_interfaces=["Wi-Fi"],
    )
    assert updated.mirrors == ["https://m2.example.com/file.bin"]
    assert updated.extract is True
    assert updated.extract_media is True
    assert updated.allowed_interfaces == ["Wi-Fi"]


def test_issue20_native_host_pip_wheel_fallback_and_no_offthread_tk_after(tmp_path, monkeypatch):
    import speedforge_bridge.native_host as nh

    missing_script = tmp_path / "no_dual_dl.py"
    res = nh.install_native_host(
        state_dir=tmp_path,
        script_path=missing_script,
        register_windows_registry=False,
        owner="full",
    )
    bat = (tmp_path / "speedforge_native_host.bat").read_text(encoding="utf-8")
    assert "-m speedforge_cli.main --native-host" in bat
    assert res["chrome_manifest"].exists()

    dlg_src = Path("speedforge_desktop/dialogs.py").read_text(encoding="utf-8")
    assert "self.win.after(0, _apply_local)" not in dlg_src
    assert "result_q.put(" in dlg_src
    app_src = Path("speedforge_desktop/app.py").read_text(encoding="utf-8")
    assert 'self.server._cleanup_job_sidecars(job)' in app_src
    assert '"waiting_schedule"' in app_src
