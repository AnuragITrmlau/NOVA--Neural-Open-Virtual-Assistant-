# NOVA — Neural Open Virtual Assistant

Offline-first local AI assistant built on WSL2 (Ubuntu) + Native Windows Bridge.

## Features
- **Local Brain & Persistent Memory:** Powered by Ollama (`qwen2.5:3b`) and SQLite multi-turn memory (`memory_brain.py`, `nova_brain.db`).
- **Live Web & OS Tools:** Real-time DuckDuckGo search, folder inspection, and safe file management (`tools_os.py`).
- **Stealth Browser Automation:** Native Windows Chrome automation via Playwright with CAPTCHA human-in-the-loop pause and visual highlights (`agent_browser.py`).
- **Desktop HUD & Offline Voice I/O:** Standalone HUD (`nova_hud.py`) with 16kHz `Faster-Whisper` STT and natural voice replies.
