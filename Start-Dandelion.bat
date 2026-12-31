@echo off
setlocal
cd /d "%~dp0"
title Dandelion Trade Core — Local Web UI

set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"

where uv >nul 2>&1
if errorlevel 1 (
    echo [INFO] uv not found. Installing standalone uv...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    if errorlevel 1 (
        echo [ERROR] Failed to install uv automatically. Install manually from https://docs.astral.sh/uv/
        pause
        exit /b 1
    )
    set "PATH=%USERPROFILE%\.local\bin;%USERPROFILE%\.cargo\bin;%PATH%"
    where uv >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] uv was installed, but uv.exe was not found in PATH.
        pause
        exit /b 1
    )
)

echo Ensuring portable Python 3.11 via uv...
uv python install 3.11
if errorlevel 1 (
    echo [ERROR] Failed to install portable Python 3.11 via uv.
    pause
    exit /b 1
)

echo Syncing locked runtime dependencies...
uv sync --locked --no-dev --python 3.11
if errorlevel 1 (
    echo [ERROR] Failed to sync uv.lock.
    pause
    exit /b 1
)

echo Starting Dandelion Local Web UI on http://127.0.0.1:8765 ...
uv run --no-sync --python 3.11 python -m src.web.launcher
if errorlevel 1 (
    echo [ERROR] Dandelion Local Web UI exited with an error.
)
pause