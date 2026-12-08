#!/usr/bin/env bash
# Coddur — kapatmadan önce GitHub'daki en güncel sürümü C: kopyasına çeker, sonra sunucuyu durdurur.
set -uo pipefail

HOST="crawl@192.168.68.99"
REPO='C:\Projects\coddur'
SSH=(ssh -o ConnectTimeout=8 -o BatchMode=yes "$HOST")

say() { printf '%s\n' "$*"; }
finish() { printf '\nKapatmak için Enter...'; read -r _ || true; exit "${1:-0}"; }

say "=== Coddur (Windows 5060) sonlandırılıyor ==="

if ! "${SSH[@]}" "echo ok" >/dev/null 2>&1; then
  say "[HATA] Windows düğümüne erişilemedi: $HOST"
  finish 1
fi

say "[1/2] GitHub güncel sürüm kontrol ediliyor..."
if "${SSH[@]}" "cd /d $REPO && git fetch origin main" >/dev/null 2>&1; then
  "${SSH[@]}" "cd /d $REPO && git stash push -m coddur-auto-stash" >/dev/null 2>&1 || true
  "${SSH[@]}" "cd /d $REPO && git reset -q --hard origin/main" >/dev/null 2>&1
  say "      Sürüm: $("${SSH[@]}" "cd /d $REPO && git log -1 --oneline" 2>/dev/null | tr -d '\r')"
else
  say "      GitHub'a erişilemedi; yerel sürüm korunuyor."
fi

say "[2/2] Sunucu durduruluyor..."
"${SSH[@]}" "schtasks /End /TN CoddurServer" >/dev/null 2>&1 || true
"${SSH[@]}" "if exist $REPO\\scripts\\stop_windows.bat call $REPO\\scripts\\stop_windows.bat" >/dev/null 2>&1 || true
say "      Durduruldu."
finish 0
