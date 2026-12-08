#!/usr/bin/env bash
# Coddur — Windows 5060 düğümünü GitHub'daki en güncel sürümle başlatır.
set -uo pipefail

HOST="crawl@192.168.68.99"
REPO='C:\Projects\coddur'
URL="http://192.168.68.99:8420"
SSH=(ssh -o ConnectTimeout=8 -o BatchMode=yes -o ServerAliveInterval=5 "$HOST")

say() { printf '%s\n' "$*"; }
finish() { printf '\nKapatmak için Enter...'; read -r _ || true; exit "${1:-0}"; }

say "=== Coddur (Windows 5060) başlatılıyor ==="

if ! "${SSH[@]}" "echo ok" >/dev/null 2>&1; then
  say "[HATA] Windows düğümüne erişilemedi: $HOST"
  say "       Windows açık ve aynı ağda mı?"
  finish 1
fi

say "[1/3] GitHub güncel sürüm kontrol ediliyor..."
if "${SSH[@]}" "cd /d $REPO && git fetch origin main" >/dev/null 2>&1; then
  "${SSH[@]}" "cd /d $REPO && git stash push -m coddur-auto-stash" >/dev/null 2>&1 || true
  "${SSH[@]}" "cd /d $REPO && git reset -q --hard origin/main" >/dev/null 2>&1
  "${SSH[@]}" "cd /d $REPO && uv sync --extra dev" >/dev/null 2>&1 || true
  say "      Sürüm: $("${SSH[@]}" "cd /d $REPO && git log -1 --oneline" 2>/dev/null | tr -d '\r')"
else
  say "      GitHub'a erişilemedi; yerel sürümle devam ediliyor."
fi

say "[2/3] Sunucu kontrol ediliyor..."
if curl -fsS --max-time 4 "$URL/api/health" >/dev/null 2>&1; then
  say "      Sunucu zaten çalışıyor."
else
  "${SSH[@]}" "schtasks /Run /TN CoddurServer" >/dev/null 2>&1 || true
  printf "      Açılıyor"
  ok=0
  for _ in $(seq 1 90); do
    if curl -fsS --max-time 2 "$URL/api/health" >/dev/null 2>&1; then ok=1; break; fi
    printf '.'; sleep 1
  done
  printf '\n'
  if [ "$ok" -ne 1 ]; then
    say "[HATA] Sunucu 90 saniyede açılmadı. Windows'ta CoddurServer görevini kontrol edin."
    finish 1
  fi
fi

say "[3/3] Arayüz açılıyor: $URL"
open "$URL"
finish 0
