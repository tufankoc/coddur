@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0\.."

set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

where uv >nul 2>&1
if errorlevel 1 (
    if exist ".venv\Scripts\python.exe" (
        set "RUN_CMD=.venv\Scripts\python.exe -m coddur"
    ) else (
        echo [HATA] `uv` bulunamadi. Once: winget install astral-sh.uv
        pause
        exit /b 1
    )
) else (
    set "RUN_CMD=uv run coddur"
)

echo [coddur] GitHub guncel surum kontrol ediliyor...
where git >nul 2>&1
if not errorlevel 1 (
    git fetch origin main >nul 2>&1
    if not errorlevel 1 (
        git status --porcelain -uno | findstr . >nul 2>&1
        if not errorlevel 1 git stash push -m "coddur-auto-stash" >nul 2>&1
        git reset --hard origin/main >nul 2>&1
        echo [coddur] Guncel surum hazir:
        git log -1 --oneline
        where uv >nul 2>&1
        if not errorlevel 1 uv sync --extra dev >nul 2>&1
    ) else (
        echo [coddur] Internet yok veya GitHub erisilemedi - yerel surumle devam ediliyor.
    )
)

set "CODDUR_HOST=0.0.0.0"
set "CODDUR_PORT=8420"
set "LMSTUDIO_URL=http://127.0.0.1:1234/v1"
if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" (
    call "%USERPROFILE%\.lmstudio\bin\lms.exe" server start >nul 2>&1
)

if not exist "data" mkdir "data"
%RUN_CMD% >> "data\coddur.log" 2>&1
