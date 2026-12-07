@echo off
setlocal
cd /d "%~dp0\.."
set CODDUR_HOST=0.0.0.0
set CODDUR_PORT=8420
set LMSTUDIO_URL=http://127.0.0.1:1234/v1
uv run coddur
