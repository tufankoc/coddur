@echo off
setlocal EnableExtensions
chcp 65001 >nul
title Coddur - 5060 Otonom Komuta Merkezi

rem --- Repo kokunu bul: bu dosya scripts\ icinde, bir ust klasor repo ---
set "REPO=%~dp0.."
if not exist "%REPO%\pyproject.toml" if exist "C:\Projects\coddur\pyproject.toml" set "REPO=C:\Projects\coddur"
if not exist "%REPO%\pyproject.toml" if exist "%USERPROFILE%\Projects\coddur\pyproject.toml" set "REPO=%USERPROFILE%\Projects\coddur"
if not exist "%REPO%\pyproject.toml" (
    echo [HATA] Coddur klasoru bulunamadi.
    echo        Bu dosyayi coddur\scripts klasorunde calistirin veya repoyu C:\Projects\coddur altina koyun.
    pause
    exit /b 1
)
cd /d "%REPO%"
echo ==================================================
echo   CODDUR - Windows 5060 PC Baslatiliyor
echo ==================================================
echo Repo: %CD%

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

rem --- Calistirma komutunu sec (uv yoksa .venv'e dus) ---
set "RUN_CMD="
where uv >nul 2>&1
if not errorlevel 1 (
    set "RUN_CMD=uv run coddur"
) else (
    if exist ".venv\Scripts\python.exe" (
        set "RUN_CMD=.venv\Scripts\python.exe -m coddur"
    ) else (
        echo [HATA] `uv` bulunamadi ve .venv yok.
        echo        Once su komutu calistirin:  winget install astral-sh.uv
        echo        Sonra bu pencerede:        uv sync --extra dev
        pause
        exit /b 1
    )
)

echo [1/4] Port 8420 kullanan eski Coddur sureci kapatiliyor...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8420 ^| findstr LISTENING') do (
    taskkill /F /PID %%a >nul 2>&1
)

echo [2/4] GitHub guncel surum kontrol ediliyor...
where git >nul 2>&1
if not errorlevel 1 (
    git fetch origin main >nul 2>&1
    if not errorlevel 1 (
        git status --porcelain | findstr . >nul 2>&1
        if not errorlevel 1 git stash push -u -m "coddur-auto-stash" >nul 2>&1
        git reset --hard origin/main >nul 2>&1
        for /f "delims=" %%i in ('git log -1 --oneline') do echo       Guncel surum: %%i
        where uv >nul 2>&1
        if not errorlevel 1 uv sync --extra dev >nul 2>&1
    ) else (
        echo       Internet yok veya GitHub erisilemedi - yerel surumle devam ediliyor.
    )
) else (
    echo       git bulunamadi - surum guncellemesi atlandi.
)

echo [3/4] LM Studio sunucusu kontrol ediliyor...
if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" (
    call "%USERPROFILE%\.lmstudio\bin\lms.exe" server start >nul 2>&1
)

echo [4/4] Coddur sunucusu aciliyor: http://127.0.0.1:8420
set "CODDUR_HOST=0.0.0.0"
set "CODDUR_PORT=8420"
set "LMSTUDIO_URL=http://127.0.0.1:1234/v1"

rem Sunucu ayaga kalkarken tarayiciyi 6 saniye sonra ac
start "" /b cmd /c "timeout /t 6 /nobreak >nul & start http://127.0.0.1:8420"

%RUN_CMD%

echo.
echo [coddur] Sunucu kapandi. Hata mesaji varsa yukarida gorunur.
pause
