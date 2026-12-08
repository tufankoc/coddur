#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

echo "[coddur] GitHub güncel sürüm kontrol ediliyor..."
if git fetch origin main >/dev/null 2>&1; then
  if [ -n "$(git status --porcelain -uno)" ]; then
    git stash push -m "coddur-auto-stash-$(date +%Y%m%d-%H%M%S)" >/dev/null 2>&1 || true
  fi
  git reset --hard origin/main >/dev/null 2>&1
  echo "[coddur] Güncel sürüm hazır: $(git log -1 --oneline)"
  uv sync --extra dev >/dev/null 2>&1 || true
else
  echo "[coddur] İnternet yok veya GitHub erişilemedi — yerel sürümle devam ediliyor."
fi

export CODDUR_HOST="${CODDUR_HOST:-0.0.0.0}"
export CODDUR_PORT="${CODDUR_PORT:-8420}"
export LMSTUDIO_URL="${LMSTUDIO_URL:-http://192.168.68.99:1234/v1}"
exec uv run coddur
