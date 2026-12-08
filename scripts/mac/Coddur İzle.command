#!/usr/bin/env bash
# Coddur — Windows 5060 sunucusunun canlı logunu gösterir.
set -uo pipefail

HOST="crawl@192.168.68.99"
URL="http://192.168.68.99:8420"

open "$URL"
echo "=== Coddur canlı log (Windows 5060) — çıkmak için Ctrl+C ==="
ssh -o ConnectTimeout=8 -o BatchMode=yes "$HOST" "powershell -NoProfile -Command \"Get-Content C:\\Projects\\coddur\\data\\coddur.log -Wait -Tail 60\""
