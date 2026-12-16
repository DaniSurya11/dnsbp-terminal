@echo off
title DNSBP Terminal V4.3.4 — Pure Mid-Cap Solana Swing
cd /d "%~dp0"
python --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3 tidak ditemukan di PATH!
    pause
    exit /b 1
)
echo Memulai DNSBP Terminal V4.3.4 (Pure Mid-Cap) di http://127.0.0.1:8787 ...
python server.py --host 127.0.0.1 --port 8787 %*
pause
