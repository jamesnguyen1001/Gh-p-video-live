@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "LOCAL_BIN=%~dp0bin"
set "USER_DENO=%USERPROFILE%\.deno\bin"
if exist "%LOCAL_BIN%" set "PATH=%LOCAL_BIN%;%PATH%"
if exist "%USER_DENO%" set "PATH=%USER_DENO%;%PATH%"

rem Kiem tra cuc nhanh: neu da du .venv + yt_dlp + ffmpeg + ffprobe + deno thi mo thang pythonw va dong ngay
if exist ".venv\Scripts\pythonw.exe" (
    if exist ".venv\Lib\site-packages\yt_dlp" (
        where ffmpeg >nul 2>&1
        if not errorlevel 1 (
            where ffprobe >nul 2>&1
            if not errorlevel 1 (
                where deno >nul 2>&1
                if not errorlevel 1 (
                    start "" ".venv\Scripts\pythonw.exe" "app.py"
                    exit /b 0
                )
            )
        )
    )
)

rem Neu thieu bat ky thanh phan nao (Python, .venv, thu vien, FFmpeg/FFprobe, Deno) -> tu dong cai dat day du roi mo tool
echo Dang kiem tra va tu dong cai dat moi truong con thieu...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1" -TargetScript "app.py"
