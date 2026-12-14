"""
NOVA Phase 8.3 Desktop HUD (Deduplicated STT + Smart Windows App Launcher + Clipboard & File Q&A)
Run: python3 nova_hud.py
"""
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import numpy as np
import requests

from memory_brain import NovaMemoryBrain
from tools_os import free_web_search, inspect_folder
from agent_browser import run_multi_step_task, STATUS_FILE
from file_rag import read_target_context
from win_bridge import get_windows_clipboard, resolve_windows_launch_target, launch_on_windows

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
OLLAMA_GEN_URL = "http://localhost:11434/api/generate"
BRAIN_MODEL = "qwen2.5:3b"
HUD_PORT = 7860
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nova_brain.db")

STATE = {
    "lang": "auto",  # auto | hinglish | en | hi
    "pending_action": None,
}
STATE_LOCK = threading.Lock()
WHISPER_MODEL = None
WHISPER_LOCK = threading.Lock()


def init_conversation_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            ts DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fact TEXT UNIQUE NOT NULL,
            ts DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


def save_chat_turn(role: str, content: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT INTO chat_history (role, content) VALUES (?, ?)", (role, content))
    conn.commit()
    conn.close()


def get_recent_chat(limit: int = 8) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT role, content FROM chat_history ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [{"role": r[0], "content": r[1]} for r in reversed(rows)]


def get_all_memorized_facts(limit: int = 20) -> list[str]:
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT fact FROM user_facts ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def save_memorized_fact(fact: str):
    clean = fact.strip()
    if len(clean) < 4:
        return
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT OR IGNORE INTO user_facts (fact) VALUES (?)", (clean,))
    conn.commit()
    conn.close()


def auto_memorize_background(user_msg: str):
    q = user_msg.strip()
    if len(q.split()) < 4 or q.endswith("?") or re.match(r"^(what|who|how|why|when|where|tell me|explain|read|summarize|clipboard|open|launch|kya|kaun|kaise)\b", q, re.I):
        return
    if not re.search(r"\b(my name|i am|i'm|i work|i live|my project|mera naam|main|remember)\b", q, re.I):
        return
    prompt = f"""Extract ONLY an explicit personal fact stated by the user about themselves (name, job, location, preference).
Do NOT extract topics they merely asked about.
User message: "{q}"
If an explicit personal fact exists, return JSON: {{"fact": "short clear fact"}}
Otherwise return JSON: {{"fact": ""}}
Return ONLY valid JSON."""
    try:
        res = requests.post(
            OLLAMA_GEN_URL,
            json={
                "model": BRAIN_MODEL,
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "options": {"temperature": 0.0, "num_ctx": 1024, "num_predict": 60},
            },
            timeout=25,
        )
        fact = json.loads(res.json().get("response", "{}")).get("fact", "").strip()
        if fact:
            save_memorized_fact(fact)
            print(f"[Memory] Auto-memorized: {fact}", flush=True)
    except Exception:
        pass


def resolve_pronouns_with_history(query: str, history: list[dict]) -> str:
    q_low = query.lower()
    pronouns = ("him", "her", "his", "that", "it", "he", "she", "unka", "uske", "iske", "unke")
    if not history or not any(re.search(rf"\b{p}\b", q_low) for p in pronouns):
        return query
    recent_txt = "\n".join(f"{m['role']}: {m['content'][:160]}" for m in history[-4:])
    prompt = f"""Rewrite the user's latest follow-up question into a standalone clear search query by replacing pronouns (him, her, it, that, unke) with the actual subject from recent conversation.
Recent conversation:
{recent_txt}

Latest question: "{query}"
Return ONLY the rewritten standalone question (1 line, no quotes)."""
    try:
        res = requests.post(
            OLLAMA_GEN_URL,
            json={
                "model": BRAIN_MODEL,
                "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.0, "num_ctx": 1024, "num_predict": 50},
            },
            timeout=20,
        )
        rewritten = res.json().get("response", "").strip().strip('"')
        if rewritten and len(rewritten) < 150:
            print(f"[Context] Resolved '{query}' -> '{rewritten}'", flush=True)
            return rewritten
    except Exception:
        pass
    return query


def detect_natural_browser_command(cmd: str) -> tuple[str, str] | None:
    m = re.search(
        r"(?:find|search|open|look up)\s+(.+?)\s+(?:on|in)\s+([a-zA-Z0-9.-]+\.(?:com|in|org|io|net|ai))",
        cmd,
        re.IGNORECASE,
    )
    if m:
        target_query = m.group(1).strip()
        domain = m.group(2).strip().lower()
        url = domain if domain.startswith("http") else f"https://{domain}"
        return url, f"Search for {target_query}"
    return None


def parse_file_qa_command(cmd: str) -> tuple[str, str] | None:
    m = re.match(r"^(read|summarize|analyze)\s+(\"[^\"]+\"|'[^']+'|\S+)(?:\s+(.*))?$", cmd.strip(), re.I)
    if not m:
        return None
    action = m.group(1).lower()
    raw_path = m.group(2).strip().strip('"').strip("'")
    if raw_path.lower() == "clipboard":
        return None
    question = (m.group(3) or "").strip()
    if not question:
        question = (
            "Provide a clear, concise summary of this file or document and its key points."
            if action in ("summarize", "read")
            else "Analyze this file/document and explain how it works."
        )
    return raw_path, question


def parse_clipboard_command(cmd: str) -> str | None:
    m = re.match(r"^(?:(?:read|summarize|explain|analyze|check)\s+)?clipboard(?:\s+(.*))?$", cmd.strip(), re.I)
    if not m:
        return None
    q = (m.group(1) or "").strip()
    return q if q else "Summarize or explain the copied clipboard content clearly."


def get_system_health_summary() -> str:
    try:
        mem_out = subprocess.check_output(["free", "-h"], text=True).splitlines()
        ram_line = mem_out[1].split() if len(mem_out) > 1 else []
        ram_info = f"WSL2 RAM: {ram_line[2]} used / {ram_line[1]} total" if len(ram_line) >= 3 else "RAM info unavailable"
        uptime_info = subprocess.check_output(["uptime", "-p"], text=True).strip()
        ollama_ok = "Running" if subprocess.call(["pgrep", "-x", "ollama"], stdout=subprocess.DEVNULL) == 0 else "Stopped"
        return f"System Health:\n• {ram_info}\n• Uptime: {uptime_info}\n• Ollama Engine: {ollama_ok}\n• Active Model: {BRAIN_MODEL}"
    except Exception as exc:
        return f"System check error: {exc}"


def detect_reply_language(user_text: str, mode: str) -> str:
    if mode in ("en", "hi", "hinglish"):
        return mode
    if re.search(r"[\u0900-\u097F]", user_text):
        return "hi"
    hindi_markers = {
        "kya", "hai", "hain", "kon", "kaun", "kaise", "kaisa", "kaisi", "kyu", "kyun",
        "mujhe", "mera", "meri", "mere", "tum", "aap", "bata", "batao", "karo", "kar",
        "nahi", "haan", "achha", "accha", "bhai", "yaar", "ke", "ka", "ki", "ko", "mein",
        "par", "se", "aur", "lekin", "abhi", "uska", "unka", "iska", "baare"
    }
    words = set(re.findall(r"[a-zA-Z]+", user_text.lower()))
    if words & hindi_markers:
        return "hinglish"
    return "en"


def clean_stt_transcript(text: str) -> str:
    # Collapse repeated comma/period-separated STT phrases e.g. "Open antigravity, open antigravity." -> "Open antigravity"
    parts = [p.strip().rstrip(".!?") for p in re.split(r"[,;]+", text) if p.strip()]
    if len(parts) > 1:
        deduped = []
        seen = set()
        for p in parts:
            key = re.sub(r"[^a-zA-Z0-9]", "", p).lower()
            if key and key not in seen:
                seen.add(key)
                deduped.append(p)
        text = ", ".join(deduped)

    replacements = [
        (r"\b(?:niden|ninn|nin|n8n|n\s*eight\s*n|n\s*8\s*n|an\s*8\s*n|any\s*10|in\s*8\s*in)\b", "n8n"),
        (r"\bfast\s*api\b", "FastAPI"),
        (r"\bwsl\s*(?:two|2)\b", "WSL2"),
        (r"\bo\s*llama\b", "Ollama"),
        (r"\bsql\s*lite\b", "SQLite"),
        (r"\bsuper\s*base\b", "Supabase"),
        (r"\bnext\s*js\b", "Next.js"),
        (r"\bms\s*dhoni\b", "MS Dhoni"),
        (r"\bvs\s*code\b", "vs code"),
        (r"\banti[\s\-]*gravity\b", "antigravity"),
    ]
    cleaned = text
    for pattern, repl in replacements:
        cleaned = re.sub(pattern, repl, cleaned, flags=re.IGNORECASE)
    return cleaned.strip().rstrip(".")


def get_whisper_model():
    global WHISPER_MODEL
    if WHISPER_MODEL is not None:
        return WHISPER_MODEL
    with WHISPER_LOCK:
        if WHISPER_MODEL is None:
            from faster_whisper import WhisperModel
            print("Loading Faster-Whisper 'small.en' model on CPU...", flush=True)
            WHISPER_MODEL = WhisperModel("small.en", device="cpu", compute_type="int8")
            print("Faster-Whisper 'small.en' model ready.", flush=True)
    return WHISPER_MODEL


def wav_bytes_to_float32(wav_bytes: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
        audio_int16 = np.frombuffer(frames, dtype=np.int16)
        if wf.getnchannels() > 1:
            audio_int16 = audio_int16.reshape(-1, wf.getnchannels()).mean(axis=1).astype(np.int16)
        return audio_int16.astype(np.float32) / 32768.0


def needs_live_search(query: str) -> bool:
    q = query.lower().strip()
    if len(q.split()) < 2:
        return False
    code_hints = ("write a python", "write code", "fix this error", "traceback", "script for", "function to")
    if any(c in q for c in code_hints):
        return False
    triggers = (
        "who is", "what is", "kon hai", "kaun hai", "latest", "news", "current", "today",
        "price of", "weather", "score", "release date", "2025", "2026",
        "update on", "tell me about", "ke baare mein", "kya hai", "doing now", "more information"
    )
    return any(t in q for t in triggers)


HUD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>NOVA — Neural Open Virtual Assistant</title>
<style>
  :root {
    --bg: #F8F8FA;
    --surface: #FFFFFF;
    --subtle: #F1F2F6;
    --border: #E2E4EC;
    --ink: #111827;
    --muted: #4B5563;
    --primary: #4338CA;
    --primary-hover: #3730A3;
    --emerald: #15803D;
    --crimson: #B91C1C;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--ink);
    padding: 16px;
    height: 100vh;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .header { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .title { font-size: 15px; font-weight: 700; letter-spacing: -0.01em; }
  .subtitle { font-size: 12px; color: var(--muted); }
  .header-controls { display: flex; gap: 6px; align-items: center; }
  .toggle-btn, .lang-select {
    background: var(--subtle); color: var(--ink); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 10px; font-size: 12px; font-weight: 600; cursor: pointer;
    outline: none;
  }
  .toggle-btn.active {
    background: #EEF2FF; border-color: var(--primary); color: var(--primary);
  }
  .cmd-row { display: flex; gap: 8px; align-items: center; }
  input[type="text"] {
    flex: 1; background: var(--surface); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 12px; font-size: 14px; color: var(--ink); outline: none;
  }
  input[type="text"]:focus { border-color: var(--primary); box-shadow: 0 0 0 2px rgba(67,56,202,0.12); }
  .mic-btn {
    background: var(--surface); color: var(--ink); border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 14px; font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .mic-btn.recording {
    background: #FEF2F2; border-color: var(--crimson); color: var(--crimson);
  }
  .run-btn {
    background: var(--primary); color: #fff; border: none;
    border-radius: 8px; padding: 10px 20px; font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .run-btn:hover { background: var(--primary-hover); }
  .run-btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .status-row { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .status { font-size: 12px; color: var(--muted); }
  .meter-wrap {
    width: 110px; height: 8px; background: var(--subtle); border: 1px solid var(--border);
    border-radius: 4px; overflow: hidden; display: none;
  }
  .meter-wrap.active { display: block; }
  .meter-bar { height: 100%; width: 0%; background: var(--emerald); transition: width 0.08s linear; }
  .safety-gate {
    display: none; background: #FEF2F2; border: 1px solid #FECACA;
    border-radius: 8px; padding: 10px 12px; align-items: center; justify-content: space-between; gap: 10px;
  }
  .safety-gate.active { display: flex; }
  .safety-text { color: var(--crimson); font-size: 13px; font-weight: 600; }
  .safety-actions { display: flex; gap: 8px; }
  .btn-approve {
    background: var(--emerald); color: #fff; border: none;
    border-radius: 6px; padding: 6px 14px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .btn-cancel {
    background: var(--surface); color: var(--ink); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 14px; font-size: 12px; cursor: pointer;
  }
  .output {
    flex: 1; background: var(--surface); border: 1px solid var(--border);
    border-radius: 8px; padding: 14px; font-size: 14px; line-height: 1.65;
    overflow-y: auto; white-space: pre-wrap; word-wrap: break-word;
  }
</style>
</head>
<body>
  <div class="header">
    <div>
      <div class="title">NOVA · Neural Open Virtual Assistant</div>
      <div class="subtitle">Phase 8.3 · Smart Windows App Launcher + Clipboard Q&A + PDF/DOCX/Code Reader</div>
    </div>
    <div class="header-controls">
      <button id="ttsBtn" type="button" class="toggle-btn active">Voice: ON</button>
      <select id="langSelect" class="lang-select">
        <option value="auto" selected>Lang: Auto (Mirror)</option>
        <option value="hinglish">Lang: Hinglish</option>
        <option value="en">Lang: English</option>
        <option value="hi">Lang: Hindi</option>
      </select>
    </div>
  </div>

  <div class="cmd-row">
    <input id="cmdInput" type="text" placeholder="Try: 'open antigravity', 'read clipboard', 'read C:\path\file.pdf', or 'system status'" autofocus />
    <button id="micBtn" type="button" class="mic-btn">Mic</button>
    <button id="runBtn" type="button" class="run-btn">Run</button>
  </div>

  <div class="status-row">
    <div id="statusLbl" class="status">Ready · Phase 8.3 Windows Bridge + PDF/DOCX + Clipboard Q&A</div>
    <div id="meterWrap" class="meter-wrap"><div id="meterBar" class="meter-bar"></div></div>
  </div>

  <div id="safetyGate" class="safety-gate">
    <span id="safetyText" class="safety-text">Safety Gate: Approve action?</span>
    <div class="safety-actions">
      <button id="approveBtn" type="button" class="btn-approve">Approve</button>
      <button id="cancelBtn" type="button" class="btn-cancel">Cancel</button>
    </div>
  </div>

  <div id="outputBox" class="output">NOVA Online (Phase 8.3).
• Windows App Control: Type or say 'open antigravity', 'open vs code', 'open chrome', or 'open C:\PROJECTS\NOVA'.
• Clipboard Q&A: Copy any error or text (Ctrl+C) and type 'read clipboard' or 'clipboard fix this error'.
• Document & Code Reader: Type 'read <path.pdf / .docx / .py>' or 'summarize <path>'.
• System Health: Type 'system status' to inspect WSL2 RAM cap and Ollama daemon.</div>

<script>
  let langMode = "auto";
  let ttsEnabled = true;
  let pollTimer = null;

  let isRecording = false;
  let mediaRecorder = null;
  let mediaStream = null;
  let recordedBlobs = [];
  let meterInterval = null;
  let meterCtx = null;

  const inputEl = document.getElementById("cmdInput");
  const outputEl = document.getElementById("outputBox");
  const statusEl = document.getElementById("statusLbl");
  const meterWrap = document.getElementById("meterWrap");
  const meterBar = document.getElementById("meterBar");
  const runBtn = document.getElementById("runBtn");
  const micBtn = document.getElementById("micBtn");
  const ttsBtn = document.getElementById("ttsBtn");
  const langSelect = document.getElementById("langSelect");
  const safetyGate = document.getElementById("safetyGate");
  const safetyText = document.getElementById("safetyText");

  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") sendCommand();
  });
  runBtn.addEventListener("click", sendCommand);
  micBtn.addEventListener("click", handleMicClick);
  ttsBtn.addEventListener("click", toggleTTS);
  langSelect.addEventListener("change", changeLang);
  document.getElementById("approveBtn").addEventListener("click", () => decideSafety(true));
  document.getElementById("cancelBtn").addEventListener("click", () => decideSafety(false));

  if ("speechSynthesis" in window) {
    window.speechSynthesis.getVoices();
    window.speechSynthesis.onvoiceschanged = () => window.speechSynthesis.getVoices();
  }

  function detectSpeechLang(text) {
    if (langMode === "en") return "en-US";
    if (langMode === "hi" || langMode === "hinglish") return "hi-IN";
    if (/[\u0900-\u097F]/.test(text)) return "hi-IN";
    if (/\b(hai|hain|kya|kaun|kon|kaise|mujhe|batao|karo|nahi|haan|bhai|yaar|ke|ka|ki|mein|aur)\b/i.test(text)) {
      return "hi-IN";
    }
    return "en-US";
  }

  function speakText(text) {
    if (!ttsEnabled || !("speechSynthesis" in window)) return;
    window.speechSynthesis.cancel();
    const clean = text
      .replace(/[#*`]/g, "")
      .replace(/(^|\n)\s*\d+[\.\:\)]\s*/g, "$1")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 750);
    if (!clean) return;
    const utter = new SpeechSynthesisUtterance(clean);
    const targetLang = detectSpeechLang(clean);
    const voices = window.speechSynthesis.getVoices();
    if (targetLang === "hi-IN") {
      const hiVoice = voices.find(v => v.lang.toLowerCase().includes("hi")) ||
                      voices.find(v => v.lang.toLowerCase().includes("en-in"));
      if (hiVoice) utter.voice = hiVoice;
      utter.lang = hiVoice ? hiVoice.lang : "en-IN";
    } else {
      const enVoice = voices.find(v => v.lang.toLowerCase().includes("en-us")) ||
                      voices.find(v => v.lang.toLowerCase().startsWith("en"));
      if (enVoice) utter.voice = enVoice;
      utter.lang = "en-US";
    }
    utter.rate = 1.04;
    window.speechSynthesis.speak(utter);
  }

  function toggleTTS() {
    ttsEnabled = !ttsEnabled;
    ttsBtn.textContent = ttsEnabled ? "Voice: ON" : "Voice: OFF";
    ttsBtn.classList.toggle("active", ttsEnabled);
    if (!ttsEnabled && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  }

  async function changeLang() {
    langMode = langSelect.value;
    await fetch("/api/lang", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({lang: langMode})
    });
  }

  function encodeWAV(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const writeString = (offset, str) => {
      for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i));
    };
    writeString(0, "RIFF");
    view.setUint32(4, 36 + samples.length * 2, true);
    writeString(8, "WAVE");
    writeString(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeString(36, "data");
    view.setUint32(40, samples.length * 2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i++, offset += 2) {
      let s = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
    }
    return new Blob([view], { type: "audio/wav" });
  }

  async function blobTo16kWav(webmBlob) {
    const arrayBuf = await webmBlob.arrayBuffer();
    const decodeCtx = new (window.AudioContext || window.webkitAudioContext)();
    const audioBuf = await decodeCtx.decodeAudioData(arrayBuf);
    const offlineCtx = new OfflineAudioContext(1, Math.ceil(audioBuf.duration * 16000), 16000);
    const src = offlineCtx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(offlineCtx.destination);
    src.start(0);
    const rendered = await offlineCtx.startRendering();
    await decodeCtx.close();

    const samples = rendered.getChannelData(0);
    let maxAmp = 0.0001;
    for (let i = 0; i < samples.length; i++) {
      const a = Math.abs(samples[i]);
      if (a > maxAmp) maxAmp = a;
    }
    if (maxAmp > 0.005 && maxAmp < 0.75) {
      const gain = Math.min(4.0, 0.75 / maxAmp);
      for (let i = 0; i < samples.length; i++) {
        samples[i] = Math.max(-1, Math.min(1, samples[i] * gain));
      }
    }
    return { wav: encodeWAV(samples, 16000), peak: maxAmp };
  }

  async function handleMicClick() {
    if (!isRecording) {
      statusEl.textContent = "Requesting microphone access...";
      try {
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
          statusEl.textContent = "Mic API unavailable. Open http://127.0.0.1:7860 in Chrome.";
          return;
        }
        mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        recordedBlobs = [];
        mediaRecorder = new MediaRecorder(mediaStream);
        mediaRecorder.ondataavailable = (e) => {
          if (e.data && e.data.size > 0) recordedBlobs.push(e.data);
        };
        mediaRecorder.start(200);

        meterCtx = new (window.AudioContext || window.webkitAudioContext)();
        const src = meterCtx.createMediaStreamSource(mediaStream);
        const analyser = meterCtx.createAnalyser();
        analyser.fftSize = 256;
        src.connect(analyser);
        const dataArr = new Uint8Array(analyser.frequencyBinCount);
        meterWrap.classList.add("active");
        meterInterval = setInterval(() => {
          analyser.getByteTimeDomainData(dataArr);
          let maxDev = 0;
          for (let i = 0; i < dataArr.length; i++) {
            const dev = Math.abs(dataArr[i] - 128);
            if (dev > maxDev) maxDev = dev;
          }
          meterBar.style.width = Math.min(100, Math.round((maxDev / 64) * 100)) + "%";
        }, 80);

        isRecording = true;
        micBtn.textContent = "Stop";
        micBtn.classList.add("recording");
        statusEl.textContent = "Listening... Speak clearly, then click Stop.";
      } catch (err) {
        statusEl.textContent = "Mic blocked (" + err.name + ") — allow Mic for 127.0.0.1:7860 in Chrome.";
      }
    } else {
      isRecording = false;
      micBtn.textContent = "Mic";
      micBtn.classList.remove("recording");
      if (meterInterval) { clearInterval(meterInterval); meterInterval = null; }
      meterWrap.classList.remove("active");
      meterBar.style.width = "0%";
      statusEl.textContent = "Transcribing with Whisper small.en...";

      const stopPromise = new Promise((resolve) => {
        mediaRecorder.onstop = resolve;
      });
      mediaRecorder.stop();
      await stopPromise;

      if (mediaStream) mediaStream.getTracks().forEach(t => t.stop());
      if (meterCtx) await meterCtx.close();

      try {
        const rawBlob = new Blob(recordedBlobs, { type: mediaRecorder.mimeType || "audio/webm" });
        const { wav, peak } = await blobTo16kWav(rawBlob);
        if (peak < 0.002) {
          statusEl.textContent = "Mic captured silence — speak closer to microphone.";
          return;
        }
        const resp = await fetch("/api/stt", {
          method: "POST",
          headers: { "Content-Type": "audio/wav" },
          body: wav
        });
        const data = await resp.json();
        if (data.text && data.text.trim()) {
          inputEl.value = data.text.trim();
          statusEl.textContent = "Heard: " + data.text.trim();
          sendCommand();
        } else {
          statusEl.textContent = "Could not recognize words. Speak clearly for 2+ seconds.";
        }
      } catch (err) {
        statusEl.textContent = "Audio decode/STT error: " + err;
      }
    }
  }

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  function startAgentPolling() {
    stopPolling();
    pollTimer = setInterval(async () => {
      try {
        const r = await fetch("/api/agent_status");
        const st = await r.json();
        if (st.logs && st.logs.length) {
          outputEl.textContent = st.logs.join("\n");
          outputEl.scrollTop = outputEl.scrollHeight;
        }
        if (st.state === "captcha") {
          statusEl.textContent = "CAPTCHA Detected — solve once in Chrome window...";
        } else if (st.state === "done") {
          statusEl.textContent = "Completed · Chrome stays open for review";
          if (st.summary) speakText(st.summary);
          stopPolling();
        }
      } catch (e) {}
    }, 800);
  }

  async function sendCommand() {
    const cmd = inputEl.value.trim();
    if (!cmd) return;
    stopPolling();
    inputEl.value = "";
    safetyGate.classList.remove("active");
    outputEl.textContent = "";
    runBtn.disabled = true;
    statusEl.textContent = "Thinking & processing context...";

    try {
      const resp = await fetch("/api/run", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({cmd})
      });

      const contentType = resp.headers.get("content-type") || "";
      if (contentType.includes("application/json")) {
        const data = await resp.json();
        if (data.type === "safety") {
          safetyText.textContent = data.message;
          safetyGate.classList.add("active");
          statusEl.textContent = "Waiting for explicit user approval...";
          speakText(data.message);
        } else {
          outputEl.textContent = data.text || "";
          statusEl.textContent = data.status || "Ready";
          if (data.text) speakText(data.text);
        }
        runBtn.disabled = false;
        return;
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      statusEl.textContent = "Streaming response...";
      let fullReply = "";
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        const piece = decoder.decode(value, {stream: true});
        fullReply += piece;
        outputEl.textContent = fullReply;
        outputEl.scrollTop = outputEl.scrollHeight;
      }
      statusEl.textContent = "Ready · Memory & Context Saved";
      speakText(fullReply);
    } catch (err) {
      outputEl.textContent = "HUD Connection Error: " + err;
      statusEl.textContent = "Error";
    } finally {
      runBtn.disabled = false;
      inputEl.focus();
    }
  }

  async function decideSafety(approved) {
    safetyGate.classList.remove("active");
    statusEl.textContent = approved ? "Executing approved action..." : "Cancelled safely.";
    const resp = await fetch("/api/safety", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({approved})
    });
    const data = await resp.json();
    outputEl.textContent = data.text || "";
    statusEl.textContent = data.status || "Ready";
    if (data.poll) {
      startAgentPolling();
    } else if (data.text) {
      speakText(data.text);
    }
  }
</script>
</body>
</html>
"""


class NovaHUDHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, payload: dict, status: int = 200):
        body = json.dumps(payload).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/":
            body = HUD_HTML.encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif self.path == "/api/agent_status":
            if os.path.exists(STATUS_FILE):
                try:
                    with open(STATUS_FILE, "r", encoding="utf-8") as f:
                        self._send_json(json.load(f))
                    return
                except Exception:
                    pass
            self._send_json({"state": "idle", "logs": [], "summary": ""})
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))

        if self.path == "/api/stt":
            audio_bytes = self.rfile.read(length) if length else b""
            print(f"[STT] Received {len(audio_bytes)} bytes WAV", flush=True)
            if len(audio_bytes) <= 44:
                self._send_json({"text": ""})
                return
            try:
                audio_np = wav_bytes_to_float32(audio_bytes)
                model = get_whisper_model()
                segments, _ = model.transcribe(
                    audio_np,
                    beam_size=2,
                    vad_filter=True,
                    vad_parameters={"min_silence_duration_ms": 400},
                    condition_on_previous_text=False,
                    initial_prompt=(
                        "Open antigravity, open vs code, open chrome, open notepad, "
                        "read clipboard, system status, FastAPI, Python, WSL2, Ollama, SQLite, Docker, NOVA."
                    ),
                )
                raw_transcript = " ".join(seg.text.strip() for seg in segments).strip()
                transcript = clean_stt_transcript(raw_transcript)
                print(f"[STT] Raw: '{raw_transcript}' -> Cleaned: '{transcript}'", flush=True)
                self._send_json({"text": transcript})
            except Exception as exc:
                print(f"[STT] Error: {exc}", flush=True)
                self._send_json({"text": "", "error": str(exc)}, status=500)
            return

        raw_body = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(raw_body)

        if self.path == "/api/lang":
            with STATE_LOCK:
                STATE["lang"] = data.get("lang", "auto")
            self._send_json({"ok": True})
            return

        if self.path == "/api/safety":
            approved = bool(data.get("approved"))
            with STATE_LOCK:
                cmd = STATE["pending_action"]
                STATE["pending_action"] = None

            if not approved or not cmd:
                self._send_json({
                    "text": "Cancelled safely — zero changes were made.",
                    "status": "Action cancelled safely."
                })
                return

            lower = cmd.lower()
            if lower.startswith("do "):
                parts = cmd.split(" ", 2)
                if len(parts) < 3:
                    self._send_json({"text": "Usage: do google.com Search for Python 3.13"})
                    return
                url_arg = parts[1] if parts[1].startswith(("http://", "https://")) else "https://" + parts[1]
                threading.Thread(target=run_multi_step_task, args=(url_arg, parts[2]), daemon=True).start()
                self._send_json({
                    "text": f"Launching Stealth Chrome on {url_arg}...",
                    "status": "Browser agent running...",
                    "poll": True,
                })
            elif lower.startswith(("open ", "launch ")):
                raw_target = cmd.split(" ", 1)[1].strip()
                result_msg = launch_on_windows(raw_target)
                self._send_json({"text": result_msg, "status": "Windows action executed."})
            elif lower.startswith("organize "):
                folder = Path(cmd[9:].strip()).expanduser().resolve()
                self._send_json({
                    "text": f"Safety check passed for {folder}. Run 'organize {folder}' in terminal to review per-file move list.",
                    "status": "Ready"
                })
            return

        if self.path == "/api/run":
            cmd = clean_stt_transcript(data.get("cmd", "").strip())
            lower = cmd.lower()
            brain = NovaMemoryBrain()

            if lower in ("system status", "health", "check system", "ram status"):
                self._send_json({"text": get_system_health_summary(), "status": "System status checked."})
                return

            natural_browser = detect_natural_browser_command(cmd)
            is_open_cmd = False
            if lower.startswith(("open ", "launch ")):
                after_open = cmd.split(" ", 1)[1].strip()
                if after_open and not re.match(r"^(what|why|how|who|when|where|kya|kaun)\b", after_open, re.I):
                    is_open_cmd = True

            if lower.startswith(("do ", "organize ")) or is_open_cmd:
                if is_open_cmd:
                    raw_t = cmd.split(" ", 1)[1].strip()
                    resolved_target, label = resolve_windows_launch_target(raw_t)
                    if not resolved_target or label.startswith("NOT_FOUND:"):
                        missing = label.split(":", 1)[-1]
                        self._send_json({
                            "text": f"PC app '{missing}' not found in Windows Start Menu, Desktop, or Program Files.",
                            "status": "App not found."
                        })
                        return
                    gate_msg = f"Safety Gate: Allow NOVA to launch {label} on Windows?"
                else:
                    gate_msg = f"Safety Gate: Allow NOVA to execute '{cmd}'?"

                with STATE_LOCK:
                    STATE["pending_action"] = cmd
                self._send_json({
                    "type": "safety",
                    "message": gate_msg,
                })
                return
            elif natural_browser:
                url_arg, goal_arg = natural_browser
                mapped_cmd = f"do {url_arg} {goal_arg}"
                save_chat_turn("user", cmd)
                with STATE_LOCK:
                    STATE["pending_action"] = mapped_cmd
                self._send_json({
                    "type": "safety",
                    "message": f"Safety Gate: Allow NOVA to open {url_arg} and {goal_arg}?"
                })
                return

            if lower.startswith("files "):
                self._send_json({"text": inspect_folder(cmd[6:].strip()), "status": "Folder inspected."})
                return

            if lower.startswith(("teach ", "remember ")):
                rule = cmd.split(" ", 1)[1].strip()
                brain.remember_correction("User preference", rule)
                save_memorized_fact(rule)
                self._send_json({"text": f"Got it. Memorized permanently: {rule}", "status": "Memory updated."})
                return

            if lower in ("memory", "what do you remember", "show memory"):
                rules = brain.list_rules()
                facts = get_all_memorized_facts()
                lines = [f"• {f}" for f in facts] + [f"• [{r['category']}] {r['rule']}" for r in rules]
                txt = "Nothing memorized yet. Tell me any fact or preference!" if not lines else "Here is what I remember:\n" + "\n".join(lines)
                self._send_json({"text": txt, "status": "Memory loaded."})
                return

            # Phase 8: Check for Windows Clipboard Q&A
            clip_question = parse_clipboard_command(cmd)
            extra_context_block = ""
            effective_user_query = cmd
            has_grounded_context = False

            if clip_question is not None:
                clip_text, clip_status = get_windows_clipboard()
                if not clip_text:
                    self._send_json({"text": clip_status, "status": "Clipboard empty."})
                    return
                extra_context_block = f"WINDOWS CLIPBOARD CONTENT ({clip_status}):\n```\n{clip_text}\n```"
                effective_user_query = clip_question
                has_grounded_context = True
            else:
                file_qa = parse_file_qa_command(cmd)
                if file_qa:
                    raw_path, question = file_qa
                    ctx_text, status_msg = read_target_context(raw_path)
                    if not ctx_text:
                        self._send_json({"text": status_msg, "status": "File read error."})
                        return
                    extra_context_block = f"LOCAL DOCUMENT / CODEBASE CONTEXT ({status_msg}):\n{ctx_text}"
                    effective_user_query = question
                    has_grounded_context = True

            recent_history = get_recent_chat(limit=6)
            resolved_query = effective_user_query if has_grounded_context else resolve_pronouns_with_history(cmd, recent_history)
            save_chat_turn("user", cmd)

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            client_disconnected = False

            def send_chunk(text: str):
                nonlocal client_disconnected
                if client_disconnected:
                    return
                try:
                    encoded = text.encode("utf-8")
                    self.wfile.write(f"{len(encoded):X}\r\n".encode("utf-8") + encoded + b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    client_disconnected = True

            full_assistant_reply = ""
            try:
                web_results = None
                if not has_grounded_context:
                    if lower.startswith("search "):
                        q = resolved_query[7:].strip()
                        web_results = free_web_search(q)
                    elif needs_live_search(resolved_query) or resolved_query != cmd:
                        web_results = free_web_search(resolved_query)

                is_greeting = bool(re.match(r"^(hi|hello|hey|namaste|yo|good morning|good evening|hello nova|hi nova|hey nova)[!.?\s]*$", cmd.strip(), re.I))

                rules = [] if is_greeting else brain.recall_relevant_rules(resolved_query)
                facts = [] if is_greeting else get_all_memorized_facts(limit=10)

                memory_block = []
                if extra_context_block:
                    memory_block.append(extra_context_block)
                if facts:
                    memory_block.append("BACKGROUND USER FACTS (reference ONLY if directly relevant):\n" + "\n".join(f"- {f}" for f in facts))
                if rules:
                    memory_block.append("USER PREFERENCES:\n" + "\n".join(f"- {r['rule']}" for r in rules))
                if web_results:
                    memory_block.append("LIVE WEB SEARCH RESULTS (use these exact facts):\n" + web_results)

                with STATE_LOCK:
                    selected_mode = STATE["lang"]

                effective_lang = detect_reply_language(cmd, selected_mode)

                if effective_lang == "en":
                    lang_instruction = (
                        "Reply ONLY in clear, natural English. "
                        "Write smooth, natural sentences."
                    )
                elif effective_lang == "hi":
                    lang_instruction = (
                        "Reply ONLY in natural Hindi (Devanagari script, e.g. नमस्ते, मैं आपकी कैसे मदद कर सकता हूँ?). "
                        "Write smooth sentences."
                    )
                else:
                    lang_instruction = (
                        "Reply in natural, conversational Hinglish (Hindi + English mix in Roman script). "
                        "Write smooth, clear sentences."
                    )

                system_prompt = (
                    "You are NOVA, a calm, sharp personal AI assistant modeled after JARVIS.\n"
                    f"{lang_instruction}\n"
                    "If the user greets you (e.g. 'Hello NOVA'), respond with a brief, natural greeting and ask how you can help—do NOT bring up random past topics or memorized facts unprompted. "
                    "Never tell the user to 'pip install' tools."
                )

                messages = [{"role": "system", "content": system_prompt}]
                if not is_greeting and not has_grounded_context:
                    for turn in recent_history[-4:]:
                        messages.append({"role": turn["role"], "content": turn["content"]})

                user_payload = "\n\n".join(memory_block + [f"USER: {resolved_query}"])
                messages.append({"role": "user", "content": user_payload})

                payload = {
                    "model": BRAIN_MODEL,
                    "stream": True,
                    "options": {"num_ctx": 4096 if has_grounded_context else 3072, "temperature": 0.3},
                    "messages": messages,
                }

                with requests.post(OLLAMA_CHAT_URL, json=payload, stream=True, timeout=120) as resp:
                    resp.raise_for_status()
                    for line in resp.iter_lines():
                        if client_disconnected or not line:
                            continue
                        chunk = json.loads(line.decode("utf-8"))
                        token = chunk.get("message", {}).get("content", "")
                        if token:
                            full_assistant_reply += token
                            send_chunk(token)

                if full_assistant_reply.strip():
                    save_chat_turn("assistant", full_assistant_reply.strip())
                    if not has_grounded_context:
                        threading.Thread(
                            target=auto_memorize_background,
                            args=(cmd,),
                            daemon=True,
                        ).start()

            except requests.exceptions.ConnectionError:
                send_chunk("Ollama is not running. Start it with: nohup ollama serve &")
            except Exception as exc:
                send_chunk(f"Error: {exc}")
            finally:
                if not client_disconnected:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass


def launch_windows_app_window(url: str):
    chrome_paths = [
        "/mnt/c/Program Files/Google/Chrome/Application/chrome.exe",
        "/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe",
        "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
        "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe",
    ]
    for exe in chrome_paths:
        if os.path.exists(exe):
            subprocess.Popen(
                [exe, f"--app={url}", "--window-size=860,600"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
    if shutil.which("cmd.exe"):
        subprocess.Popen(["cmd.exe", "/c", "start", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    init_conversation_db()
    server = ThreadingHTTPServer(("0.0.0.0", HUD_PORT), NovaHUDHandler)
    url = f"http://127.0.0.1:{HUD_PORT}"
    print(f"NOVA Phase 8.3 HUD live at {url} (Keep this terminal open while using HUD)")
    threading.Timer(0.4, launch_windows_app_window, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping NOVA HUD...")
        server.shutdown()


if __name__ == "__main__":
    main()