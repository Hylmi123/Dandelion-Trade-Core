#!/usr/bin/env sh
set -eu

cd "$(dirname "$0")"

if ! command -v uv >/dev/null 2>&1; then
  echo "[ERROR] uv is not installed. Install from https://docs.astral.sh/uv/"
  read -r _
  exit 1
fi

echo "Syncing locked dependencies..."
uv sync --locked --extra dev

echo "Starting Dandelion Local Web UI on http://127.0.0.1:8765 ..."
uv run python -m src.web.launcher
