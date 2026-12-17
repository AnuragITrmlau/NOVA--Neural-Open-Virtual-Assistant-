@echo off
title NOVA - Neural Open Virtual Assistant (Native Windows 11)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_nova.ps1"
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] NOVA exited with code %ERRORLEVEL%.
    pause
)
