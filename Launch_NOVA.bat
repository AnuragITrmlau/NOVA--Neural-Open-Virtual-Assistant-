@echo off
title NOVA - Neural Open Virtual Assistant
echo ====================================================
echo   NOVA - Neural Open Virtual Assistant (Phase 6)
echo   Starting WSL2 Brain, Memory, Voice and Desktop HUD
echo ====================================================
wsl.exe -d Ubuntu bash -c "sed -i 's/\r$//' /mnt/c/PROJECTS/NOVA/nova-prototype/start_nova.sh && chmod +x /mnt/c/PROJECTS/NOVA/nova-prototype/start_nova.sh && /mnt/c/PROJECTS/NOVA/nova-prototype/start_nova.sh"
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] NOVA stopped unexpectedly. Check logs above.
    pause
)
