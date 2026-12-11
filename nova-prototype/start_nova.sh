#!/usr/bin/env bash
set -e

cd /mnt/c/PROJECTS/NOVA/nova-prototype

if ! pgrep -x "ollama" >/dev/null 2>&1; then
    echo "[NOVA] Starting Ollama daemon..."
    nohup ollama serve >/tmp/ollama.log 2>&1 &
    sleep 2
fi

pkill -9 -f nova_hud.py >/dev/null 2>&1 || true
sleep 0.5

source .venv/bin/activate
echo "[NOVA] Launching Neural Open Virtual Assistant..."
python3 nova_hud.py