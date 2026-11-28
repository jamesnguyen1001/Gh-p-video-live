param(
    [string]$OutZip = ""
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$RootDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ReleaseDir = Join-Path $RootDir "release"
$StageDir = Join-Path $ReleaseDir "Tool_Video_Roblox"
if (-not $OutZip) {
    $OutZip = Join-Path $ReleaseDir "Tool_Video_Roblox_Portable.zip"
}

$FilesToInclude = @(
    "app.py",
    "core.py",
    "yt_auth.py",
    "updater.py",
    "bootstrap.ps1",
    "run.bat",
    "Mo_Tool.vbs",
    "Cap_Nhat_YtDlp.bat",
    "requirements.txt",
    "version.json",
    "update_config.json",
    "HUONG_DAN_SU_DUNG.txt",
    "assets\intermission.png"
)

if (Test-Path $StageDir) {
    Remove-Item $StageDir -Recurse -Force
}
if (Test-Path $OutZip) {
    Remove-Item $OutZip -Force
}
New-Item -ItemType Directory -Force -Path $StageDir | Out-Null

foreach ($rel in $FilesToInclude) {
    $src = Join-Path $RootDir $rel
    if (-not (Test-Path $src)) {
        throw "Thieu file bat buoc khi dong goi: $rel"
    }
    $dst = Join-Path $StageDir $rel
    $dstParent = Split-Path -Parent $dst
    if (-not (Test-Path $dstParent)) {
        New-Item -ItemType Directory -Force -Path $dstParent | Out-Null
    }
    Copy-Item $src $dst -Force
}

Compress-Archive -Path $StageDir -DestinationPath $OutZip -CompressionLevel Optimal -Force

$zipInfo = Get-Item $OutZip
Write-Host "============================================================" -ForegroundColor Green
Write-Host "  DA DONG GOI SACH THANH CONG!" -ForegroundColor Green
Write-Host "  File ZIP: $($zipInfo.FullName)" -ForegroundColor Cyan
Write-Host ("  Dung luong: {0:N1} KB" -f ($zipInfo.Length / 1KB)) -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Green
