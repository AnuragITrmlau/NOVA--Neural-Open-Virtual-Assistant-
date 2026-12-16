@echo off
title NOVA - Neural Open Virtual Assistant (Phase 11)
echo ========================================================
echo   NOVA - Neural Open Virtual Assistant
echo   Starting Global Hotkey (Ctrl+Shift+Space) + WSL2 Brain
echo ========================================================
start "" /min powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "C:\PROJECTS\NOVA\nova_hotkey.ps1"
wsl.exe -d Ubuntu -e bash -lc "/mnt/c/PROJECTS/NOVA/nova-prototype/start_nova.sh"
pause
