@echo off
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-local.ps1"
set "PROJECT_START_EXIT=%ERRORLEVEL%"
if not "%PROJECT_START_EXIT%"=="0" pause
exit /b %PROJECT_START_EXIT%
