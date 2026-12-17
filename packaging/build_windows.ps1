param(
    [string]$Version = "1.1.0",
    [switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root

Write-Host "==> Generating packaging\speedforge.ico..." -ForegroundColor Cyan
python -c "from pathlib import Path; from dual_dl_core.tray import create_tray_icon_image; img = create_tray_icon_image(256); img.save(Path('packaging/speedforge.ico'), format='ICO', sizes=[(256,256),(128,128),(64,64),(32,32),(16,16)])"
if ($LASTEXITCODE -ne 0) { throw "Failed to generate speedforge.ico" }

Write-Host "==> Building SpeedForge PyInstaller bundle..." -ForegroundColor Cyan
python -m PyInstaller --noconfirm --clean packaging\dual_dl.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$ExePath = Join-Path $Root "dist\SpeedForge\SpeedForge.exe"
$GuiExePath = Join-Path $Root "dist\SpeedForge\SpeedForgeGUI.exe"
if (-not (Test-Path $ExePath)) { throw "Expected executable missing: $ExePath" }
if (-not (Test-Path $GuiExePath)) { throw "Expected GUI executable missing: $GuiExePath" }

Write-Host "==> Running executable smoke checks..." -ForegroundColor Cyan
& $ExePath --version
if ($LASTEXITCODE -ne 0) { throw "--version check failed" }
& $ExePath --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw "--help check failed" }
& $ExePath --list-interfaces
if ($LASTEXITCODE -ne 0) { throw "--list-interfaces check failed" }

Write-Host "==> Packaging Portable ZIP & Browser Extension ZIP..." -ForegroundColor Cyan
$PortableZip = Join-Path $Root "dist\SpeedForge-Portable-$Version-win64.zip"
if (Test-Path $PortableZip) { Remove-Item $PortableZip -Force }
Compress-Archive -Path (Join-Path $Root "dist\SpeedForge\*") -DestinationPath $PortableZip -CompressionLevel Optimal

$ExtZip = Join-Path $Root "dist\SpeedForge-Extension-$Version.zip"
if (Test-Path $ExtZip) { Remove-Item $ExtZip -Force }
Compress-Archive -Path (Join-Path $Root "extension\*") -DestinationPath $ExtZip -CompressionLevel Optimal

if (-not $SkipInstaller) {
    $isccCmd = Get-Command "iscc.exe" -ErrorAction SilentlyContinue
    $isccExe = $null
    if ($isccCmd) {
        $isccExe = $isccCmd.Source
    } else {
        $defaultIscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
        if (Test-Path $defaultIscc) { $isccExe = $defaultIscc }
    }
    if ($isccExe) {
        Write-Host "==> Compiling Inno Setup installer via $isccExe..." -ForegroundColor Cyan
        & $isccExe "/DMyAppVersion=$Version" (Join-Path $Root "packaging\installer.iss")
        if ($LASTEXITCODE -ne 0) { throw "Inno Setup compilation failed" }
    } else {
        Write-Warning "Inno Setup (iscc.exe) not found; skipping installer compilation."
    }
}

Write-Host "==> Generating SHA256SUMS.txt..." -ForegroundColor Cyan
$Artifacts = Get-ChildItem (Join-Path $Root "dist") -File | Where-Object {
    $_.Name -match '\.(exe|zip)$'
}
$SumLines = @()
foreach ($item in $Artifacts) {
    $hash = (Get-FileHash -Path $item.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $SumLines += "$hash  $($item.Name)"
    Set-Content -Path ($item.FullName + ".sha256") -Value "$hash  $($item.Name)" -Encoding ASCII
}
$SumLines | Set-Content -Path (Join-Path $Root "dist\SHA256SUMS.txt") -Encoding ASCII

$NotesLines = @(
    "## SpeedForge v$Version",
    "",
    "Combine Wi-Fi + 5G USB tethering speeds natively on Windows without a VPN or external proxy.",
    "",
    "### SHA-256 Checksums",
    "``````"
) + $SumLines + @("``````")
$NotesLines | Set-Content -Path (Join-Path $Root "dist\RELEASE_NOTES.md") -Encoding UTF8
Write-Host "==> Build complete! Artifacts written to dist\" -ForegroundColor Green
