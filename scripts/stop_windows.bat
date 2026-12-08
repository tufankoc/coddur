@echo off
setlocal EnableExtensions
chcp 65001 >nul
rem Uzak (SSH) durdurma icin: pause yok, LM Studio'ya dokunmaz.
schtasks /End /TN CoddurServer >nul 2>&1
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8420 ^| findstr LISTENING') do (
    taskkill /F /PID %%a >nul 2>&1
)
echo stopped
exit /b 0
