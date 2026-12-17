from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from dataclasses import dataclass, field
import hmac
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
import uuid

from aiohttp import web
from rich.console import Console

from .engine import download_file
from .extractors import resolve_media_url
from .interfaces import detect_interfaces
from .models import APP_VERSION, DownloadError, InterfaceInfo
from .post_actions import run_post_actions
from .settings import (
    AppSettings,
    browse_folder_dialog,
    load_settings,
    pick_category_subfolder,
    record_recent_folder,
    save_settings,
    validate_save_dir,
)
from .storage import has_file_extension, safe_unlink, sanitize_filename, save_meta_atomic
from .streams import download_stream, is_stream_manifest
from .torrents import download_torrent, is_torrent_target
from .updater import check_for_updates

console = Console()

DEFAULT_SERVER_PORT = 9742


@dataclass(frozen=True)
class BatchEntry:
    url: str
    output: str | None = None


def parse_batch_file(path: Path) -> list[BatchEntry]:
    """Parse a batch URLs file supporting `<url>` or `<url> | <output>` lines."""
    if not path.exists():
        raise DownloadError(f"Batch input file not found: {path}")
    entries: list[BatchEntry] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out_name: str | None = None
        if "|" in line:
            url_part, out_part = line.split("|", 1)
            url_str = url_part.strip()
            out_name = out_part.strip() or None
        elif "\t" in line:
            url_part, out_part = line.split("\t", 1)
            url_str = url_part.strip()
            out_name = out_part.strip() or None
        else:
            url_str = line
        parsed = urlparse(url_str)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise DownloadError(f"Invalid URL on line {line_no} of {path}: {url_str!r}")
        entries.append(BatchEntry(url=url_str, output=out_name))
    if not entries:
        raise DownloadError(f"No URLs found in batch file: {path}")
    return entries


async def run_batch_downloads(
    entries: list[BatchEntry],
    candidates: list[InterfaceInfo],
    *,
    output_dir: str | None = None,
    max_jobs: int = 1,
    extract: bool = False,
    extract_dir: Path | None = None,
    notify: bool = False,
    power_action: str | None = None,
    stream_quality: str = "best",
    force_stream: bool = False,
    **download_kwargs,
) -> tuple[list[Path], list[tuple[str, str]]]:
    """Download a batch of URLs sequentially or with bounded job concurrency."""
    sem = asyncio.Semaphore(max(1, max_jobs))
    succeeded: list[Path] = []
    failed: list[tuple[str, str]] = []

    async def _run_one(entry: BatchEntry, idx: int) -> None:
        async with sem:
            console.print(f"\n[bold cyan][Job {idx}/{len(entries)}][/bold cyan] {entry.url}")
            target_out = entry.output or output_dir
            try:
                stream_kind = (
                    "hls"
                    if force_stream and not entry.url.lower().endswith(".mpd")
                    else is_stream_manifest(entry.url)
                )
                if stream_kind:
                    res_path = await download_stream(
                        url=entry.url,
                        output=target_out,
                        candidates=candidates,
                        stream_kind=stream_kind,
                        quality=stream_quality,
                        workers_per_iface=download_kwargs.get("workers_per_iface", 4),
                        overwrite=download_kwargs.get("overwrite", False),
                        restart=download_kwargs.get("restart", False),
                        custom_headers=download_kwargs.get("custom_headers"),
                        ssl_setting=download_kwargs.get("ssl_setting", True),
                        timeout_sec=download_kwargs.get("timeout_sec", 25.0),
                        max_retries=download_kwargs.get("max_retries", 5),
                        backend=download_kwargs.get("backend", "auto"),
                        per_iface_dns=download_kwargs.get("per_iface_dns", True),
                    )
                else:
                    res_path = await download_file(
                        url=entry.url,
                        output=target_out,
                        candidates=candidates,
                        **download_kwargs,
                    )
                if extract:
                    run_post_actions(res_path, extract=True, extract_dir=extract_dir)
                succeeded.append(res_path)
            except Exception as exc:
                console.print(f"[red]Job {idx} failed:[/red] {exc}")
                failed.append((entry.url, str(exc)))

    await asyncio.gather(*(_run_one(e, i) for i, e in enumerate(entries, start=1)))

    if notify and succeeded:
        from .post_actions import send_windows_notification

        send_windows_notification(
            "dual_dl Batch Complete",
            f"Completed {len(succeeded)}/{len(entries)} download(s).",
        )
    if power_action and power_action != "none" and not failed:
        from .post_actions import execute_power_action

        execute_power_action(power_action)

    return succeeded, failed


# ---------------------------------------------------------------------------
# Local Persistent Queue Daemon (--server)
# ---------------------------------------------------------------------------

def load_or_create_server_token(state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True)
    token_file = state_dir / "server_token.json"
    if token_file.exists():
        try:
            data = json.loads(token_file.read_text(encoding="utf-8"))
            tok = data.get("token")
            if isinstance(tok, str) and len(tok) >= 32:
                return tok
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    tok = secrets.token_hex(32)
    save_meta_atomic(token_file, {"token": tok, "created_at": time.time()})
    return tok


def _is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return True
    low = origin.lower()
    return low.startswith(
        (
            "chrome-extension://",
            "edge-extension://",
            "extension://",
            "moz-extension://",
            "http://127.0.0.1",
            "http://localhost",
        )
    )


@dataclass
class DownloadJob:
    id: str
    url: str
    filename: str
    output_path: str
    status: str = "queued"  # awaiting_save | queued | downloading | paused | completed | failed | cancelled
    total_size: int | None = None
    completed_bytes: int = 0
    speed_bps: float = 0.0
    interfaces: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    headers: dict[str, str] = field(default_factory=dict)
    mirrors: list[str] = field(default_factory=list)
    workers: int | None = None
    extract: bool = False
    extract_media: bool = False
    stream_quality: str = "best"
    save_dir: str | None = None
    source: str = "api"
    stop_event: asyncio.Event | None = field(default=None, repr=False)
    task: asyncio.Task | None = field(default=None, repr=False)
    cancel_requested: bool = field(default=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        pct = (
            round((self.completed_bytes / self.total_size) * 100.0, 2)
            if self.total_size and self.total_size > 0
            else (100.0 if self.status == "completed" else 0.0)
        )
        return {
            "id": self.id,
            "url": self.url,
            "filename": self.filename,
            "output_path": self.output_path,
            "save_dir": self.save_dir or (str(Path(self.output_path).parent) if self.output_path else ""),
            "source": self.source,
            "status": self.status,
            "total_size": self.total_size,
            "completed_bytes": self.completed_bytes,
            "progress_pct": pct,
            "speed_bps": self.speed_bps,
            "interfaces": self.interfaces,
            "error": self.error,
            "created_at": self.created_at,
            "headers": self.headers,
            "mirrors": self.mirrors,
            "workers": self.workers,
            "extract": self.extract,
            "extract_media": self.extract_media,
            "stream_quality": self.stream_quality,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DownloadJob":
        status = str(raw.get("status") or "paused")
        if status in ("downloading", "awaiting_save"):
            status = "paused"
        return cls(
            id=str(raw["id"]),
            url=str(raw["url"]),
            filename=str(raw.get("filename") or "downloaded_file"),
            output_path=str(raw.get("output_path") or ""),
            status=status,
            total_size=raw.get("total_size"),
            completed_bytes=int(raw.get("completed_bytes") or 0),
            speed_bps=0.0,
            interfaces=dict(raw.get("interfaces") or {}),
            error=raw.get("error"),
            created_at=float(raw.get("created_at") or time.time()),
            headers=dict(raw.get("headers") or {}),
            mirrors=list(raw.get("mirrors") or []),
            workers=raw.get("workers"),
            extract=bool(raw.get("extract") or False),
            extract_media=bool(raw.get("extract_media") or False),
            stream_quality=str(raw.get("stream_quality") or "best"),
            save_dir=str(raw["save_dir"]) if raw.get("save_dir") else None,
            source=str(raw.get("source") or "api"),
        )


def _resolve_dashboard_html() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "dual_dl_core" / "web_ui" / "index.html"
        if bundled.exists():
            return bundled
    return Path(__file__).resolve().parent / "web_ui" / "index.html"


class DownloadQueueServer:
    """Authenticated 127.0.0.1 HTTP/SSE queue daemon for browser extensions & CLI control."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_SERVER_PORT,
        download_dir: Path | None = None,
        state_dir: Path | None = None,
        max_jobs: int = 2,
        default_workers: int = 4,
        auto_scale: bool = True,
        max_workers_per_iface: int = 12,
        backend: str = "auto",
        notify: bool = True,
        candidates_override: list[InterfaceInfo] | None = None,
        manual_ips: bool = False,
        confirm_save_handler: Callable[[DownloadJob], None] | None = None,
        show_window_handler: Callable[[], None] | None = None,
        browse_handler: Callable[[str | None], str | None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.state_dir = (state_dir or (Path.home() / ".dual_dl")).resolve()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.settings: AppSettings = load_settings(
            self.state_dir,
            fallback_download_dir=download_dir,
        )
        if download_dir is not None:
            self.download_dir = validate_save_dir(download_dir)
            self.settings.default_download_dir = str(self.download_dir)
        else:
            try:
                self.download_dir = validate_save_dir(self.settings.default_download_dir)
            except DownloadError:
                self.download_dir = (Path.home() / "Downloads").resolve()
                self.download_dir.mkdir(parents=True, exist_ok=True)
                self.settings.default_download_dir = str(self.download_dir)

        self.queue_path = self.state_dir / "queue.json"
        self.token = load_or_create_server_token(self.state_dir)
        self.max_jobs = max(1, max_jobs)
        self.default_workers = default_workers
        self.auto_scale = auto_scale
        self.max_workers_per_iface = max_workers_per_iface
        self.backend = backend
        self.notify = notify
        self.candidates_override = candidates_override
        self.manual_ips = manual_ips
        self.confirm_save_handler = confirm_save_handler
        self.show_window_handler = show_window_handler
        self.browse_handler = browse_handler

        self.jobs: dict[str, DownloadJob] = {}
        self._load_queue()
        self._runner: web.AppRunner | None = None
        self._sse_clients: set[asyncio.Queue] = set()
        self.app = self._build_app()

    def update_settings(
        self,
        *,
        default_download_dir: str | None = None,
        ask_where_to_save: bool | None = None,
        minimize_to_tray_on_close: bool | None = None,
        auto_category_folders: bool | None = None,
        recent_folder: str | None = None,
    ) -> AppSettings:
        if default_download_dir is not None:
            validated = validate_save_dir(default_download_dir)
            self.download_dir = validated
            self.settings.default_download_dir = str(validated)
            record_recent_folder(self.settings, validated)
        if recent_folder is not None:
            validated = validate_save_dir(recent_folder)
            record_recent_folder(self.settings, validated)
        if ask_where_to_save is not None:
            self.settings.ask_where_to_save = bool(ask_where_to_save)
        if minimize_to_tray_on_close is not None:
            self.settings.minimize_to_tray_on_close = bool(minimize_to_tray_on_close)
        if auto_category_folders is not None:
            self.settings.auto_category_folders = bool(auto_category_folders)
        save_settings(self.settings, self.state_dir)
        self._broadcast_snapshot()
        return self.settings

    def _load_queue(self) -> None:
        if not self.queue_path.exists():
            return
        try:
            raw = json.loads(self.queue_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and "id" in item and "url" in item:
                        job = DownloadJob.from_dict(item)
                        self.jobs[job.id] = job
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass

    def _save_queue(self) -> None:
        payload = [job.to_dict() for job in self.jobs.values()]
        with contextlib.suppress(OSError):
            save_meta_atomic(self.queue_path, payload)

    def _broadcast_snapshot(self) -> None:
        if not self._sse_clients:
            return
        data = json.dumps({"jobs": [j.to_dict() for j in self.jobs.values()]})
        for q in list(self._sse_clients):
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(data)

    def _safe_target_path(
        self,
        raw_filename: str | None,
        url: str,
        *,
        save_dir: str | Path | None = None,
    ) -> tuple[str, str]:
        base_dir = validate_save_dir(save_dir) if save_dir else self.download_dir
        parsed = urlparse(url)
        url_leaf = unquote(parsed.path.rstrip("/").split("/")[-1]) if parsed.path else ""
        if not url_leaf or not has_file_extension(url_leaf):
            qs = parse_qs(parsed.query)
            for key in ("filename", "file", "name", "download"):
                cand = (qs.get(key) or [""])[0].strip()
                if cand:
                    url_leaf = cand.replace("\\", "/").split("/")[-1]
                    break
        url_ext = Path(sanitize_filename(url_leaf)).suffix if url_leaf else ""

        if raw_filename:
            leaf = raw_filename.replace("\\", "/").split("/")[-1]
            name = sanitize_filename(leaf)
            if not has_file_extension(name) and url_ext and has_file_extension("x" + url_ext):
                name = sanitize_filename(name + url_ext)
            target_dir = base_dir if save_dir else pick_category_subfolder(base_dir, name, self.settings)
            out_path = (target_dir / name).resolve()
            if out_path.parent != target_dir:
                out_path = target_dir / "downloaded_file"
            return name, str(out_path)
        if url.strip().lower().startswith("magnet:?"):
            dn = parse_qs(parsed.query).get("dn", [""])[0]
            name = sanitize_filename(dn) if dn else "torrent_download"
            return name, str((base_dir / name).resolve())
        if url_leaf and has_file_extension(url_leaf):
            name = sanitize_filename(url_leaf)
            target_dir = base_dir if save_dir else pick_category_subfolder(base_dir, name, self.settings)
            return name, str((target_dir / name).resolve())
        # Leave filename unresolved (directory path ending with '\') so probe resolves Content-Disposition/Content-Type
        return "", str(base_dir).rstrip("\\/") + "\\"

    def _get_candidates(self) -> list[InterfaceInfo]:
        if self.candidates_override is not None:
            return list(self.candidates_override)
        return detect_interfaces()

    def _check_auth(self, request: web.Request, allow_query_token: bool = False) -> bool:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            candidate = auth[7:].strip()
            if hmac.compare_digest(candidate, self.token):
                return True
        if allow_query_token:
            q_tok = request.query.get("token", "")
            if q_tok and hmac.compare_digest(q_tok, self.token):
                return True
        return False

    @web.middleware
    async def _cors_and_auth_middleware(self, request: web.Request, handler):
        origin = request.headers.get("Origin")
        if not _is_allowed_origin(origin):
            return web.json_response({"error": "Origin not allowed"}, status=403)

        cors_headers = {}
        if origin:
            cors_headers = {
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Vary": "Origin",
            }

        if request.method == "OPTIONS":
            return web.Response(status=204, headers=cors_headers)

        if request.path not in ("/", "/api/health"):
            allow_q = request.path == "/api/events"
            if not self._check_auth(request, allow_query_token=allow_q):
                return web.json_response(
                    {"error": "Unauthorized"}, status=401, headers=cors_headers
                )

        resp = await handler(request)
        resp.headers.update(cors_headers)
        return resp

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._cors_and_auth_middleware])
        app.router.add_get("/", self._handle_dashboard)
        app.router.add_get("/api/health", self._handle_health)
        app.router.add_get("/api/interfaces", self._handle_interfaces)
        app.router.add_get("/api/downloads", self._handle_list_downloads)
        app.router.add_post("/api/downloads", self._handle_add_download)
        app.router.add_post("/api/downloads/{id}/confirm", self._handle_confirm)
        app.router.add_post("/api/downloads/{id}/pause", self._handle_pause)
        app.router.add_post("/api/downloads/{id}/resume", self._handle_resume)
        app.router.add_post("/api/downloads/{id}/cancel", self._handle_cancel)
        app.router.add_post("/api/downloads/{id}/open-folder", self._handle_open_folder)
        app.router.add_delete("/api/downloads/{id}", self._handle_delete)
        app.router.add_get("/api/events", self._handle_events)
        app.router.add_get("/api/updates", self._handle_updates)
        app.router.add_get("/api/settings", self._handle_get_settings)
        app.router.add_post("/api/settings", self._handle_update_settings)
        app.router.add_post("/api/browse-folder", self._handle_browse_folder)
        app.router.add_post("/api/show-window", self._handle_show_window)
        return app

    async def _handle_dashboard(self, request: web.Request) -> web.Response:
        html_path = _resolve_dashboard_html()
        if not html_path.exists():
            return web.Response(text="Dashboard assets missing", status=404)
        return web.Response(
            text=html_path.read_text(encoding="utf-8"),
            content_type="text/html",
        )

    async def _handle_updates(self, request: web.Request) -> web.Response:
        try:
            info = await check_for_updates(current_version=APP_VERSION)
            return web.json_response(
                {
                    "current_version": info.current_version,
                    "latest_version": info.latest_version,
                    "update_available": info.update_available,
                    "release_url": info.release_url,
                    "asset_url": info.asset_url,
                    "asset_name": info.asset_name,
                    "expected_sha256": info.expected_sha256,
                    "notes": info.notes,
                }
            )
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=502)

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "version": 1, "port": self.port})

    async def _handle_interfaces(self, request: web.Request) -> web.Response:
        ifaces = self._get_candidates()
        return web.json_response(
            {
                "interfaces": [
                    {
                        "name": i.name,
                        "ip": i.ip,
                        "speed_mbps": i.speed_mbps,
                        "if_index": i.if_index,
                        "dns_servers": list(i.dns_servers),
                    }
                    for i in ifaces
                ]
            }
        )

    async def _handle_list_downloads(self, request: web.Request) -> web.Response:
        ordered = sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)
        return web.json_response({"jobs": [j.to_dict() for j in ordered]})

    async def _handle_add_download(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict) or not body.get("url"):
            return web.json_response({"error": "Field 'url' is required"}, status=400)

        raw_url = str(body["url"]).strip()
        parsed = urlparse(raw_url)
        if not is_torrent_target(raw_url) and (
            parsed.scheme.lower() not in ("http", "https") or not parsed.netloc
        ):
            return web.json_response(
                {"error": "Only http://, https://, magnet:?, or .torrent URLs are allowed"},
                status=400,
            )

        headers: dict[str, str] = {}
        if isinstance(body.get("headers"), dict):
            headers.update({str(k): str(v) for k, v in body["headers"].items()})
        if body.get("cookies"):
            headers["Cookie"] = str(body["cookies"])
        if body.get("referer"):
            headers["Referer"] = str(body["referer"])
        if body.get("user_agent"):
            headers["User-Agent"] = str(body["user_agent"])

        mirrors = [
            str(m).strip()
            for m in (body.get("mirrors") or [])
            if isinstance(m, str) and urlparse(m.strip()).scheme.lower() in ("http", "https")
        ]
        extract_media = bool(body.get("extract_media", False))
        raw_save_dir = body.get("save_dir")
        resolved_save_dir: str | None = None
        if raw_save_dir is not None and str(raw_save_dir).strip():
            try:
                validated_dir = validate_save_dir(str(raw_save_dir))
                resolved_save_dir = str(validated_dir)
                self.update_settings(recent_folder=resolved_save_dir)
            except DownloadError as exc:
                return web.json_response({"error": str(exc)}, status=400)

        target_base = resolved_save_dir or str(self.download_dir)
        if extract_media and not body.get("filename"):
            filename, out_path = "pending", target_base.rstrip("\\/") + "\\"
        else:
            filename, out_path = self._safe_target_path(
                body.get("filename"), raw_url, save_dir=resolved_save_dir
            )

        auto_start = bool(body.get("auto_start", True))
        skip_prompt = bool(body.get("skip_prompt", False))
        ask_user = (
            auto_start
            and resolved_save_dir is None
            and not skip_prompt
            and self.confirm_save_handler is not None
            and self.settings.ask_where_to_save
        )
        workers = body.get("workers")
        if workers is not None:
            try:
                workers = max(1, int(workers))
            except (TypeError, ValueError):
                workers = None

        job = DownloadJob(
            id=uuid.uuid4().hex[:12],
            url=raw_url,
            filename=filename or "pending",
            output_path=out_path,
            save_dir=resolved_save_dir or str(self.download_dir),
            source=str(body.get("source") or ("extension" if headers else "api")),
            status="awaiting_save" if ask_user else ("queued" if auto_start else "paused"),
            headers=headers,
            mirrors=mirrors,
            workers=workers,
            extract=bool(body.get("extract", False)),
            extract_media=extract_media,
            stream_quality=str(body.get("stream_quality") or body.get("quality") or "best"),
        )
        self.jobs[job.id] = job
        self._save_queue()
        self._broadcast_snapshot()
        if ask_user and self.confirm_save_handler is not None:
            self.confirm_save_handler(job)
        elif auto_start:
            self._schedule_pending()
        return web.json_response({"job": job.to_dict()}, status=201)

    def confirm_job_destination(
        self,
        job_id: str,
        *,
        save_dir: str | Path | None = None,
        filename: str | None = None,
        start_now: bool = True,
        remember_default: bool = False,
        ask_where_to_save: bool | None = None,
    ) -> DownloadJob:
        job = self.jobs.get(job_id)
        if not job:
            raise DownloadError("Job not found")

        chosen_dir = validate_save_dir(save_dir or job.save_dir or self.download_dir)
        new_name, new_out = self._safe_target_path(
            filename if filename else (job.filename if job.filename != "pending" else None),
            job.url,
            save_dir=chosen_dir,
        )
        job.save_dir = str(chosen_dir)
        job.filename = new_name or job.filename
        job.output_path = new_out
        if job.status in ("awaiting_save", "paused", "failed"):
            job.status = "queued" if start_now else "paused"
            job.error = None
            job.cancel_requested = False

        self.update_settings(
            default_download_dir=str(chosen_dir) if remember_default else None,
            recent_folder=str(chosen_dir),
            ask_where_to_save=ask_where_to_save,
        )
        self._save_queue()
        self._broadcast_snapshot()
        if start_now:
            self._schedule_pending()
        return job

    async def _handle_confirm(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Invalid JSON object"}, status=400)
        try:
            job = self.confirm_job_destination(
                request.match_info["id"],
                save_dir=body.get("save_dir"),
                filename=body.get("filename"),
                start_now=bool(body.get("start_now", True)),
                remember_default=bool(body.get("remember_default", False)),
                ask_where_to_save=body.get("ask_where_to_save"),
            )
            return web.json_response({"job": job.to_dict()})
        except DownloadError as exc:
            status = 404 if str(exc) == "Job not found" else 400
            return web.json_response({"error": str(exc)}, status=status)

    async def _handle_open_folder(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        target = Path(job.output_path) if job.output_path else self.download_dir
        try:
            if sys.platform == "win32":
                if target.exists() and target.is_file():
                    subprocess.Popen(["explorer.exe", f"/select,{target}"])
                else:
                    folder = target if target.is_dir() else (Path(job.save_dir) if job.save_dir else self.download_dir)
                    if folder.exists():
                        os.startfile(str(folder))  # type: ignore[attr-defined]
            return web.json_response({"ok": True, "path": str(target)})
        except OSError as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_get_settings(self, request: web.Request) -> web.Response:
        return web.json_response({"settings": self.settings.to_dict()})

    async def _handle_update_settings(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "Invalid JSON object"}, status=400)
        try:
            updated = self.update_settings(
                default_download_dir=body.get("default_download_dir"),
                ask_where_to_save=body.get("ask_where_to_save"),
                minimize_to_tray_on_close=body.get("minimize_to_tray_on_close"),
                auto_category_folders=body.get("auto_category_folders"),
            )
            return web.json_response({"settings": updated.to_dict()})
        except DownloadError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_browse_folder(self, request: web.Request) -> web.Response:
        initial = str(self.download_dir)
        with contextlib.suppress(Exception):
            body = await request.json()
            if isinstance(body, dict) and body.get("initial_dir"):
                initial = str(body["initial_dir"])
        try:
            if self.browse_handler is not None:
                chosen = await asyncio.to_thread(self.browse_handler, initial)
            else:
                chosen = await asyncio.to_thread(browse_folder_dialog, initial)
            if chosen:
                self.update_settings(recent_folder=chosen)
            return web.json_response({"folder": chosen, "cancelled": chosen is None})
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=500)

    async def _handle_show_window(self, request: web.Request) -> web.Response:
        if self.show_window_handler is not None:
            self.show_window_handler()
        return web.json_response({"ok": True, "shown": self.show_window_handler is not None})

    async def _handle_pause(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status in ("queued", "downloading"):
            if job.stop_event is not None:
                job.stop_event.set()
            if job.status == "queued":
                job.status = "paused"
            self._save_queue()
            self._broadcast_snapshot()
        return web.json_response({"job": job.to_dict()})

    async def _handle_resume(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status in ("paused", "failed", "awaiting_save"):
            job.status = "queued"
            job.error = None
            job.cancel_requested = False
            self._save_queue()
            self._broadcast_snapshot()
            self._schedule_pending()
        return web.json_response({"job": job.to_dict()})

    async def _handle_cancel(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        job.cancel_requested = True
        if job.stop_event is not None:
            job.stop_event.set()
        job.status = "cancelled"
        job.speed_bps = 0.0
        if job.task is None or job.task.done():
            self._cleanup_job_sidecars(job)
        self._save_queue()
        self._broadcast_snapshot()
        return web.json_response({"job": job.to_dict()})

    async def _handle_delete(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        if not job:
            return web.json_response({"error": "Job not found"}, status=404)
        if job.status == "downloading":
            return web.json_response({"error": "Pause or cancel active job before deleting"}, status=409)
        self.jobs.pop(job.id, None)
        self._save_queue()
        self._broadcast_snapshot()
        return web.json_response({"deleted": job.id})

    async def _handle_events(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=16)
        self._sse_clients.add(q)
        try:
            initial = json.dumps({"jobs": [j.to_dict() for j in self.jobs.values()]})
            await resp.write(f"data: {initial}\n\n".encode("utf-8"))
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=10.0)
                    await resp.write(f"data: {msg}\n\n".encode("utf-8"))
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self._sse_clients.discard(q)
        return resp

    def _cleanup_job_sidecars(self, job: DownloadJob) -> None:
        if not job.output_path or job.output_path.endswith(("\\", "/")):
            return
        p = Path(job.output_path)
        safe_unlink(p.with_name(p.name + ".part"))
        safe_unlink(p.with_name(p.name + ".part.meta.json"))

    def _active_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j.status == "downloading")

    def _schedule_pending(self) -> None:
        while self._active_count() < self.max_jobs:
            next_job = next(
                (j for j in sorted(self.jobs.values(), key=lambda x: x.created_at) if j.status == "queued"),
                None,
            )
            if next_job is None:
                break
            next_job.status = "downloading"
            next_job.stop_event = asyncio.Event()
            next_job.error = None
            next_job.task = asyncio.create_task(self._execute_job(next_job))
        self._save_queue()
        self._broadcast_snapshot()

    async def _execute_job(self, job: DownloadJob) -> None:
        def on_progress(info: dict) -> None:
            job.total_size = info.get("total_size", job.total_size)
            job.completed_bytes = int(info.get("completed_bytes") or 0)
            job.speed_bps = float(info.get("speed_bps") or 0.0)
            job.interfaces = dict(info.get("interfaces") or {})
            if info.get("final_path"):
                fp = Path(str(info["final_path"]))
                job.output_path = str(fp)
                job.filename = fp.name
            self._broadcast_snapshot()

        try:
            candidates = self._get_candidates()
            if not candidates:
                raise DownloadError("No active network interfaces available")

            job_dir = Path(job.save_dir) if job.save_dir else self.download_dir
            if is_torrent_target(job.url):
                final_path = await download_torrent(
                    job.url,
                    job_dir,
                    candidates,
                    progress_callback=on_progress,
                    stop_event=job.stop_event,
                )
            else:
                target_url = job.url
                dl_headers = dict(job.headers)
                out_arg = job.output_path or (str(job_dir) + "\\")
                detected_stream = None

                if job.extract_media:
                    media = await resolve_media_url(
                        job.url,
                        quality=job.stream_quality,
                        headers=dl_headers,
                    )
                    target_url = media.url
                    dl_headers = {**media.headers, **dl_headers}
                    media_ext = Path(media.filename).suffix
                    if job.filename and job.filename != "pending" and job.output_path and not job.output_path.endswith(("\\", "/")):
                        chosen_name = sanitize_filename(job.filename)
                        if not has_file_extension(chosen_name) and media_ext:
                            chosen_name = sanitize_filename(chosen_name + media_ext)
                        job.filename = chosen_name
                        out_arg = str((job_dir / chosen_name).resolve())
                    else:
                        job.filename = media.filename
                        out_arg = str((job_dir / sanitize_filename(media.filename)).resolve())
                    if media.filesize:
                        job.total_size = media.filesize
                    if media.is_manifest:
                        detected_stream = is_stream_manifest(target_url) or "hls"
                elif not job.mirrors:
                    detected_stream = is_stream_manifest(target_url)

                if detected_stream:
                    final_path = await download_stream(
                        url=target_url,
                        output=out_arg,
                        candidates=candidates,
                        stream_kind=detected_stream,
                        quality=job.stream_quality,
                        workers_per_iface=job.workers or self.default_workers,
                        custom_headers=dl_headers,
                        backend=self.backend,
                    )
                else:
                    final_path = await download_file(
                        url=target_url,
                        output=out_arg,
                        candidates=candidates,
                        workers_per_iface=job.workers or self.default_workers,
                        auto_scale=self.auto_scale,
                        max_workers_per_iface=self.max_workers_per_iface,
                        custom_headers=dl_headers,
                        mirrors=job.mirrors or None,
                        backend=self.backend,
                        manual_ips=self.manual_ips,
                        hot_plug=(not self.manual_ips),
                        external_stop_event=job.stop_event,
                        progress_callback=on_progress,
                        quiet=True,
                    )
            job.output_path = str(final_path)
            job.filename = final_path.name
            job.status = "completed"
            job.speed_bps = 0.0
            if final_path.exists():
                sz = final_path.stat().st_size
                job.total_size = sz
                job.completed_bytes = sz
            run_post_actions(final_path, extract=job.extract, notify=self.notify)
        except KeyboardInterrupt:
            job.speed_bps = 0.0
            if job.cancel_requested:
                job.status = "cancelled"
                self._cleanup_job_sidecars(job)
            else:
                job.status = "paused"
        except Exception as exc:
            job.speed_bps = 0.0
            job.status = "cancelled" if job.cancel_requested else "failed"
            job.error = str(exc)
        finally:
            job.stop_event = None
            job.task = None
            self._save_queue()
            self._broadcast_snapshot()
            self._schedule_pending()

    async def start(self) -> int:
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        # Update actual bound port if port=0 was passed in tests
        for s in site._server.sockets:  # type: ignore[union-attr]
            self.port = s.getsockname()[1]
            break
        with contextlib.suppress(OSError):
            save_meta_atomic(
                self.state_dir / "server_state.json",
                {"port": self.port, "host": self.host, "pid": os.getpid()},
            )
        self._schedule_pending()
        return self.port

    async def stop(self) -> None:
        for job in self.jobs.values():
            if job.stop_event is not None:
                job.stop_event.set()
        active_tasks = [j.task for j in self.jobs.values() if j.task is not None and not j.task.done()]
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        self._save_queue()
        safe_unlink(self.state_dir / "server_state.json")
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None


async def run_queue_server(server: DownloadQueueServer) -> None:
    bound_port = await server.start()
    console.print(f"[bold green]SpeedForge Queue Daemon listening:[/bold green] http://{server.host}:{bound_port}")
    console.print(f"[cyan]Web Dashboard:[/cyan] http://{server.host}:{bound_port}/#token={server.token}")
    console.print(f"[cyan]Download folder:[/cyan] {server.download_dir}")
    console.print(f"[cyan]Extension Auth Token:[/cyan] [bold yellow]{server.token}[/bold yellow]")
    console.print("[dim]Press Ctrl+C to pause active jobs and shut down cleanly.[/dim]")

    stop_ev = asyncio.Event()
    loop = asyncio.get_running_loop()
    try:
        import signal
        import threading

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop_ev.set))
    except Exception:
        pass

    try:
        await stop_ev.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await server.stop()
