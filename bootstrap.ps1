param(
    [string]$TargetScript = "",
    [switch]$ForceUpdate
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
try { [Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12 } catch {}

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $AppDir

$VenvDir = Join-Path $AppDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$VenvPythonW = Join-Path $VenvDir "Scripts\pythonw.exe"
$LocalBin = Join-Path $AppDir "bin"
$UserDenoBin = Join-Path $env:USERPROFILE ".deno\bin"
$ReqFile = Join-Path $AppDir "requirements.txt"

function Write-Step([string]$msg) {
    Write-Host "`n============================================================" -ForegroundColor Cyan
    Write-Host "  $msg" -ForegroundColor Cyan
    Write-Host "============================================================" -ForegroundColor Cyan
}

function Refresh-EnvPath {
    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $combined = @($LocalBin, $UserDenoBin, $userPath, $machinePath) | Where-Object { $_ -and $_.Trim() -ne "" }
    $env:Path = ($combined -join ";")
}

function Invoke-NativeQuiet([string]$Exe, [string[]]$ArgsList) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Exe @ArgsList 2>$null | Out-Null
        return $LASTEXITCODE
    } catch {
        return 1
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Test-ValidPython([string]$exePath) {
    if (-not $exePath -or -not (Test-Path -LiteralPath $exePath)) { return $false }
    # Bo qua Microsoft Store stub gia
    if ($exePath -match "WindowsApps\\python") { return $false }
    return ((Invoke-NativeQuiet $exePath @("-c", "import sys, venv, tkinter; assert sys.version_info >= (3, 9)")) -eq 0)
}

function Find-SystemPython {
    # 1. Thu tim tu PATH
    foreach ($cmdName in @("python", "python3")) {
        $found = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($found -and (Test-ValidPython $found.Source)) {
            return $found.Source
        }
    }
    # 2. Thu py launcher
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $exe = (& py -3 -c "import sys; print(sys.executable)" 2>$null)
            if ($exe) {
                $exe = $exe.Trim()
                if (Test-ValidPython $exe) { return $exe }
            }
        } catch {}
    }
    # 3. Quet cac thu muc cai Python pho bien tren Windows
    $candidates = @()
    $localPyRoot = Join-Path $env:LOCALAPPDATA "Programs\Python"
    if (Test-Path $localPyRoot) {
        $candidates += Get-ChildItem $localPyRoot -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending |
            ForEach-Object { Join-Path $_.FullName "python.exe" }
    }
    foreach ($pf in @("C:\Program Files", "C:\")) {
        if (Test-Path $pf) {
            $candidates += Get-ChildItem $pf -Directory -Filter "Python3*" -ErrorAction SilentlyContinue |
                Sort-Object Name -Descending |
                ForEach-Object { Join-Path $_.FullName "python.exe" }
        }
    }
    foreach ($cand in $candidates) {
        if (Test-ValidPython $cand) {
            return $cand
        }
    }
    return $null
}

function Install-PythonAuto {
    Write-Step "[1/4] May chua co Python 3 (hoac thieu Tkinter) -> Dang tu dong cai Python 3.12..."
    $tempInstaller = Join-Path $env:TEMP "python-3.12.8-amd64.exe"
    $pyUrl = "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe"

    $installed = $false
    try {
        Write-Host "Dang tai bo cai Python 3.12.8 chinh thuc tu python.org (~25 MB)..." -ForegroundColor Yellow
        Invoke-WebRequest -Uri $pyUrl -OutFile $tempInstaller -UseBasicParsing
        Write-Host "Dang cai dat tu dong Python 3.12.8 (bao gom pip + tkinter, khong can quyen Admin)..." -ForegroundColor Yellow
        $proc = Start-Process -FilePath $tempInstaller -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0 Include_tcltk=1 Include_pip=1" -Wait -PassThru
        if ($proc.ExitCode -eq 0) {
            $installed = $true
        } else {
            Write-Host "Bo cai Python tra ve ma: $($proc.ExitCode). Thu cai qua winget..." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "Khong tai duoc tu python.org: $($_.Exception.Message). Thu cai qua winget..." -ForegroundColor Yellow
    } finally {
        if (Test-Path $tempInstaller) { Remove-Item $tempInstaller -Force -ErrorAction SilentlyContinue }
    }

    if (-not $installed) {
        $winget = Get-Command "winget" -ErrorAction SilentlyContinue
        if ($winget) {
            & winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements --silent
        }
    }

    Refresh-EnvPath
    $py = Find-SystemPython
    if (-not $py) {
        throw "Khong the tu dong cai Python 3. Vui long tai Python 3.12 tai https://www.python.org/downloads/ (nho tich 'Add python.exe to PATH') roi chay lai."
    }
    Write-Host "Da cai xong Python: $py" -ForegroundColor Green
    return $py
}

function Has-Command([string]$name) {
    foreach ($dir in @($LocalBin, $UserDenoBin)) {
        if ($dir -and (Test-Path (Join-Path $dir "$name.exe"))) {
            return $true
        }
    }
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    return ($null -ne $cmd)
}

function Install-FFmpegAuto {
    Write-Step "[3/4] May chua co du FFmpeg & FFprobe -> Dang tu dong tai ban Portable vao thu muc bin\..."
    New-Item -ItemType Directory -Force -Path $LocalBin | Out-Null

    $zipPath = Join-Path $env:TEMP "ffmpeg-release-essentials.zip"
    $extractDir = Join-Path $env:TEMP ("ffmpeg_extract_" + [int][double]::Parse((Get-Date -UFormat %s)))
    $ffUrl = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

    try {
        Write-Host "Dang tai FFmpeg Essentials tu gyan.dev (~85 MB, vui long cho 1 phut)..." -ForegroundColor Yellow
        Invoke-WebRequest -Uri $ffUrl -OutFile $zipPath -UseBasicParsing
        Write-Host "Dang giai nen ffmpeg.exe va ffprobe.exe vao bin\..." -ForegroundColor Yellow
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force

        $ffExe = Get-ChildItem -Path $extractDir -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
        $fpExe = Get-ChildItem -Path $extractDir -Recurse -Filter "ffprobe.exe" | Select-Object -First 1

        if ($ffExe) { Copy-Item $ffExe.FullName (Join-Path $LocalBin "ffmpeg.exe") -Force }
        if ($fpExe) { Copy-Item $fpExe.FullName (Join-Path $LocalBin "ffprobe.exe") -Force }
    } catch {
        Write-Host "Loi tai FFmpeg tu gyan.dev: $($_.Exception.Message). Thu cai qua winget..." -ForegroundColor Yellow
        $winget = Get-Command "winget" -ErrorAction SilentlyContinue
        if ($winget) {
            & winget install -e --id Gyan.FFmpeg.Essentials --accept-package-agreements --accept-source-agreements --silent
            Refresh-EnvPath
        }
    } finally {
        if (Test-Path $zipPath) { Remove-Item $zipPath -Force -ErrorAction SilentlyContinue }
        if (Test-Path $extractDir) { Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue }
    }

    Refresh-EnvPath
    if (-not ((Has-Command "ffmpeg") -and (Has-Command "ffprobe"))) {
        throw "Khong the tu dong cai FFmpeg/FFprobe. Vui long tai FFmpeg tai https://www.gyan.dev/ffmpeg/builds/ va chep ffmpeg.exe + ffprobe.exe vao thu muc bin\."
    }
    Write-Host "Da cai xong FFmpeg & FFprobe thanh cong!" -ForegroundColor Green
}

function Install-DenoAuto {
    Write-Step "[4/4] May chua co Deno (bat buoc de yt-dlp giai ma video YouTube) -> Dang tu dong tai ban Portable vao bin\..."
    New-Item -ItemType Directory -Force -Path $LocalBin | Out-Null

    $zipPath = Join-Path $env:TEMP "deno-windows-x64.zip"
    $extractDir = Join-Path $env:TEMP ("deno_extract_" + [int][double]::Parse((Get-Date -UFormat %s)))
    $denoUrl = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"

    try {
        Write-Host "Dang tai Deno Portable tu GitHub (~45 MB)..." -ForegroundColor Yellow
        Invoke-WebRequest -Uri $denoUrl -OutFile $zipPath -UseBasicParsing
        Write-Host "Dang giai nen deno.exe vao bin\..." -ForegroundColor Yellow
        Expand-Archive -Path $zipPath -DestinationPath $extractDir -Force

        $denoExe = Get-ChildItem -Path $extractDir -Recurse -Filter "deno.exe" | Select-Object -First 1
        if ($denoExe) { Copy-Item $denoExe.FullName (Join-Path $LocalBin "deno.exe") -Force }
    } catch {
        Write-Host "Loi tai Deno tu GitHub: $($_.Exception.Message). Thu cai qua winget..." -ForegroundColor Yellow
        $winget = Get-Command "winget" -ErrorAction SilentlyContinue
        if ($winget) {
            & winget install -e --id DenoLand.Deno --accept-package-agreements --accept-source-agreements --silent
            Refresh-EnvPath
        }
    } finally {
        if (Test-Path $zipPath) { Remove-Item $zipPath -Force -ErrorAction SilentlyContinue }
        if (Test-Path $extractDir) { Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue }
    }

    Refresh-EnvPath
    if (-not (Has-Command "deno")) {
        throw "Khong the tu dong cai Deno. Vui long tai deno-x86_64-pc-windows-msvc.zip tai https://github.com/denoland/deno/releases va chep deno.exe vao thu muc bin\."
    }
    Write-Host "Da cai xong Deno thanh cong!" -ForegroundColor Green
}

function Update-LauncherShortcut {
    try {
        $vbsPath = Join-Path $AppDir "Mo_Tool.vbs"
        $lnkPath = Join-Path $AppDir "Mo_Tool.lnk"
        if (-not (Test-Path $vbsPath)) { return }
        $wsh = New-Object -ComObject WScript.Shell
        $sc = $wsh.CreateShortcut($lnkPath)
        $sc.TargetPath = Join-Path $env:SystemRoot "System32\wscript.exe"
        $sc.Arguments = "`"$vbsPath`""
        $sc.WorkingDirectory = $AppDir
        $sc.WindowStyle = 7
        $sc.IconLocation = "$env:SystemRoot\System32\shell32.dll,137"
        $sc.Description = "Mo YouTube Channel Shorts Compiler (an CMD)"
        $sc.Save()
    } catch {}
}

try {
    Refresh-EnvPath

    # --- BUOC 1: KIEM TRA PYTHON ---
    $sysPy = Find-SystemPython
    if (-not $sysPy) {
        $sysPy = Install-PythonAuto
    } else {
        Write-Host "[OK] Tim thay Python: $sysPy" -ForegroundColor Green
    }

    # --- BUOC 2: TAO .VENV & CAI THU VIEN ---
    $needVenv = $false
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        $needVenv = $true
    } else {
        if ((Invoke-NativeQuiet $VenvPython @("-c", "import sys, tkinter")) -ne 0) {
            $needVenv = $true
        }
    }

    if ($needVenv) {
        Write-Step "[2/4] Dang khoi tao moi truong ao (.venv)..."
        if (Test-Path -LiteralPath $VenvDir) {
            Remove-Item -LiteralPath $VenvDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        & $sysPy -m venv $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
            throw "Tao moi truong ao .venv that bai."
        }
    }

    $needDeps = $ForceUpdate.IsPresent
    if (-not $needDeps) {
        if ((Invoke-NativeQuiet $VenvPython @("-c", "import yt_dlp")) -ne 0) {
            $needDeps = $true
        }
    }

    if ($needDeps) {
        Write-Step "[2/4] Dang cai dat / cap nhat thu vien (yt-dlp)..."
        & $VenvPython -m pip install --upgrade pip
        if (Test-Path $ReqFile) {
            & $VenvPython -m pip install --upgrade -r $ReqFile
        } else {
            & $VenvPython -m pip install --upgrade "yt-dlp"
        }
        if ($LASTEXITCODE -ne 0) {
            throw "Cai dat thu vien Python that bai. Vui long kiem tra ket noi mang."
        }
        Write-Host "[OK] Da cai dat day du thu vien Python!" -ForegroundColor Green
    } else {
        Write-Host "[OK] Thu vien Python (yt-dlp) da san sang." -ForegroundColor Green
    }

    # --- BUOC 3: KIEM TRA FFMPEG & FFPROBE ---
    if (-not ((Has-Command "ffmpeg") -and (Has-Command "ffprobe"))) {
        Install-FFmpegAuto
    } else {
        Write-Host "[OK] FFmpeg & FFprobe da san sang." -ForegroundColor Green
    }

    # --- BUOC 4: KIEM TRA DENO (JS CHALLENGE SOLVER CHO YOUTUBE) ---
    if (-not (Has-Command "deno")) {
        Install-DenoAuto
    } else {
        Write-Host "[OK] Deno JS runtime da san sang." -ForegroundColor Green
    }

    Update-LauncherShortcut

    # --- BUOC 5: MO TOOL ---
    if ($TargetScript -and (Test-Path (Join-Path $AppDir $TargetScript))) {
        Write-Host "`nMoi truong da day du! Dang mo $TargetScript..." -ForegroundColor Green
        $launcher = if (Test-Path $VenvPythonW) { $VenvPythonW } else { $VenvPython }
        Start-Process -FilePath $launcher -ArgumentList "`"$TargetScript`"" -WorkingDirectory $AppDir
    } else {
        Write-Host "`n[HOAN TAT] Moi truong da duoc cai dat day du! Ban co the mo Mo_Tool.lnk hoac Mo_Tool.vbs." -ForegroundColor Green
    }
} catch {
    Write-Host "`n[LOI CAI DAT MOI TRUONG]" -ForegroundColor Red
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host ""
    Read-Host "Nhan Enter de dong cua so nay"
    exit 1
}
