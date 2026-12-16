#!/usr/bin/env bash
set -e

cd /mnt/c/PROJECTS/NOVA/nova-prototype

export OLLAMA_MAX_LOADED_MODELS=1
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_KEEP_ALIVE=5m

if ! curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    if ! pgrep -x "ollama" >/dev/null 2>&1; then
        echo "[NOVA] Starting Ollama daemon (MAX_LOADED_MODELS=1, NUM_PARALLEL=1, KEEP_ALIVE=5m)..."
        nohup ollama serve >/tmp/ollama.log 2>&1 &
    else
        echo "[NOVA] Waiting for existing Ollama daemon to respond..."
    fi
fi

OLLAMA_READY=0
for _ in $(seq 1 30); do
    if curl -sf http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
        OLLAMA_READY=1
        break
    fi
    sleep 0.5
done

if [ "$OLLAMA_READY" -ne 1 ]; then
    echo "[NOVA] ERROR: Ollama API did not become ready at http://127.0.0.1:11434/api/tags." >&2
    exit 1
fi

if pgrep -f "nova_hud.py" >/dev/null 2>&1; then
    echo "[NOVA] Stopping existing nova_hud.py gracefully (SIGTERM)..."
    pkill -TERM -f "nova_hud.py" >/dev/null 2>&1 || true
    for _ in 1 2 3 4; do
        if ! pgrep -f "nova_hud.py" >/dev/null 2>&1; then
            break
        fi
        sleep 0.5
    done
    if pgrep -f "nova_hud.py" >/dev/null 2>&1; then
        echo "[NOVA] Force-stopping unresponsive nova_hud.py (SIGKILL)..."
        pkill -KILL -f "nova_hud.py" >/dev/null 2>&1 || true
        sleep 0.3
    fi
fi

source .venv/bin/activate
echo "[NOVA] Launching Neural Open Virtual Assistant..."
exec python3 nova_hud.py
