@echo off
chcp 65001 >nul
title Coddur - 5060 Otonom Komuta Merkezi
cd /d C:\Projects\coddur

echo ==================================================
echo   CODDUR - Windows 5060 PC Baslatiliyor
echo ==================================================

for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8420 ^| findstr LISTENING') do (
    echo [1/4] Eski Coddur sureci kapatiliyor (PID: %%a)...
    taskkill /F /PID %%a >nul 2>&1
)

echo [2/4] GitHub guncel surum kontrol ediliyor...
git fetch origin main >nul 2>&1
if %errorlevel%==0 (
    git status --porcelain | findstr . >nul 2>&1
    if %errorlevel%==0 (
        git stash push -u -m "coddur-auto-stash" >nul 2>&1
    )
    git reset --hard origin/main >nul 2>&1
    for /f "delims=" %%i in ('git log -1 --oneline') do echo       Guncel surum: %%i
    uv sync --extra dev >nul 2>&1
) else (
    echo       Internet yok veya GitHub erisilemedi - yerel surumle devam ediliyor.
)

echo [3/4] LM Studio sunucusu kontrol ediliyor...
if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" (
    call "%USERPROFILE%\.lmstudio\bin\lms.exe" server start >nul 2>&1
)

echo [4/4] Coddur sunucusu aciliyor: http://192.168.68.99:8420
set CODDUR_HOST=0.0.0.0
set CODDUR_PORT=8420
set LMSTUDIO_URL=http://127.0.0.1:1234/v1
uv run coddur
pause
