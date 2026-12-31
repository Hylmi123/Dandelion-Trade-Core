#!/usr/bin/env sh
set -u

cd "$(dirname "$0")" || exit 1

pause_and_exit() {
  code="${1:-0}"
  printf "\nPress Return to close this window..."
  read -r _ || true
  exit "$code"
}

export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

if ! command -v uv >/dev/null 2>&1; then
  echo "[INFO] uv not found. Installing standalone uv..."
  if ! command -v curl >/dev/null 2>&1; then
    echo "[ERROR] curl is required to install uv automatically."
    pause_and_exit 1
  fi
  if ! curl -LsSf https://astral.sh/uv/install.sh | sh; then
    echo "[ERROR] Failed to install uv automatically. Install manually from https://docs.astral.sh/uv/"
    pause_and_exit 1
  fi
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
  if ! command -v uv >/dev/null 2>&1; then
    echo "[ERROR] uv was installed, but binary was not found in PATH."
    pause_and_exit 1
  fi
fi

echo "Ensuring portable Python 3.11 via uv..."
if ! uv python install 3.11; then
  echo "[ERROR] Failed to install portable Python 3.11 via uv."
  pause_and_exit 1
fi

echo "Syncing locked runtime dependencies..."
if ! uv sync --locked --no-dev --python 3.11; then
  echo "[ERROR] Failed to sync uv.lock."
  pause_and_exit 1
fi

echo "Starting Dandelion Local Web UI on http://127.0.0.1:8765 ..."
if ! uv run --no-sync --python 3.11 python -m src.web.launcher; then
  echo "[ERROR] Dandelion Local Web UI exited with an error."
  pause_and_exit 1
fi

pause_and_exit 0