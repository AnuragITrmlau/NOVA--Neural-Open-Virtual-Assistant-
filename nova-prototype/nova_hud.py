"""
NOVA Phase 5 Desktop HUD (Native Windows App-Mode Bridge + Direct NumPy Faster-Whisper STT & TTS)
Run: python3 nova_hud.py
"""
import io
import json
import os
import shutil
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

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
BRAIN_MODEL = "qwen2.5:3b"
HUD_PORT = 7860

STATE = {
    "lang": "hinglish",
    "pending_action": None,
}
STATE_LOCK = threading.Lock()
WHISPER_MODEL = None
WHISPER_LOCK = threading.Lock()


def get_whisper_model():
    """Lazy-loads local Faster-Whisper CPU model on first mic click."""
    global WHISPER_MODEL
    if WHISPER_MODEL is not None:
        return WHISPER_MODEL
    with WHISPER_LOCK:
        if WHISPER_MODEL is None:
            from faster_whisper import WhisperModel
            print("Loading Faster-Whisper 'base' model on CPU...", flush=True)
            WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")
            print("Faster-Whisper model ready.", flush=True)
    return WHISPER_MODEL


def wav_bytes_to_float32(wav_bytes: bytes) -> np.ndarray:
    """Decodes 16-bit PCM WAV bytes directly into 1D float32 NumPy array (bypasses PyAV)."""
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
        "who is", "kon hai", "kaun hai", "latest", "news", "current", "today",
        "price of", "weather", "score", "release date", "2025", "2026",
        "update on", "tell me about", "ke baare mein", "kya hai"
    )
    return any(t in q for t in triggers)


HUD_HTML = """<!DOCTYPE html>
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
  .header-controls { display: flex; gap: 6px; }
  .toggle-btn {
    background: var(--subtle); color: var(--ink); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer;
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
      <div class="subtitle">Local AI Agent · 16kHz Faster-Whisper Voice + Stealth Chrome</div>
    </div>
    <div class="header-controls">
      <button id="ttsBtn" class="toggle-btn active" onclick="toggleTTS()">Voice Reply: ON</button>
      <button id="langBtn" class="toggle-btn" onclick="toggleLang()">Mode: Hinglish</button>
    </div>
  </div>

  <div class="cmd-row">
    <input id="cmdInput" type="text" placeholder="Type or click Mic to speak: 'MS Dhoni kon hai?' or 'do google.com Search for Python 3.13'" autofocus />
    <button id="micBtn" class="mic-btn" onclick="toggleMic()">Mic</button>
    <button id="runBtn" class="run-btn" onclick="sendCommand()">Run</button>
  </div>

  <div class="status-row">
    <div id="statusLbl" class="status">Ready · Local Model: qwen2.5:3b + Faster-Whisper STT</div>
    <div id="meterWrap" class="meter-wrap"><div id="meterBar" class="meter-bar"></div></div>
  </div>

  <div id="safetyGate" class="safety-gate">
    <span id="safetyText" class="safety-text">Safety Gate: Approve action?</span>
    <div class="safety-actions">
      <button class="btn-approve" onclick="decideSafety(true)">Approve</button>
      <button class="btn-cancel" onclick="decideSafety(false)">Cancel</button>
    </div>
  </div>

  <div id="outputBox" class="output">NOVA Phase 5 Voice & Desktop HUD Ready.
• Click "Mic" -> Speak clearly -> Click "Stop" to transcribe & auto-run.
• Toggle "Voice Reply: ON/OFF" in the top-right to hear NOVA speak responses aloud.
• Browser agent: "do google.com Search for Python 3.13"</div>

<script>
  let langMode = "hinglish";
  let ttsEnabled = true;
  let pollTimer = null;

  let isRecording = false;
  let audioCtx = null;
  let mediaStream = null;
  let scriptNode = null;
  let recordedChunks = [];

  const inputEl = document.getElementById("cmdInput");
  const outputEl = document.getElementById("outputBox");
  const statusEl = document.getElementById("statusLbl");
  const meterWrap = document.getElementById("meterWrap");
  const meterBar = document.getElementById("meterBar");
  const runBtn = document.getElementById("runBtn");
  const micBtn = document.getElementById("micBtn");
  const safetyGate = document.getElementById("safetyGate");
  const safetyText = document.getElementById("safetyText");

  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") sendCommand();
  });

  function speakText(text) {
    if (!ttsEnabled || !("speechSynthesis" in window)) return;
    window.speechSynthesis.cancel();
    const clean = text.replace(/[#*`]/g, "").slice(0, 650);
    if (!clean.trim()) return;
    const utter = new SpeechSynthesisUtterance(clean);
    utter.lang = langMode === "hinglish" ? "hi-IN" : "en-US";
    utter.rate = 1.04;
    window.speechSynthesis.speak(utter);
  }

  function toggleTTS() {
    ttsEnabled = !ttsEnabled;
    const btn = document.getElementById("ttsBtn");
    btn.textContent = ttsEnabled ? "Voice Reply: ON" : "Voice Reply: OFF";
    btn.classList.toggle("active", ttsEnabled);
    if (!ttsEnabled && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  }

  function downsampleAndNormalize(samples, srcRate, targetRate = 16000) {
    const ratio = srcRate / targetRate;
    const newLen = Math.round(samples.length / ratio);
    const out = new Float32Array(newLen);
    let maxAmp = 0.0001;

    for (let i = 0; i < newLen; i++) {
      const idx = Math.min(samples.length - 1, Math.floor(i * ratio));
      out[i] = samples[idx];
      const abs = Math.abs(out[i]);
      if (abs > maxAmp) maxAmp = abs;
    }

    if (maxAmp > 0.002 && maxAmp < 0.85) {
      const gain = Math.min(12.0, 0.85 / maxAmp);
      for (let i = 0; i < newLen; i++) {
        out[i] = Math.max(-1, Math.min(1, out[i] * gain));
      }
    }
    return { data: out, peak: maxAmp };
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

  async function toggleMic() {
    if (!isRecording) {
      try {
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
        mediaStream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
        });
        audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        if (audioCtx.state === "suspended") await audioCtx.resume();

        const source = audioCtx.createMediaStreamSource(mediaStream);
        scriptNode = audioCtx.createScriptProcessor(4096, 1, 1);
        recordedChunks = [];

        scriptNode.onaudioprocess = (e) => {
          if (!isRecording) return;
          const ch = e.inputBuffer.getChannelData(0);
          recordedChunks.push(new Float32Array(ch));
          let peak = 0;
          for (let i = 0; i < ch.length; i += 16) {
            const v = Math.abs(ch[i]);
            if (v > peak) peak = v;
          }
          meterBar.style.width = Math.min(100, Math.round(peak * 350)) + "%";
        };
        source.connect(scriptNode);
        scriptNode.connect(audioCtx.destination);

        isRecording = true;
        micBtn.textContent = "Stop";
        micBtn.classList.add("recording");
        meterWrap.classList.add("active");
        statusEl.textContent = "Listening... Speak clearly, then click Stop.";
      } catch (err) {
        statusEl.textContent = "Mic error: " + err;
      }
    } else {
      isRecording = false;
      micBtn.textContent = "Mic";
      micBtn.classList.remove("recording");
      meterWrap.classList.remove("active");
      meterBar.style.width = "0%";
      statusEl.textContent = "Transcribing offline with Faster-Whisper...";

      const sampleRate = audioCtx ? audioCtx.sampleRate : 48000;
      if (scriptNode) scriptNode.disconnect();
      if (mediaStream) mediaStream.getTracks().forEach(t => t.stop());
      if (audioCtx) await audioCtx.close();

      let totalLen = recordedChunks.reduce((acc, c) => acc + c.length, 0);
      let merged = new Float32Array(totalLen);
      let offset = 0;
      for (const chunk of recordedChunks) {
        merged.set(chunk, offset);
        offset += chunk.length;
      }

      const processed = downsampleAndNormalize(merged, sampleRate, 16000);
      if (processed.peak < 0.001) {
        statusEl.textContent = "Mic captured 0 volume — check Windows default microphone device.";
        return;
      }

      const wavBlob = encodeWAV(processed.data, 16000);

      try {
        const resp = await fetch("/api/stt", {
          method: "POST",
          headers: { "Content-Type": "audio/wav" },
          body: wavBlob
        });
        const data = await resp.json();
        if (data.text && data.text.trim()) {
          inputEl.value = data.text.trim();
          statusEl.textContent = "Heard: " + data.text.trim();
          sendCommand();
        } else if (data.error) {
          statusEl.textContent = "STT Backend Error: " + data.error;
        } else {
          statusEl.textContent = "No words recognized. Speak clearly for 2+ seconds.";
        }
      } catch (err) {
        statusEl.textContent = "STT Error: " + err;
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
          outputEl.textContent = st.logs.join("\\n");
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

  async function toggleLang() {
    langMode = langMode === "hinglish" ? "en" : "hinglish";
    document.getElementById("langBtn").textContent =
      langMode === "hinglish" ? "Mode: Hinglish" : "Mode: Simple English";
    await fetch("/api/lang", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({lang: langMode})
    });
  }

  async function sendCommand() {
    const cmd = inputEl.value.trim();
    if (!cmd) return;
    stopPolling();
    inputEl.value = "";
    safetyGate.classList.remove("active");
    outputEl.textContent = "";
    runBtn.disabled = true;
    statusEl.textContent = "Processing...";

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
      statusEl.textContent = "Streaming local response...";
      let fullReply = "";
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        const piece = decoder.decode(value, {stream: true});
        fullReply += piece;
        outputEl.textContent = fullReply;
        outputEl.scrollTop = outputEl.scrollHeight;
      }
      statusEl.textContent = "Ready · Local Model: qwen2.5:3b + Faster-Whisper STT";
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
                    beam_size=1,
                    vad_filter=False,
                    initial_prompt="Hindi, English, Hinglish voice commands like MS Dhoni kaun hai, Who is Virat Kohli, search Python.",
                )
                transcript = " ".join(seg.text.strip() for seg in segments).strip()
                print(f"[STT] Transcript: '{transcript}'", flush=True)
                self._send_json({"text": transcript})
            except Exception as exc:
                print(f"[STT] Error: {exc}", flush=True)
                self._send_json({"text": "", "error": str(exc)}, status=500)
            return

        raw_body = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(raw_body)

        if self.path == "/api/lang":
            with STATE_LOCK:
                STATE["lang"] = data.get("lang", "hinglish")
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
            elif lower.startswith("open "):
                target = cmd[5:].strip()
                subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._send_json({"text": f"Opened '{target}' cleanly.", "status": "Action executed."})
            elif lower.startswith("organize "):
                folder = Path(cmd[9:].strip()).expanduser().resolve()
                self._send_json({
                    "text": f"Safety check passed for {folder}. Run 'organize {folder}' in terminal to review per-file move list.",
                    "status": "Ready"
                })
            return

        if self.path == "/api/run":
            cmd = data.get("cmd", "").strip()
            lower = cmd.lower()
            brain = NovaMemoryBrain()

            if lower.startswith(("do ", "open ", "organize ")):
                with STATE_LOCK:
                    STATE["pending_action"] = cmd
                self._send_json({
                    "type": "safety",
                    "message": f"Safety Gate: Allow NOVA to execute '{cmd}'?"
                })
                return

            if lower.startswith("files "):
                self._send_json({"text": inspect_folder(cmd[6:].strip()), "status": "Folder inspected."})
                return

            if lower.startswith("teach "):
                rule = cmd[6:].strip()
                brain.remember_correction("HUD preference", rule)
                self._send_json({"text": f"Saved permanent rule: {rule}", "status": "Memory updated."})
                return

            if lower == "memory":
                rules = brain.list_rules()
                txt = "No saved rules yet." if not rules else "\n".join(
                    f"#{r['id']} ({r['category']}): {r['rule']}" for r in rules
                )
                self._send_json({"text": txt, "status": "Memory loaded."})
                return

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

            try:
                web_results = None
                question = cmd
                if lower.startswith("search "):
                    q = cmd[7:].strip()
                    web_results = free_web_search(q)
                    question = f"Answer clearly using these live search results: {q}"
                elif needs_live_search(cmd):
                    web_results = free_web_search(cmd)

                rules = brain.recall_relevant_rules(question)
                context_parts = []
                if rules:
                    rules_text = "\n".join(f"- {r['rule']}" for r in rules)
                    context_parts.append(f"USER'S LEARNED PREFERENCES:\n{rules_text}")
                if web_results:
                    context_parts.append(f"LIVE WEB SEARCH RESULTS:\n{web_results}")

                with STATE_LOCK:
                    lang_mode = STATE["lang"]

                lang_instruction = (
                    "Explain in simple, friendly Hinglish (Hindi + English mix) using short numbered steps (1, 2, 3)."
                    if lang_mode == "hinglish"
                    else "Explain in clear, simple beginner-friendly English using short numbered steps (1, 2, 3)."
                )

                system_prompt = (
                    f"You are NOVA (Neural Open Virtual Assistant), a calm Linux Desktop AI agent.\n"
                    f"{lang_instruction}\n"
                    "When LIVE WEB SEARCH RESULTS are provided, use them directly for accurate facts."
                )

                full_msg = "\n\n".join(context_parts + [f"USER REQUEST: {question}"])
                payload = {
                    "model": BRAIN_MODEL,
                    "stream": True,
                    "options": {"num_ctx": 2048, "temperature": 0.25},
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": full_msg},
                    ],
                }

                with requests.post(OLLAMA_CHAT_URL, json=payload, stream=True, timeout=120) as resp:
                    resp.raise_for_status()
                    for line in resp.iter_lines():
                        if client_disconnected or not line:
                            continue
                        chunk = json.loads(line.decode("utf-8"))
                        token = chunk.get("message", {}).get("content", "")
                        if token:
                            send_chunk(token)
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
                [exe, f"--app={url}", "--window-size=840,580"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
    if shutil.which("cmd.exe"):
        subprocess.Popen(["cmd.exe", "/c", "start", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    server = ThreadingHTTPServer(("0.0.0.0", HUD_PORT), NovaHUDHandler)
    url = f"http://127.0.0.1:{HUD_PORT}"
    print(f"NOVA Phase 5 Desktop HUD live at {url} (Keep this terminal open while using HUD)")
    threading.Timer(0.4, launch_windows_app_window, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping NOVA HUD...")
        server.shutdown()


if __name__ == "__main__":
    main()