#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export CODDUR_HOST="${CODDUR_HOST:-0.0.0.0}"
export CODDUR_PORT="${CODDUR_PORT:-8420}"
export LMSTUDIO_URL="${LMSTUDIO_URL:-http://192.168.68.99:1234/v1}"
exec uv run coddur
