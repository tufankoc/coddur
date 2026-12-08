@echo off
chcp 65001 >nul
title Coddur - 5060 Tam Durdur ^& VRAM Bosalt

echo ==================================================
echo   CODDUR DURDURULUYOR ^& 5060 VRAM BOSALTILIYOR
echo ==================================================

echo [1/5] GitHub guncel surum kontrol ediliyor...
call "%~dp0update_windows.bat"

echo [2/5] Coddur sunucusu (port 8420) kapatiliyor...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8420 ^| findstr LISTENING') do (
    taskkill /F /PID %%a >nul 2>&1
    echo       Durduruldu (PID: %%a)
)

echo [3/5] Calisan Aider ve gorsel uretici (sd-cli) surecleri kapatiliyor...
taskkill /F /IM aider.exe >nul 2>&1
taskkill /F /IM sd-cli.exe >nul 2>&1
taskkill /F /IM sd.exe >nul 2>&1

echo [4/5] LM Studio modelleri VRAM'den bosaltiliyor ve sunucu durduruluyor...
if exist "%USERPROFILE%\.lmstudio\bin\lms.exe" (
    call "%USERPROFILE%\.lmstudio\bin\lms.exe" unload --all >nul 2>&1
    call "%USERPROFILE%\.lmstudio\bin\lms.exe" server stop >nul 2>&1
)

echo [5/5] Guncel RTX 5060 GPU / VRAM durumu:
nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu --format=csv,noheader

echo.
echo ==================================================
echo   TAMAMLANDI - PC oyun ve diger projeler icin hazir!
echo ==================================================
pause
