@echo off
setlocal
cd /d "%~dp0\.."

echo [coddur] GitHub guncel surum kontrol ediliyor...
git fetch origin main >nul 2>&1
if %errorlevel%==0 (
    git status --porcelain | findstr . >nul 2>&1
    if %errorlevel%==0 (
        git stash push -u -m "coddur-auto-stash" >nul 2>&1
    )
    git reset --hard origin/main >nul 2>&1
    echo [coddur] Guncel surum hazir:
    git log -1 --oneline
    uv sync --extra dev >nul 2>&1
) else (
    echo [coddur] Internet yok veya GitHub erisilemedi - yerel surumle devam ediliyor.
)

set CODDUR_HOST=0.0.0.0
set CODDUR_PORT=8420
set LMSTUDIO_URL=http://127.0.0.1:1234/v1
if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" (
    call "%USERPROFILE%\.lmstudio\bin\lms.exe" server start >nul 2>&1
)
uv run coddur
