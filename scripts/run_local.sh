#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"

# Prefer project data dir; fall back to /tmp if not writable
DEFAULT_DATA="$ROOT/data"
if ! mkdir -p "$DEFAULT_DATA/storage" 2>/dev/null; then
  DEFAULT_DATA="/tmp/inrealm2-data"
  mkdir -p "$DEFAULT_DATA/storage"
fi
export INREALM_DATA_DIR="${INREALM_DATA_DIR:-$DEFAULT_DATA}"
export INREALM_OWNER_API_KEY="${INREALM_OWNER_API_KEY:-dev-owner-key-change-me}"
export INREALM_PUBLIC_BASE_URL="${INREALM_PUBLIC_BASE_URL:-http://127.0.0.1:8000}"
export INREALM_VIEWER_BASE_URL="${INREALM_VIEWER_BASE_URL:-http://127.0.0.1:3000}"
export INREALM_CORS_ORIGINS="${INREALM_CORS_ORIGINS:-http://127.0.0.1:3000,http://localhost:3000}"

if [[ ! -d "$ROOT/.venv" ]]; then
  python3 -m venv "$ROOT/.venv"
  # shellcheck disable=SC1091
  source "$ROOT/.venv/bin/activate"
  pip install -U pip
  pip install -r "$ROOT/backend/requirements.txt"
else
  # shellcheck disable=SC1091
  source "$ROOT/.venv/bin/activate"
fi

echo "Starting InRealm2 Cloud API on http://127.0.0.1:8000"
echo "API docs:   http://127.0.0.1:8000/docs"
echo "Viewer URL: $INREALM_VIEWER_BASE_URL"
echo "Data dir:   $INREALM_DATA_DIR"
echo "Owner key:  $INREALM_OWNER_API_KEY"
exec uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --reload
