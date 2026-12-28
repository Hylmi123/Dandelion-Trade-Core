@echo off
setlocal
title Dandelion Trade Core — Local Web UI

where uv >nul 2>&1
if errorlevel 1 (
    echo [ERROR] uv is not installed. Install from https://docs.astral.sh/uv/
    pause
    exit /b 1
)

echo Syncing locked dependencies...
uv sync --locked --extra dev
if errorlevel 1 (
    echo [ERROR] Failed to sync uv.lock.
    pause
    exit /b 1
)

echo Starting Dandelion Local Web UI on http://127.0.0.1:8765 ...
uv run python -m src.web.launcher
pause