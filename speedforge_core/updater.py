from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request

from .models import APP_VERSION, GITHUB_REPO, DownloadError
from .storage import compute_sha256


@dataclass(frozen=True)
class UpdateInfo:
    current_version: str
    latest_version: str
    update_available: bool
    release_url: str
    asset_url: str | None = None
    asset_name: str | None = None
    expected_sha256: str | None = None
    notes: str = ""


def parse_semver(version: str) -> tuple[int, ...]:
    cleaned = version.strip().lstrip("vV")
    nums = [int(p) for p in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest: str, current: str = APP_VERSION) -> bool:
    a = list(parse_semver(latest))
    b = list(parse_semver(current))
    max_len = max(len(a), len(b))
    a.extend([0] * (max_len - len(a)))
    b.extend([0] * (max_len - len(b)))
    return tuple(a) > tuple(b)


def get_configured_repo() -> str:
    return os.environ.get("SPEEDFORGE_UPDATE_REPO", GITHUB_REPO).strip() or GITHUB_REPO


def parse_release_payload(payload: dict, current_version: str = APP_VERSION) -> UpdateInfo:
    tag = str(payload.get("tag_name") or current_version)
    latest = tag.lstrip("vV")
    release_url = str(payload.get("html_url") or f"https://github.com/{get_configured_repo()}/releases")
    notes = str(payload.get("body") or "")

    asset_url: str | None = None
    asset_name: str | None = None
    sha_asset_url: str | None = None
    found_primary_setup = False
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        dl_url = str(asset.get("browser_download_url") or "")
        low = name.lower()
        if low.endswith(".sha256") and dl_url:
            sha_asset_url = dl_url
        elif low.endswith((".exe", ".msi", ".zip")) and "setup" in low and dl_url:
            if "companion" not in low:
                asset_url = dl_url
                asset_name = name
                found_primary_setup = True
            elif not found_primary_setup and asset_url is None:
                asset_url = dl_url
                asset_name = name
        elif asset_url is None and low.endswith(".exe") and dl_url:
            asset_url = dl_url
            asset_name = name

    expected_sha256: str | None = None
    # Check release notes for inline SHA256 if no sidecar or parse sidecar when checking live
    m = re.search(r"\b([a-fA-F0-9]{64})\b", notes)
    if m:
        expected_sha256 = m.group(1).lower()
    if sha_asset_url and expected_sha256 is None:
        expected_sha256 = None  # Resolved lazily if downloading update

    return UpdateInfo(
        current_version=current_version,
        latest_version=latest,
        update_available=is_newer_version(latest, current_version),
        release_url=release_url,
        asset_url=asset_url,
        asset_name=asset_name,
        expected_sha256=expected_sha256,
        notes=notes[:600],
    )


def check_for_updates_sync(
    *,
    current_version: str = APP_VERSION,
    repo: str | None = None,
    timeout_sec: float = 8.0,
) -> UpdateInfo:
    target_repo = repo or get_configured_repo()
    api_url = f"https://api.github.com/repos/{target_repo}/releases/latest"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"SpeedForge/{current_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise DownloadError(f"No published GitHub releases found at {target_repo}") from exc
        raise DownloadError(f"GitHub update check failed: HTTP {exc.code}") from exc
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise DownloadError(f"Update check failed: {exc}") from exc

    return parse_release_payload(data, current_version=current_version)


async def check_for_updates(
    *,
    current_version: str = APP_VERSION,
    repo: str | None = None,
    timeout_sec: float = 8.0,
) -> UpdateInfo:
    return await asyncio.to_thread(
        check_for_updates_sync,
        current_version=current_version,
        repo=repo,
        timeout_sec=timeout_sec,
    )


def verify_update_sha256(file_path: Path, expected_sha256: str) -> bool:
    actual = compute_sha256(file_path)
    return actual.lower() == expected_sha256.strip().lower()
