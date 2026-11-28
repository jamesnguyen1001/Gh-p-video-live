@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Dang cap nhat yt-dlp len ban moi nhat va kiem tra moi truong...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1" -ForceUpdate
echo.
pause
