#!/usr/bin/env bash
# ==============================================================================
# NOVA (Neural Open Virtual Assistant) — Phase 2 Linux/WSL Setup Script
# Configured for: CPU-only laptop. qwen2.5:7b needs ~6GB free RAM; set OLLAMA_MODEL=qwen2.5:3b if you have less.
# Brain Model: qwen2.5:7b | Vision Fallback: moondream | Memory: nomic-embed-text
# ==============================================================================
set -e

echo "[1/5] Installing free Linux system dependencies..."
sudo apt update
sudo apt install -y python3-venv python3-pip curl git zstd xdotool xclip sqlite3

echo "[2/5] Checking Ollama local AI engine..."
if ! command -v ollama &> /dev/null; then
  curl -fsSL https://ollama.com/install.sh | sh
else
  echo "Ollama already installed: $(ollama --version)"
fi

# Start Ollama in the background if the local API is not responding (helpful on WSL)
if ! curl -s http://localhost:11434 > /dev/null 2>&1; then
  echo "Starting Ollama background server..."
  nohup ollama serve > /tmp/ollama.log 2>&1 &
  sleep 3
fi

echo "[3/5] Pulling free local models (CPU)..."
export OLLAMA_MAX_LOADED_MODELS=1
ollama pull "${OLLAMA_MODEL:-qwen2.5:7b}"
ollama pull nomic-embed-text
ollama pull moondream

echo "[4/5] Creating isolated Python virtual environment (.venv)..."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

echo "[5/5] Installing Playwright Chromium & system libraries..."
playwright install chromium
sudo .venv/bin/playwright install-deps chromium || true

echo ""
echo "NOVA Phase 2 is ready! Launch with:"
echo "  source .venv/bin/activate && python3 nova_agent.py"

