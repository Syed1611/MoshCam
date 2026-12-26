$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$PyInstaller = Join-Path $Root ".venv\Scripts\pyinstaller.exe"
$Version = "2.5.1"
$AppName = "MoshCam"
$StageRoot = Join-Path $Root "build_stage"
$ReleaseDir = Join-Path $Root "dist\$AppName"
$ZipPath = Join-Path $Root "dist\$AppName-v$Version-win64.zip"
$IconPath = Join-Path $Root "assets\moshcam.ico"
$VersionFile = Join-Path $Root "version_info.txt"

if (-not (Test-Path $PyInstaller)) {
    throw "PyInstaller not found in .venv. Run: .venv\Scripts\pip install pyinstaller"
}

Write-Host "[1/4] Cleaning old build and dist clutter..." -ForegroundColor Cyan
Remove-Item -Recurse -Force (Join-Path $Root "build"), $StageRoot, (Join-Path $Root "dist") -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path $StageRoot, $ReleaseDir | Out-Null

Write-Host "[2/4] Building single-file windowed $AppName.exe (--onefile)..." -ForegroundColor Cyan
& $PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name $AppName `
    --icon $IconPath `
    --version-file $VersionFile `
    --add-data "$IconPath;assets" `
    --distpath $StageRoot `
    --paths (Join-Path $Root "src") `
    --collect-all av `
    --collect-binaries pyvirtualcam `
    --hidden-import pyvirtualcam._native_windows_obs `
    --hidden-import pyvirtualcam._native_windows_unity_capture `
    --collect-data cv2 `
    --exclude-module pytest `
    (Join-Path $Root "launcher.py")

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

Write-Host "[3/4] Assembling minimal release folder (only EXE + CREDITS + LICENSE)..." -ForegroundColor Cyan
Move-Item (Join-Path $StageRoot "$AppName.exe") (Join-Path $ReleaseDir "$AppName.exe") -Force
Copy-Item (Join-Path $Root "CREDITS.md") $ReleaseDir -Force
Copy-Item (Join-Path $Root "LICENSE") $ReleaseDir -Force

Write-Host "[4/4] Creating distributable ZIP and SHA256SUMS.txt..." -ForegroundColor Cyan
Compress-Archive -Path $ReleaseDir -DestinationPath $ZipPath -CompressionLevel Optimal

$HashLines = @()
foreach ($f in @((Join-Path $ReleaseDir "$AppName.exe"), $ZipPath)) {
    $h = (Get-FileHash -Algorithm SHA256 $f).Hash.ToLower()
    $HashLines += "$h  $(Split-Path -Leaf $f)"
}
$HashLines | Set-Content -Encoding ASCII (Join-Path $Root "dist\SHA256SUMS.txt")

# Remove PyInstaller temp directories so no decoy files remain.
Remove-Item -Recurse -Force (Join-Path $Root "build"), $StageRoot -ErrorAction SilentlyContinue

$SizeMB = [math]::Round((Get-Item $ZipPath).Length / 1MB, 1)
Write-Host ""
Write-Host "BUILD COMPLETE: $ZipPath ($SizeMB MB)" -ForegroundColor Green
Write-Host "Single EXE:     $ReleaseDir\$AppName.exe" -ForegroundColor Green
Write-Host "Checksums:      $Root\dist\SHA256SUMS.txt" -ForegroundColor Green
