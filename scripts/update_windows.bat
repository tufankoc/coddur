@echo off
setlocal EnableExtensions
chcp 65001 >nul
rem Tek kanonik guncelleme: C:\Projects\coddur her zaman GitHub main ile ayni olsun.
cd /d "%~dp0\.."

where git >nul 2>&1
if errorlevel 1 (
    echo [UYARI] git bulunamadi; guncelleme atlandi.
    exit /b 0
)

git fetch origin main >nul 2>&1
if errorlevel 1 (
    echo [UYARI] GitHub'a erisilemedi; yerel surum kullanilacak.
    git log -1 --oneline
    exit /b 0
)

rem Yerel degisiklik varsa kaybetmeden sakla, sonra tam olarak origin/main'e cek.
git status --porcelain -uno | findstr . >nul 2>&1
if not errorlevel 1 git stash push -m "coddur-auto-stash" >nul 2>&1
git reset -q --hard origin/main >nul 2>&1

where uv >nul 2>&1
if not errorlevel 1 uv sync --extra dev >nul 2>&1

git log -1 --oneline
exit /b 0
