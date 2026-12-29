# NOVA — Neural Open Virtual Assistant

Offline-first local AI assistant built on WSL2 (Ubuntu) + Native Windows Bridge.

## Features
- **Hybrid Brain:** Gemini REST when `GEMINI_API_KEY` is set, with automatic fallback to local Ollama (`qwen2.5:7b`, change with `OLLAMA_MODEL`). Copy `.env.example` to `.env` to configure. Screen, clipboard and file contents stay on the local model unless `NOVA_CLOUD_CONTEXT=1`.
- **Persistent Memory:** SQLite multi-turn memory (`memory_brain.py`, `nova_brain.db`) and learned multi-step skills (`memory/skills_cache.json`; try `show skills`).
- **ReAct Tool Loop:** Compound requests run up to 4 tools in sequence (`core/router.py`), pause for approval when needed, and verify app launches and commands (`core/verifier.py`).
- **Event Bus:** In-process topics for telemetry, network, action and safety events (`core/event_bus.py`).
- **Live Web & OS Tools:** Live weather (Open-Meteo), DuckDuckGo search, folder inspection, and safe file management (`tools_os.py`).
- **Stealth Browser Automation:** Native Windows Chrome automation via Playwright with CAPTCHA human-in-the-loop pause and visual highlights (`agent_browser.py`).
- **Desktop HUD & Offline Voice I/O:** Standalone HUD (`nova_hud.py`) with 16kHz `Faster-Whisper` STT and natural voice replies.
