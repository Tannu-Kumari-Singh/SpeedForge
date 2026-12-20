"""Build and validate per-browser SpeedForge extension packages.

Structure:
    extension/common/                   Shared JS, HTML, CSS, and icons
    extension/targets/chromium/         Chrome / Edge / Brave / Opera manifest.json
    extension/targets/firefox/          Firefox AMO manifest.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
COMMON_DIR = ROOT / "extension" / "common"
CHROMIUM_MANIFEST = ROOT / "extension" / "targets" / "chromium" / "manifest.json"
FIREFOX_MANIFEST = ROOT / "extension" / "targets" / "firefox" / "manifest.json"
PYPROJECT = ROOT / "pyproject.toml"
MODELS_PY = ROOT / "speedforge_core" / "models.py"
DIST_DIR = ROOT / "dist"


def _read_pyproject_version() -> str:
    text = PYPROJECT.read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    if not m:
        raise ValueError("Could not find version in pyproject.toml")
    return m.group(1)


def _read_models_version() -> str:
    text = MODELS_PY.read_text(encoding="utf-8")
    m = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    if not m:
        raise ValueError("Could not find APP_VERSION in speedforge_core/models.py")
    return m.group(1)


def validate_manifests(expected_version: str | None = None) -> tuple[str, dict, dict]:
    chrom = json.loads(CHROMIUM_MANIFEST.read_text(encoding="utf-8"))
    ff = json.loads(FIREFOX_MANIFEST.read_text(encoding="utf-8"))
    py_ver = _read_pyproject_version()
    app_ver = _read_models_version()

    versions = {
        "pyproject.toml": py_ver,
        "speedforge_core/models.py": app_ver,
        "chromium/manifest.json": chrom.get("version"),
        "firefox/manifest.json": ff.get("version"),
    }
    if expected_version:
        versions["--version"] = expected_version

    unique = set(versions.values())
    if len(unique) != 1:
        raise ValueError(f"Version mismatch detected: {versions}")

    # Chromium policy checks
    if chrom.get("manifest_version") != 3:
        raise ValueError("Chromium manifest must use manifest_version 3")
    if "browser_specific_settings" in chrom:
        raise ValueError("Chromium manifest must not contain Firefox browser_specific_settings")
    sw = chrom.get("background", {}).get("service_worker")
    if not sw or not (COMMON_DIR / sw).is_file():
        raise ValueError(f"Chromium background.service_worker missing in common/: {sw}")

    # Firefox AMO policy checks
    if ff.get("manifest_version") != 3:
        raise ValueError("Firefox manifest must use manifest_version 3")
    gecko = ff.get("browser_specific_settings", {}).get("gecko", {})
    if not gecko.get("id"):
        raise ValueError("Firefox manifest missing browser_specific_settings.gecko.id")
    if not gecko.get("strict_min_version"):
        raise ValueError("Firefox manifest missing browser_specific_settings.gecko.strict_min_version")
    dcp = gecko.get("data_collection_permissions", {}).get("required")
    if not isinstance(dcp, list) or not dcp:
        raise ValueError("Firefox manifest missing non-empty data_collection_permissions.required")
    scripts = ff.get("background", {}).get("scripts") or []
    if not scripts or not all((COMMON_DIR / s).is_file() for s in scripts):
        raise ValueError(f"Firefox background.scripts missing in common/: {scripts}")

    # Shared asset checks
    for name, manifest in (("chromium", chrom), ("firefox", ff)):
        popup = manifest.get("action", {}).get("default_popup")
        if popup and not (COMMON_DIR / popup).is_file():
            raise ValueError(f"{name} popup missing: {popup}")
        for icon in (manifest.get("icons") or {}).values():
            if not (COMMON_DIR / icon).is_file():
                raise ValueError(f"{name} icon missing: {icon}")

    return py_ver, chrom, ff


def _build_zip(target_manifest: Path, output_zip: Path) -> None:
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(COMMON_DIR.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(COMMON_DIR).as_posix())
        zf.write(target_manifest, "manifest.json")

    with zipfile.ZipFile(output_zip, "r") as zf:
        bad = [info.filename for info in zf.infolist() if "\\" in info.filename]
        if bad:
            raise ValueError(f"Backslash paths detected in {output_zip.name}: {bad}")


def run_addons_linter(firefox_zip: Path) -> None:
    npx = shutil.which("npx") or "npx"
    proc = subprocess.run(
        [npx, "--yes", "addons-linter", str(firefox_zip)],
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(proc.returncode)


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate and package SpeedForge browser extensions.")
    parser.add_argument("--version", help="Assert all manifests and project files match this version")
    parser.add_argument("--check-only", action="store_true", help="Only validate manifests and version sync")
    parser.add_argument("--lint", action="store_true", help="Run Mozilla addons-linter on the Firefox ZIP")
    args = parser.parse_args()

    version, _chrom, _ff = validate_manifests(expected_version=args.version)
    print(f"Manifest & version sync OK (v{version})")

    if args.check_only:
        return 0

    chrom_zip = DIST_DIR / f"SpeedForge-Extension-Chromium-{version}.zip"
    legacy_zip = DIST_DIR / f"SpeedForge-Extension-{version}.zip"
    ff_zip = DIST_DIR / f"SpeedForge-Extension-Firefox-{version}.zip"

    _build_zip(CHROMIUM_MANIFEST, chrom_zip)
    shutil.copy2(chrom_zip, legacy_zip)
    _build_zip(FIREFOX_MANIFEST, ff_zip)
    print(f"Built:\n  - {chrom_zip}\n  - {legacy_zip}\n  - {ff_zip}")

    if args.lint:
        run_addons_linter(ff_zip)

    return 0


if __name__ == "__main__":
    sys.exit(main())
