@echo off
title PhantomCue - Stealth AI Interview Copilot
echo ===================================================
echo     PhantomCue - 100%% Stealth AI Copilot
echo ===================================================
echo.

cd /d "%~dp0"

echo [1/3] Force killing any stale Python or port 8000 processes...
powershell -Command "Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
powershell -Command "Get-Process python -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue"

echo.
echo [2/3] Checking Node modules...
if not exist "node_modules\" (
    echo Installing npm dependencies...
    call npm install
)

echo.
echo [3/3] Launching PhantomCue...
call npm start

pause
