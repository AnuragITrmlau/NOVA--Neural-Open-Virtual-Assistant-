"""
NOVA Phase 11.1 Desktop HUD (Smart LLM Intent Router + RapidOCR Screen Reader + System Controls)
Run: python3 nova_hud.py
"""
import base64
import ctypes
import gc
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import wave
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
import numpy as np
import requests

from memory_brain import DB_LOCK, DB_PATH as BRAIN_DB_PATH, NovaMemoryBrain, open_db
from tools_os import (
    execute_folder_organization,
    free_web_search,
    inspect_folder,
    plan_folder_organization,
)
from agent_browser import run_multi_step_task, STATUS_FILE
from file_rag import normalize_to_wsl_path, read_target_context
from win_bridge import (
    get_windows_clipboard,
    capture_screen_ocr,
    control_windows_system,
    register_windows_alarm,
    resolve_windows_launch_target,
    launch_resolved_target,
    launch_on_windows,
    unload_idle_ocr,
    POWERSHELL_EXE,
)

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
OLLAMA_GEN_URL = "http://localhost:11434/api/generate"
BRAIN_MODEL = "qwen2.5:3b"
OLLAMA_NUM_CTX = 2048
OLLAMA_GROUNDED_NUM_CTX = 3072
OLLAMA_NUM_THREAD = 4
OLLAMA_KEEP_ALIVE = "5m"
HUD_PORT = 7860
HUD_TOKEN = secrets.token_urlsafe(32)
ALLOWED_HOSTS = {f"127.0.0.1:{HUD_PORT}", f"localhost:{HUD_PORT}"}
ALLOWED_ORIGINS = {f"http://127.0.0.1:{HUD_PORT}", f"http://localhost:{HUD_PORT}"}
MAX_STT_BYTES = 10 * 1024 * 1024  # 10 MB max WAV upload
MAX_JSON_BYTES = 64 * 1024        # 64 KB max JSON command body
DB_PATH = str(BRAIN_DB_PATH)
WHISPER_MODEL_NAME = "base"
IDLE_MODEL_TIMEOUT_SEC = 90.0
MAX_REMINDER_SECONDS = 365 * 24 * 3600  # 365 days max

STATE = {
    "lang": "auto",  # auto | hinglish | en | hi
    "pending_action": None,
    "pending_gate_id": None,
    "due_alerts": [],
}
STATE_LOCK = threading.Lock()
WHISPER_MODEL = None
WHISPER_LAST_USED: float = 0.0
WHISPER_LOCK = threading.RLock()


def _stage_pending_action(action_payload: dict) -> str:
    gate_id = secrets.token_hex(16)
    with STATE_LOCK:
        STATE["pending_action"] = action_payload
        STATE["pending_gate_id"] = gate_id
    return gate_id


def _clear_pending_action() -> None:
    with STATE_LOCK:
        STATE["pending_action"] = None
        STATE["pending_gate_id"] = None


def init_conversation_db():
    with DB_LOCK, open_db(DB_PATH) as conn:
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
        conn.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task TEXT NOT NULL,
                due_epoch REAL NOT NULL,
                due_label TEXT NOT NULL,
                fired INTEGER DEFAULT 0
            )
        """)
        conn.commit()


def save_chat_turn(role: str, content: str):
    with DB_LOCK, open_db(DB_PATH) as conn:
        conn.execute("INSERT INTO chat_history (role, content) VALUES (?, ?)", (role, content))
        conn.commit()


def get_recent_chat(limit: int = 8) -> list[dict]:
    with DB_LOCK, open_db(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT role, content FROM chat_history ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [{"role": r[0], "content": r[1]} for r in reversed(rows)]


def get_all_memorized_facts(limit: int = 20) -> list[str]:
    with DB_LOCK, open_db(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT fact FROM user_facts ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [r[0] for r in rows]


def save_memorized_fact(fact: str):
    clean = fact.strip()
    if len(clean) < 4:
        return
    with DB_LOCK, open_db(DB_PATH) as conn:
        conn.execute("INSERT OR IGNORE INTO user_facts (fact) VALUES (?)", (clean,))
        conn.commit()


_LLM_ROUTER_HINT_RE = re.compile(
    r"(?:\.(?:py|js)\b|\b(?:screen|display|battery|wifi|wi-fi|volume|mute|unmute|"
    r"screenshot|open|launch|start|khol\w*|chalu|clipboard|remind\w*|alarm|timer|schedule|"
    r"file|pdf|docx|folder)\b)",
    re.IGNORECASE,
)

_CONCEPTUAL_QUESTION_RE = re.compile(
    r"^(?:how\s+(?:to|do\s+i|can\s+i|does)|why\s+(?:does|do|is|are)|what\s+is\s+the\s+difference|"
    r"explain\s+(?:how|why|what)|write\s+(?:a\s+)?(?:python|js|javascript|bash|powershell|code|script|function)|"
    r"create\s+(?:a\s+)?(?:script|program|function))\b",
    re.IGNORECASE,
)


def should_invoke_llm_classifier(cmd: str) -> bool:
    s = cmd.strip()
    if not s or len(s) > 220 or "\n" in s:
        return False
    if _CONCEPTUAL_QUESTION_RE.match(s):
        return False
    return bool(_LLM_ROUTER_HINT_RE.search(s))


def classify_intent_with_llm(cmd: str) -> dict:
    """
    Uses qwen2.5:3b with structured system/user messages and strict guardrails
    to classify natural desktop commands without hijacking coding or conceptual questions.
    """
    if not should_invoke_llm_classifier(cmd):
        return {"tool": "chat"}

    system_msg = (
        "You are an intent router for NOVA, a local Windows + WSL2 desktop assistant.\n"
        "Classify the user's message into ONE JSON object with keys: "
        '"tool", "action", "target", "query", "duration_seconds", "task".\n'
        "Available tools:\n"
        '1. "screen_ocr" -> User wants NOVA to inspect/read/summarize/debug their LIVE display right now.\n'
        '2. "system" -> User wants to control or check THIS PC\'s hardware. Set "action" to one of: '
        '"battery", "wifi", "volume_up", "volume_down", "volume_mute", "screenshot".\n'
        '3. "open_app" -> User wants to launch an installed Windows app or website right now. Set "target" to the app/domain name.\n'
        '4. "clipboard" -> User wants NOVA to read/summarize/explain text currently copied in their Windows clipboard.\n'
        '5. "reminder" -> User wants to set a timer/reminder with a clear relative duration. Set integer "duration_seconds" and string "task".\n'
        '6. "file_qa" -> User wants NOVA to read/summarize/analyze a specific local file path they named. Set "target" to the exact file path and "query" to their question.\n'
        '7. "chat" -> Coding request, how-to question, troubleshooting question, general knowledge, or reminder/file request missing a duration or file path.\n\n'
        "CRITICAL GUARDRAILS:\n"
        '- If the user asks HOW to do something in code/OS (e.g. "how to open a port", "how to read clipboard in JS", '
        '"write a python script to take a screenshot", "why does wifi disconnect", "how to mute slack"), ALWAYS return {"tool": "chat"}.\n'
        "- Never invent a file path or reminder duration if the user did not state one; return {\"tool\": \"chat\"} instead.\n"
        "- Return ONLY valid JSON."
    )
    try:
        res = requests.post(
            OLLAMA_CHAT_URL,
            json={
                "model": BRAIN_MODEL,
                "messages": [
                    {"role": "system", "content": system_msg},
                    {"role": "user", "content": cmd},
                ],
                "format": "json",
                "stream": False,
                "keep_alive": OLLAMA_KEEP_ALIVE,
                "options": {
                    "temperature": 0.0,
                    "num_ctx": OLLAMA_NUM_CTX,
                    "num_thread": OLLAMA_NUM_THREAD,
                    "num_predict": 60,
                },
            },
            timeout=15,
        )
        raw_content = res.json().get("message", {}).get("content", "{}")
        parsed = json.loads(raw_content)
        if isinstance(parsed, dict) and parsed.get("tool"):
            return parsed
    except Exception:
        pass
    return {"tool": "chat"}


def create_reminder_from_seconds(total_seconds: int, task: str) -> str:
    clean_task = (task or "").strip().rstrip(".!?")
    if total_seconds <= 0 or not clean_task:
        return "Specify a valid duration and task, e.g. 'remind me in 15 minutes to push code'."
    if total_seconds > MAX_REMINDER_SECONDS:
        return "Reminder duration cannot exceed 365 days."

    due_dt = datetime.now() + timedelta(seconds=int(total_seconds))
    due_epoch = due_dt.timestamp()
    due_label = (
        due_dt.strftime("%Y-%m-%d %I:%M:%S %p")
        if total_seconds >= 86400
        else due_dt.strftime("%I:%M:%S %p")
    )

    with DB_LOCK, open_db(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO reminders (task, due_epoch, due_label, fired) VALUES (?, ?, ?, 0)",
            (clean_task, due_epoch, due_label),
        )
        conn.commit()
    return f"Reminder set for {due_label}: {clean_task}"


def _unit_to_seconds(amount: int, unit: str) -> int:
    u = unit.lower()
    if u.startswith("sec"):
        return amount
    if u.startswith("min"):
        return amount * 60
    if u.startswith(("hr", "hour")):
        return amount * 3600
    if u.startswith("day"):
        return amount * 86400
    return amount * 60


def parse_alarm_time_spec(cmd: str) -> dict | None:
    """
    Parse absolute-time alarm/wake-up commands.
    Returns {"epoch": float, "label": str, "task": str, "dt": datetime} or None.
    Handles: "set alarm at 4:20 pm", "schedule an alarm for 7 am tomorrow",
             "wake me up at 7:30 am", "alarm at 9 pm today".
    """
    s = cmd.strip()
    # Must match an alarm/wake keyword
    alarm_m = re.match(
        r"^(?:(?:please|can\s+you|could\s+you|nova)\s+)?"
        r"(?:(?:schedule|set|create|add)\s+(?:an?\s+)?)?"
        r"(?:alarm|alert|wake(?:\s+me)?(?:\s+up)?)"
        r"(?:\s+(?:for|at))?\s+(.+)$",
        s, re.IGNORECASE,
    )
    if not alarm_m:
        return None
    rest = alarm_m.group(1).strip()
    # Optional task after "to"/"for"/"that"
    task_m = re.search(r"\s+(?:to|for|that)\s+(.+)$", rest, re.IGNORECASE)
    task = task_m.group(1).strip() if task_m else "Alarm"
    time_str = rest[:task_m.start()].strip() if task_m else rest
    # Day modifier
    is_tomorrow = bool(re.search(r"\btomorrow\b", time_str, re.IGNORECASE))
    # Parse HH[:MM] am/pm
    time_m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", time_str, re.IGNORECASE)
    if not time_m:
        return None
    hour = int(time_m.group(1))
    minute = int(time_m.group(2) or 0)
    meridiem = time_m.group(3).lower()
    if meridiem == "pm" and hour != 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if is_tomorrow:
        target += timedelta(days=1)
    elif target <= now:
        target += timedelta(days=1)
    if target <= now:
        return None
    label = target.strftime("%I:%M %p, %a %b %d")
    return {"epoch": target.timestamp(), "label": label, "task": task, "dt": target}


def parse_reminder_spec(cmd: str) -> dict | None:
    s = cmd.strip()
    patterns = [
        # "remind me in 15 minutes to push code"
        (
            r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?remind\s+me\s+in\s+(\d+)\s*"
            r"(sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days)\s+(?:to\s+|for\s+|that\s+)?(.+)$",
            (1, 2, 3),
        ),
        # "remind me to buy milk in 10 minutes"
        (
            r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?remind\s+me\s+(?:to\s+|about\s+)(.+?)\s+in\s+(\d+)\s*"
            r"(sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days)[.!?]*$",
            (2, 3, 1),
        ),
        # "set a reminder for 10 minutes to stretch"
        (
            r"^(?:please\s+|can\s+you\s+)?set\s+(?:a\s+)?reminder\s+(?:for|in)\s+(\d+)\s*"
            r"(sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days)\s+(?:to\s+|for\s+)?(.+)$",
            (1, 2, 3),
        ),
    ]
    for pat, (amt_idx, unit_idx, task_idx) in patterns:
        m = re.match(pat, s, re.IGNORECASE)
        if m:
            amount = int(m.group(amt_idx))
            unit = m.group(unit_idx)
            task = m.group(task_idx).strip()
            total_sec = _unit_to_seconds(amount, unit)
            return {"seconds": total_sec, "task": task}
    return None


def parse_and_create_reminder(cmd: str) -> str | None:
    spec = parse_reminder_spec(cmd)
    if not spec:
        return None
    return create_reminder_from_seconds(spec["seconds"], spec["task"])


def list_active_reminders() -> str:
    with DB_LOCK, open_db(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT task, due_label FROM reminders WHERE fired = 0 ORDER BY due_epoch ASC"
        ).fetchall()
    if not rows:
        return "No active reminders right now."
    return "Active Reminders:\n" + "\n".join(f"• {r[1]} — {r[0]}" for r in rows)


def _trigger_windows_balloon(title: str, body: str):
    if not os.path.exists(POWERSHELL_EXE):
        return
    title_b64 = base64.b64encode(title.encode("utf-8")).decode("ascii")
    body_b64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
    ps_cmd = (
        "$ProgressPreference = 'SilentlyContinue'; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        f"$t = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{title_b64}')); "
        f"$b = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{body_b64}')); "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(7000, $t, $b, [System.Windows.Forms.ToolTipIcon]::Info); "
        "Start-Sleep -Seconds 7; $n.Dispose()"
    )
    encoded_cmd = base64.b64encode(ps_cmd.encode("utf-16le")).decode("ascii")
    try:
        subprocess.Popen(
            [POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-EncodedCommand", encoded_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def reminder_watcher_loop():
    while True:
        try:
            now_ts = time.time()
            fired_tasks = []
            with DB_LOCK, open_db(DB_PATH) as conn:
                due_rows = conn.execute(
                    "SELECT id, task, due_label FROM reminders WHERE fired = 0 AND due_epoch <= ?",
                    (now_ts,),
                ).fetchall()
                if due_rows:
                    for rid, task, due_label in due_rows:
                        conn.execute("UPDATE reminders SET fired = 1 WHERE id = ?", (rid,))
                        fired_tasks.append((task, due_label))
                    conn.commit()
            for task, due_label in fired_tasks:
                msg = f"Reminder ({due_label}): {task}"
                print(f"[Reminder] Fired: {msg}", flush=True)
                with STATE_LOCK:
                    STATE["due_alerts"].append(msg)
                threading.Thread(
                    target=_trigger_windows_balloon,
                    args=("NOVA Reminder", task),
                    daemon=True,
                ).start()
        except Exception:
            pass
        time.sleep(2)


def auto_memorize_background(user_msg: str):
    q = user_msg.strip()
    if len(q.split()) < 4 or q.endswith("?") or re.match(r"^(what|who|how|why|when|where|tell me|explain|read|summarize|clipboard|open|launch|remind|look|screen|can you|please|kya|kaun|kaise)\b", q, re.I):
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
                "keep_alive": OLLAMA_KEEP_ALIVE,
                "options": {
                    "temperature": 0.0,
                    "num_ctx": OLLAMA_NUM_CTX,
                    "num_thread": OLLAMA_NUM_THREAD,
                    "num_predict": 60,
                },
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
                "keep_alive": OLLAMA_KEEP_ALIVE,
                "options": {
                    "temperature": 0.0,
                    "num_ctx": OLLAMA_NUM_CTX,
                    "num_thread": OLLAMA_NUM_THREAD,
                    "num_predict": 50,
                },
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


_NON_APP_OPEN_TARGETS = re.compile(
    r"^(?:what|why|how|who|when|where|kya|kaun|kaise|"
    r"source\b|closed\s+source|over$|up$|a\s+|an\s+|"
    r"pad\b|timer\b|port\b|pr\b|pull\s+request|issue\b|discussion\b|question\b|account\b)",
    re.IGNORECASE,
)


def _is_plausible_app_target(target: str) -> bool:
    t = target.strip()
    if not t:
        return False
    words = t.split()
    if len(words) > 4:
        return False
    if re.search(r"\b(?:and|then|aur)\b", t, re.IGNORECASE):
        return False
    if _NON_APP_OPEN_TARGETS.match(t):
        return False
    return True


def extract_windows_open_target(cmd: str) -> str | None:
    s = cmd.strip().rstrip(".!?")
    if _CONCEPTUAL_QUESTION_RE.match(s):
        return None
    m = re.match(
        r"^(?:(?:hey\s+nova|nova|please|kindly|can\s+you|could\s+you|will\s+you|just)\s+)*"
        r"(?:open|launch|start)\s+(?:the\s+|my\s+)?(.+?)(?:\s+(?:app|application|program|window|for\s+me))?$",
        s,
        re.I,
    )
    if m:
        target = m.group(1).strip()
        if _is_plausible_app_target(target):
            return target

    m_hi = re.match(
        r"^(?:(?:nova|bhai|yaar|zara|ek\s+kaam\s+kar|please)\s+)*(.+?)\s+"
        r"(?:kholo|khol\s+do|khol\s+de|open\s+karo|open\s+kar\s+do|open\s+kar|launch\s+karo|chalu\s+karo|start\s+karo)$",
        s,
        re.I,
    )
    if m_hi:
        target = m_hi.group(1).strip()
        if _is_plausible_app_target(target):
            return target

    return None


def detect_natural_browser_command(cmd: str) -> tuple[str, str] | None:
    s = cmd.strip().rstrip(".!?")
    if _CONCEPTUAL_QUESTION_RE.match(s):
        return None
    m = re.match(
        r"^(?:(?:hey\s+nova|nova|please|kindly|can\s+you|could\s+you)\s+)*"
        r"(?:find|search(?:\s+for)?|look\s+up)\s+(.+?)\s+(?:on|in)\s+"
        r"((?:https?://)?[a-zA-Z0-9.-]+\.(?:com|in|org|io|net|ai|edu|gov|uk|dev|co|app|me)(?:\.[a-zA-Z]{2})?)$",
        s,
        re.IGNORECASE,
    )
    if m:
        target_query = m.group(1).strip()
        domain = m.group(2).strip().lower()
        url = domain if domain.startswith(("http://", "https://")) else f"https://{domain}"
        return url, f"Search for {target_query}"
    return None


def _looks_like_real_path_token(raw_token: str, was_quoted: bool) -> bool:
    clean = raw_token.strip()
    if not clean or clean.lower() in ("clipboard", "screen", "display", "monitor", "my", "the", "this", "that", "what", "it"):
        return False
    has_path_shape = (
        any(sep in clean for sep in ("/", "\\", "~", ":"))
        or bool(re.search(r"\.[a-zA-Z0-9]{1,8}$", clean))
    )
    if has_path_shape:
        return True
    try:
        resolved = normalize_to_wsl_path(clean)
        if resolved.exists():
            return True
    except Exception:
        pass
    return was_quoted and ("." in clean or "/" in clean or "\\" in clean)


def parse_file_qa_command(cmd: str) -> tuple[str, str] | None:
    m = re.match(
        r"^(?:(?:please|kindly|can\s+you|could\s+you)\s+)?(read|summarize|analyze)\s+(\"[^\"]+\"|'[^']+'|\S+)(?:\s+(.*))?$",
        cmd.strip(),
        re.I,
    )
    if not m:
        return None
    action = m.group(1).lower()
    raw_token = m.group(2).strip()
    was_quoted = (raw_token.startswith('"') and raw_token.endswith('"')) or (
        raw_token.startswith("'") and raw_token.endswith("'")
    )
    raw_path = raw_token.strip('"').strip("'")
    if not _looks_like_real_path_token(raw_path, was_quoted):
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
    s = cmd.strip()
    if _CONCEPTUAL_QUESTION_RE.match(s):
        return None
    if re.search(r"\bclipboard\s+(?:manager|managers|history|api|feature|shortcut|shortcuts|in\s+\w+)\b", s, re.I):
        return None
    if re.match(r"^(?:my\s+|the\s+)?clipboard[.!?]*$", s, re.I):
        return "Summarize or explain the copied clipboard content clearly."
    m = re.match(
        r"^(?:(?:please|kindly|can\s+you|could\s+you)\s+)?"
        r"(?:read|summarize|explain|analyze|check|inspect|what(?:'s|\s+is)\s+(?:in|on))\s+"
        r"(?:my\s+|the\s+)?clipboard(?:\s+(.*))?$",
        s,
        re.I,
    )
    if not m:
        return None
    q = (m.group(1) or "").strip()
    return q if q else "Summarize or explain the copied clipboard content clearly."


def parse_screen_ocr_command(cmd: str) -> str | None:
    low = cmd.strip().lower().rstrip(".!?")
    if _CONCEPTUAL_QUESTION_RE.match(low):
        return None
    if re.search(r"\b(?:write|create|generate)\s+(?:a\s+)?(?:python|code|script|program|function)\b", low):
        return None
    if re.search(r"\b(?:screen|display|monitor)\b", low) and re.search(
        r"\b(?:look|see|read|scan|check|analyze|explain|summarize|summary|describe|tell|transcribe|fix|what|whats|kya|dekho|dekh|padho|batao)\b",
        low,
    ):
        return (
            "Examine the extracted screen OCR text and answer in crisp bullet points. "
            "List exact visible window titles, browser tabs, key on-screen text/values, and any errors or warnings verbatim "
            f"(never invent unseen UI elements). User request: {cmd}"
        )
    return None


def parse_system_control_command(cmd: str) -> str | None:
    low = cmd.strip().lower().rstrip(".!?")
    if not low or len(low.split()) > 9:
        return None
    if _CONCEPTUAL_QUESTION_RE.match(low):
        return None
    if re.search(
        r"\b(?:python|script|code|program|function|slack|discord|teams|zoom|linux|ubuntu|chemistry|lithium|javascript|browser|tab)\b",
        low,
    ):
        return None

    if re.search(r"\b(?:volume\s+up|increase\s+volume|turn\s+up\s+(?:the\s+)?volume|louder|volume\s+badhao|awaaz\s+badhao)\b", low):
        return "volume_up"
    if re.search(r"\b(?:volume\s+down|decrease\s+volume|turn\s+down\s+(?:the\s+)?volume|quieter|volume\s+kam|awaaz\s+kam)\b", low):
        return "volume_down"
    if re.match(
        r"^(?:(?:please|can\s+you)\s+)?(?:mute|unmute|toggle\s+mute|volume\s+mute)(?:\s+(?:my\s+|the\s+)?(?:audio|sound|volume|pc|system|speakers?))?$",
        low,
    ) or re.search(r"\b(?:mute|unmute)\s+(?:my\s+|the\s+)?(?:volume|audio|sound|speakers?|pc)\b", low):
        return "volume_mute"
    if re.match(
        r"^(?:(?:please|can\s+you)\s+)?(?:(?:what(?:'s|\s+is)\s+(?:my\s+|the\s+)?)|(?:check|show|get|tell\s+me)\s+(?:my\s+|the\s+)?)?"
        r"(?:battery(?:\s+(?:level|percentage|status|percent|charge|left))?|charging\s+status|charge\s+left|battery\s+kitni(?:\s+hai)?|kitni\s+battery(?:\s+hai)?)$",
        low,
    ):
        return "battery"
    if re.match(
        r"^(?:(?:please|can\s+you)\s+)?(?:(?:what(?:'s|\s+is)\s+(?:my\s+|the\s+)?)|(?:check|show|get|tell\s+me)\s+(?:my\s+|the\s+)?)?"
        r"(?:wifi|wi-fi|internet\s+status|network\s+status)(?:\s+(?:status|connection|ssid|signal))?$",
        low,
    ):
        return "wifi"
    if re.match(
        r"^(?:(?:please|can\s+you)\s+)?(?:take\s+(?:a\s+)?screenshot|screenshot(?:\s+(?:now|le\s+lo|lo|karo))?|capture\s+(?:my\s+|the\s+)?screen|take\s+a\s+snap)$",
        low,
    ):
        return "screenshot"
    return None


def _parse_deterministic_clause(clause: str) -> dict | None:
    c = clause.strip()
    if not c:
        return None
    low = c.lower().rstrip(".!?")

    if low in ("system status", "health", "check system", "ram status"):
        return {"kind": "health"}
    if low in ("reminders", "show reminders", "my reminders"):
        return {"kind": "list_reminders"}

    alarm_spec = parse_alarm_time_spec(c)
    if alarm_spec:
        return {"kind": "alarm", "epoch": alarm_spec["epoch"], "label": alarm_spec["label"],
                "task": alarm_spec["task"], "dt": alarm_spec["dt"]}

    rem_spec = parse_reminder_spec(c)
    if rem_spec:
        return {"kind": "reminder", "seconds": rem_spec["seconds"], "task": rem_spec["task"]}

    nb = detect_natural_browser_command(c)
    if nb:
        return {"kind": "browser", "url": nb[0], "goal": nb[1]}

    if low.startswith("do "):
        parts = c.split(" ", 2)
        if len(parts) >= 3 and parts[1].strip() and parts[2].strip():
            raw_u = parts[1].strip()
            url_arg = raw_u if raw_u.startswith(("http://", "https://")) else f"https://{raw_u}"
            return {"kind": "browser", "url": url_arg, "goal": parts[2].strip()}

    if low.startswith("organize ") and c[9:].strip():
        return {"kind": "organize", "folder": c[9:].strip()}

    if low.startswith("files ") and c[6:].strip():
        return {"kind": "files", "folder": c[6:].strip()}

    scr = parse_screen_ocr_command(c)
    if scr is not None:
        return {"kind": "screen_ocr", "query": scr}

    sc = parse_system_control_command(c)
    if sc is not None:
        return {"kind": "sys_ctrl", "action": sc}

    ot = extract_windows_open_target(c)
    if ot is not None:
        return {"kind": "open", "target": ot}

    cq = parse_clipboard_command(c)
    if cq is not None:
        return {"kind": "clipboard", "query": cq}

    fq = parse_file_qa_command(c)
    if fq is not None:
        return {"kind": "file_qa", "path": fq[0], "query": fq[1]}

    return None


_COMPOUND_CONJ_RE = re.compile(r"\s+(?:and\s+then|and|then|aur)\s+", re.IGNORECASE)


def _find_conjunction_spans_outside_quotes(text: str) -> list[tuple[int, int]]:
    in_single = False
    in_double = False
    masked = []
    for ch in text:
        if ch == "'" and not in_double:
            in_single = not in_single
            masked.append(" ")
        elif ch == '"' and not in_single:
            in_double = not in_double
            masked.append(" ")
        elif in_single or in_double:
            masked.append("_")
        else:
            masked.append(ch)
    masked_str = "".join(masked)
    return [m.span() for m in _COMPOUND_CONJ_RE.finditer(masked_str)]


def parse_compound_or_single_intents(cmd: str) -> list[dict] | None:
    """
    Splits multi-clause commands on 'and / then / aur' outside quotes when every clause
    resolves to a recognized desktop tool intent, or falls back to single-clause parsing.
    """
    spans = _find_conjunction_spans_outside_quotes(cmd)
    if spans:
        # 1. Try full multi-clause split (e.g. "volume up and mute", "check battery and check wifi and open chrome")
        parts = []
        last_idx = 0
        for start, end in spans:
            parts.append(cmd[last_idx:start].strip())
            last_idx = end
        parts.append(cmd[last_idx:].strip())

        if 2 <= len(parts) <= 4:
            parsed_all = [_parse_deterministic_clause(p) for p in parts]
            if all(p is not None for p in parsed_all):
                return [p for p in parsed_all if p is not None]

        # 2. Try 2-way split from right (e.g. "read clipboard and explain error and open vs code")
        for start, end in reversed(spans):
            left_intent = _parse_deterministic_clause(cmd[:start])
            right_intent = _parse_deterministic_clause(cmd[end:])
            if left_intent is not None and right_intent is not None:
                return [left_intent, right_intent]

    single = _parse_deterministic_clause(cmd)
    return [single] if single is not None else None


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
    """
    Cleans voice-only Whisper transcripts (adjacent spoken stutter deduplication + tech term normalization).
    Never run this on typed keyboard input so code, semicolons, and file paths stay intact.
    """
    if not text:
        return ""
    # Collapse only immediate back-to-back spoken phrase repetitions (1 to 6 words)
    cleaned = re.sub(
        r"\b([a-zA-Z0-9]+(?:\s+[a-zA-Z0-9]+){0,5})(?:\s*[,;.]?\s+\1\b)+",
        r"\1",
        text,
        flags=re.IGNORECASE,
    )

    replacements = [
        (r"\b(?:niden|ninn|n8n|n\s*eight\s*n|n\s*8\s*n|an\s*8\s*n)\b", "n8n"),
        (r"\bfast\s*api\b", "FastAPI"),
        (r"\bwsl\s*(?:two|2)\b", "WSL2"),
        (r"\bo\s*llama\b", "Ollama"),
        (r"\bsql\s*lite\b", "SQLite"),
        (r"\bsuper\s*base\b", "Supabase"),
        (r"\bnext\s*js\b", "Next.js"),
        (r"\bms\s*dhoni\b", "MS Dhoni"),
        (r"\bvs\s*code\b", "vs code"),
        (r"\banti[\s\-]*gravity\b", "antigravity"),
        (r"\bscree+n\b", "screen"),
    ]
    for pattern, repl in replacements:
        cleaned = re.sub(pattern, repl, cleaned, flags=re.IGNORECASE)
    return cleaned.strip().rstrip(".")


def release_native_heap() -> bool:
    """Force Python GC and glibc malloc_trim(0) so freed C++/ONNX/CTranslate2 arenas return to WSL2."""
    gc.collect()
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
        return True
    except Exception:
        return False


def get_whisper_model():
    global WHISPER_MODEL, WHISPER_LAST_USED
    with WHISPER_LOCK:
        if WHISPER_MODEL is None:
            from faster_whisper import WhisperModel
            print(f"Loading Faster-Whisper '{WHISPER_MODEL_NAME}' multilingual model on CPU...", flush=True)
            try:
                WHISPER_MODEL = WhisperModel(
                    WHISPER_MODEL_NAME,
                    device="cpu",
                    compute_type="int8",
                    local_files_only=True,
                )
            except Exception:
                WHISPER_MODEL = WhisperModel(
                    WHISPER_MODEL_NAME,
                    device="cpu",
                    compute_type="int8",
                    local_files_only=False,
                )
            print(f"Faster-Whisper '{WHISPER_MODEL_NAME}' model ready.", flush=True)
        WHISPER_LAST_USED = time.time()
        return WHISPER_MODEL


def unload_idle_models(max_idle_sec: float = IDLE_MODEL_TIMEOUT_SEC) -> dict:
    """Unload Whisper and RapidOCR when idle >= max_idle_sec and return native heap to WSL2."""
    global WHISPER_MODEL
    unloaded_whisper = False
    if WHISPER_MODEL is not None and WHISPER_LOCK.acquire(blocking=False):
        try:
            if WHISPER_MODEL is not None and (time.time() - WHISPER_LAST_USED) >= max_idle_sec:
                WHISPER_MODEL = None
                unloaded_whisper = True
        finally:
            WHISPER_LOCK.release()

    unloaded_ocr = unload_idle_ocr(max_idle_sec=max_idle_sec)
    trimmed = False
    if unloaded_whisper or unloaded_ocr:
        trimmed = release_native_heap()
        print(
            f"[RAM Reaper] Unloaded idle models (whisper={unloaded_whisper}, ocr={unloaded_ocr}, malloc_trim={trimmed})",
            flush=True,
        )
    return {"whisper": unloaded_whisper, "ocr": unloaded_ocr, "trimmed": trimmed}


def idle_model_reaper_loop(check_interval_sec: float = 15.0, max_idle_sec: float = IDLE_MODEL_TIMEOUT_SEC):
    while True:
        time.sleep(check_interval_sec)
        try:
            unload_idle_models(max_idle_sec=max_idle_sec)
        except Exception:
            pass


def wav_bytes_to_float32(wav_bytes: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
        audio_int16 = np.frombuffer(frames, dtype=np.int16)
        if wf.getnchannels() > 1:
            audio_int16 = audio_int16.reshape(-1, wf.getnchannels()).mean(axis=1).astype(np.int16)
        return audio_int16.astype(np.float32) / 32768.0


_ACTION_VERB_GUARD_RE = re.compile(
    r"^(?:set|schedule|create|add|open|close|launch|start|stop|kill|turn|check|remind|"
    r"alarm|timer|mute|unmute|volume|take|capture|read|show|organize|files|look|scan|"
    r"wake\s+me|tell\s+me\s+(?:battery|wifi|wifi\s+status))\b",
    re.IGNORECASE,
)


def needs_live_search(query: str) -> bool:
    q = query.lower().strip()
    if len(q.split()) < 2:
        return False
    if _ACTION_VERB_GUARD_RE.match(q):
        return False  # imperative OS command → never route to web search
    code_hints = ("write a python", "write code", "fix this error", "traceback", "script for", "function to")
    if any(c in q for c in code_hints):
        return False
    triggers = (
        "who is", "what is", "kon hai", "kaun hai", "latest news", "current price",
        "price of", "weather in", "cricket score", "release date", "2025", "2026",
        "update on", "tell me about", "ke baare mein", "kya hai", "doing now", "more information"
    )
    return any(t in q for t in triggers)


HUD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>N.O.V.A. &#8212; AGENT OS</title>
<script src="/static/vendor/gsap.min.js"></script>
<script src="/static/vendor/lucide.min.js"></script>
<style>
  :root {
    --bg:        #080B0E;
    --panel:     #0D1319;
    --panel-hi:  #111820;
    --border:    #1C2733;
    --border-hi: #2A3A4D;
    --cyan:      #38BDF8;
    --amber:     #F59E0B;
    --ok:        #10B981;
    --ok-ink:    #052218;
    --danger:    #FB7185;
    --danger-bg: rgba(244,63,94,0.12);
    --danger-b:  rgba(251,113,133,0.36);
    --ink:       #E2E8F0;
    --ink2:      #94A3B8;
    --ink3:      #64748B;
    --mono:      "JetBrains Mono","Cascadia Code",Consolas,monospace;
    --ease:      cubic-bezier(0.22,1,0.36,1);
    --fast:      140ms;
    --med:       220ms;
  }
  *,*::before,*::after { box-sizing:border-box; margin:0; padding:0; }
  body {
    font-family:"Segoe UI",system-ui,sans-serif;
    background:var(--bg); color:var(--ink);
    height:100vh; overflow:hidden;
    display:flex; flex-direction:column; gap:6px; padding:8px 10px;
    -webkit-font-smoothing:antialiased;
  }
  body::before {
    content:''; position:fixed; inset:0; pointer-events:none; z-index:0;
    background:
      radial-gradient(ellipse 60% 40% at 10% 0%,rgba(56,189,248,0.055),transparent 55%),
      radial-gradient(ellipse 50% 35% at 90% 5%,rgba(99,102,241,0.045),transparent 50%);
  }
  button,input,select { font-family:inherit; }
  button:focus-visible,input:focus-visible,select:focus-visible { outline:2px solid var(--cyan); outline-offset:2px; }

  /* NAV BAR */
  .nav-bar {
    display:flex; align-items:center; gap:8px;
    padding:6px 12px; flex-shrink:0;
    background:var(--panel); border:1px solid var(--border); border-radius:2px;
    position:relative; z-index:1;
  }
  .nav-bar::before { content:''; position:absolute; top:3px; left:3px; width:8px; height:8px;
    border-top:1px solid var(--cyan); border-left:1px solid var(--cyan); pointer-events:none; }
  .nav-bar::after  { content:''; position:absolute; bottom:3px; right:3px; width:8px; height:8px;
    border-bottom:1px solid var(--cyan); border-right:1px solid var(--cyan); pointer-events:none; }
  .nav-brand { display:flex; align-items:center; gap:8px; flex-shrink:0; }
  .status-dot { width:6px; height:6px; border-radius:50%; background:var(--ok);
    box-shadow:0 0 6px var(--ok); animation:dotPulse 2.5s ease-in-out infinite; }
  @keyframes dotPulse { 0%,100%{opacity:1;} 50%{opacity:0.5;} }
  .brand-name { font-family:var(--mono); font-size:11px; font-weight:700; letter-spacing:0.16em; color:var(--cyan); text-transform:uppercase; }
  .nav-tabs { display:flex; gap:2px; flex:1; justify-content:center; }
  .nav-tab {
    font-family:var(--mono); font-size:10px; font-weight:600; letter-spacing:0.14em;
    color:var(--ink3); background:transparent; border:1px solid transparent;
    padding:4px 12px; border-radius:2px; cursor:pointer; text-transform:uppercase;
    transition:color var(--fast) var(--ease),border-color var(--fast) var(--ease),background var(--fast) var(--ease);
  }
  .nav-tab:hover { color:var(--ink2); border-color:var(--border); }
  .nav-tab.active { color:var(--cyan); border-color:rgba(56,189,248,0.4); background:rgba(56,189,248,0.07); }
  .nav-right { display:flex; align-items:center; gap:5px; flex-shrink:0; }
  #statusLbl {
    font-family:var(--mono); font-size:10px; font-weight:600; letter-spacing:0.08em;
    color:var(--ok); padding:3px 8px; border:1px solid rgba(16,185,129,0.35); border-radius:2px;
    background:rgba(16,185,129,0.09); white-space:nowrap;
  }
  .ctrl-btn {
    font-family:var(--mono); font-size:10px; font-weight:600; letter-spacing:0.06em;
    color:var(--ink2); background:transparent; border:1px solid var(--border); border-radius:2px;
    padding:4px 8px; cursor:pointer; white-space:nowrap;
    transition:color var(--fast) var(--ease),border-color var(--fast) var(--ease);
  }
  .ctrl-btn:hover { color:var(--ink); border-color:var(--border-hi); }
  .ctrl-btn:active { transform:translateY(1px); }
  .ctrl-btn.active { color:var(--cyan); border-color:rgba(56,189,248,0.45); background:rgba(56,189,248,0.08); }
  .lang-select {
    font-family:var(--mono); font-size:10px; font-weight:600;
    color:var(--ink2); background:var(--panel); border:1px solid var(--border); border-radius:2px;
    padding:4px 6px; cursor:pointer; outline:none;
  }
  .lang-select option { background:#0A1420; color:var(--ink); }
  .lang-select:hover { border-color:var(--border-hi); }
  .nav-clock {
    font-family:var(--mono); font-size:10px; color:var(--ink3);
    letter-spacing:0.06em; font-variant-numeric:tabular-nums; white-space:nowrap; padding-left:4px;
  }

  /* 3-COLUMN MISSION GRID */
  .mission-grid {
    flex:1; min-height:0; display:grid;
    grid-template-columns:270px 1fr 280px; gap:6px;
    position:relative; z-index:1;
  }
  .panel {
    background:var(--panel); border:1px solid var(--border); border-radius:2px;
    display:flex; flex-direction:column; overflow:hidden; position:relative;
  }
  .panel::before { content:''; position:absolute; top:3px; left:3px; width:8px; height:8px;
    border-top:1px solid var(--cyan); border-left:1px solid var(--cyan); pointer-events:none; z-index:2; }
  .panel::after  { content:''; position:absolute; bottom:3px; right:3px; width:8px; height:8px;
    border-bottom:1px solid var(--cyan); border-right:1px solid var(--cyan); pointer-events:none; z-index:2; }
  .section-label {
    font-family:var(--mono); font-size:10px; font-weight:700; letter-spacing:0.14em;
    color:var(--ink3); text-transform:uppercase; padding:7px 10px 6px; border-bottom:1px solid var(--border); flex-shrink:0;
  }

  /* LEFT WING */
  .telem-block { padding:8px 10px; display:flex; flex-direction:column; gap:5px; border-bottom:1px solid var(--border); }
  .telem-row { display:flex; align-items:center; gap:7px; }
  .telem-label { font-family:var(--mono); font-size:10px; font-weight:600; letter-spacing:0.1em;
    color:var(--ink3); text-transform:uppercase; width:72px; flex-shrink:0; }
  .seg-bar { flex:1; height:4px; background:var(--panel-hi); border:1px solid var(--border); border-radius:1px; overflow:hidden; }
  .seg-fill { height:100%; background:var(--cyan); border-radius:1px; }
  .telem-status { width:5px; height:5px; border-radius:50%; background:var(--ok); flex-shrink:0; box-shadow:0 0 4px var(--ok); }
  .directive-block { padding:7px 10px; display:flex; flex-direction:column; gap:4px; flex:1; overflow-y:auto; min-height:0; }
  .directive-block::-webkit-scrollbar { width:4px; }
  .directive-block::-webkit-scrollbar-thumb { background:rgba(56,189,248,0.2); border-radius:1px; }
  .dir-row {
    display:flex; align-items:center; gap:8px; padding:6px 8px;
    background:var(--panel-hi); border:1px solid var(--border); border-radius:2px; cursor:pointer;
    transition:border-color var(--fast) var(--ease),background var(--fast) var(--ease);
  }
  .dir-row:hover { border-color:var(--border-hi); background:rgba(56,189,248,0.05); }
  .dir-row:active { transform:translateY(1px); }
  .dir-icon { color:var(--cyan); flex-shrink:0; }
  .dir-info { min-width:0; }
  .dir-name { font-size:10px; font-weight:700; letter-spacing:0.06em; color:var(--ink2); text-transform:uppercase; }
  .dir-cmd { font-family:var(--mono); font-size:10px; color:var(--ink); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .diag-row { padding:7px 10px; display:flex; flex-direction:column; gap:4px; border-top:1px solid var(--border); flex-shrink:0; }
  .diag-btn {
    font-family:var(--mono); font-size:10px; font-weight:600; letter-spacing:0.08em;
    color:var(--ink2); background:transparent; border:1px solid var(--border); border-radius:2px;
    padding:5px 8px; cursor:pointer; width:100%; text-align:left; display:flex; align-items:center; gap:6px;
    transition:color var(--fast) var(--ease),border-color var(--fast) var(--ease);
  }
  .diag-btn:hover { color:var(--cyan); border-color:rgba(56,189,248,0.4); }
  .diag-btn:active { transform:translateY(1px); }

  /* CENTER STAGE */
  #centerStage { padding:0; }
  .greeting-bar { display:flex; align-items:center; justify-content:space-between; padding:7px 12px; border-bottom:1px solid var(--border); flex-shrink:0; }
  .greeting-title { font-family:var(--mono); font-size:11px; font-weight:700; letter-spacing:0.12em; color:var(--cyan); text-transform:uppercase; }
  .greeting-sub   { font-family:var(--mono); font-size:10px; color:var(--ink3); letter-spacing:0.08em; }

  /* Precision Concentric Radar Core */
  .radar-wrap { position:relative; width:280px; height:280px; flex-shrink:0; align-self:center; margin:10px auto 6px; }
  #radarSvg { position:absolute; top:0; left:0; width:100%; height:100%; }
  #radarSweep { animation:radarSpin 5s linear infinite; transform-origin:140px 140px; }
  @keyframes radarSpin { from{transform:rotate(0deg);} to{transform:rotate(360deg);} }
  #waveCanvas { position:absolute; top:0; left:0; width:100%; height:100%; pointer-events:none; }
  #orbiterStage { position:absolute; top:50%; left:50%; transform:translate(-50%,-50%); pointer-events:none; will-change:transform; }
  #orbiterImg {
    width:110px; height:110px; display:block;
    mask-image:radial-gradient(circle, #000 48%, rgba(0,0,0,0.5) 58%, transparent 70%);
    -webkit-mask-image:radial-gradient(circle, #000 48%, rgba(0,0,0,0.5) 58%, transparent 70%);
    mix-blend-mode:lighten; will-change:filter;
    animation:orbSpin 28s linear infinite, orbBreathe 4.5s ease-in-out infinite;
  }
  @keyframes orbBreathe { 0%,100%{scale:1;} 50%{scale:1.045;} }
  #canvasFallback { display:none; position:absolute; inset:0; align-items:center; justify-content:center; color:var(--ink3); font-size:12px; z-index:3; }

  .chat-label {
    font-family:var(--mono); font-size:10px; font-weight:700; letter-spacing:0.14em; color:var(--ink3);
    text-transform:uppercase; padding:5px 12px 4px; border-top:1px solid var(--border); border-bottom:1px solid var(--border); flex-shrink:0;
  }
  #chatStream { flex:1; min-height:0; overflow-y:auto; padding:8px 12px; display:flex; flex-direction:column; gap:6px; font-size:12.5px; line-height:1.6; color:var(--ink); font-variant-numeric:tabular-nums; }
  #chatStream::-webkit-scrollbar { width:5px; }
  #chatStream::-webkit-scrollbar-track { background:transparent; }
  #chatStream::-webkit-scrollbar-thumb { background:rgba(56,189,248,0.18); border-radius:1px; }
  .msg-card { background:var(--panel-hi); border:1px solid var(--border); border-radius:2px; padding:7px 9px; }
  .msg-badge { font-family:var(--mono); font-size:10px; font-weight:700; letter-spacing:0.08em; margin-bottom:3px; display:flex; align-items:center; justify-content:space-between; }
  .msg-badge.user { color:var(--cyan); }
  .msg-badge.nova { color:var(--amber); }
  .msg-ts { font-size:10px; color:var(--ink3); font-weight:400; }
  .msg-body { font-size:12.5px; line-height:1.6; white-space:pre-wrap; word-wrap:break-word; }
  .msg-body code { background:rgba(56,189,248,0.09); border:1px solid rgba(56,189,248,0.2); padding:1px 5px; font-family:var(--mono); font-size:12px; color:var(--cyan); border-radius:2px; }
  .msg-body strong { color:var(--ink); font-weight:700; }
  .code-block { background:rgba(5,8,14,0.95); border:1px solid rgba(56,189,248,0.2); overflow:hidden; margin:5px 0; border-radius:2px; }
  .code-block-header { display:flex; justify-content:flex-end; padding:3px 7px; border-bottom:1px solid var(--border); background:rgba(56,189,248,0.04); }
  .code-copy-btn { font-size:10px; font-weight:600; color:var(--ink2); background:none; border:none; cursor:pointer; padding:2px 5px; font-family:var(--mono); }
  .code-copy-btn:hover { color:var(--cyan); }
  .code-block pre { padding:9px 11px; overflow-x:auto; font-family:var(--mono); font-size:11.5px; line-height:1.52; color:var(--ink); margin:0; }
  .stream-cursor { display:inline-block; width:7px; height:12px; background:var(--cyan); animation:cBlink 0.9s step-end infinite; vertical-align:text-bottom; margin-left:1px; }
  @keyframes cBlink { 0%,100%{opacity:1;} 50%{opacity:0;} }

  /* RIGHT WING */
  .proto-matrix { padding:8px 10px; display:flex; flex-direction:column; gap:4px; border-bottom:1px solid var(--border); }
  .proto-row { display:flex; align-items:center; gap:8px; padding:5px 8px; background:var(--panel-hi); border:1px solid var(--border); border-radius:2px; }
  .proto-dot { width:5px; height:5px; border-radius:50%; flex-shrink:0; }
  .proto-dot.ok   { background:var(--ok);    box-shadow:0 0 4px var(--ok); }
  .proto-dot.warn { background:var(--amber); box-shadow:0 0 4px var(--amber); }
  .proto-dot.off  { background:var(--ink3); }
  .proto-name   { font-family:var(--mono); font-size:10px; font-weight:600; letter-spacing:0.08em; color:var(--ink2); text-transform:uppercase; flex:1; }
  .proto-status { font-family:var(--mono); font-size:10px; font-weight:700; letter-spacing:0.06em; }
  .proto-status.ok   { color:var(--ok); }
  .proto-status.warn { color:var(--amber); }
  .proto-status.off  { color:var(--ink3); }
  .activity-block { flex:1; overflow-y:auto; padding:7px 10px; display:flex; flex-direction:column; gap:3px; min-height:0; }
  .activity-block::-webkit-scrollbar { width:4px; }
  .activity-block::-webkit-scrollbar-thumb { background:rgba(56,189,248,0.2); border-radius:1px; }
  .act-row { font-family:var(--mono); font-size:10px; color:var(--ink3); padding:3px 0; border-bottom:1px solid rgba(28,39,51,0.6); display:flex; gap:6px; }
  .act-ts  { color:var(--ink3); flex-shrink:0; }
  .act-msg { color:var(--ink2); }

  /* COMMAND DECK */
  .cmd-deck { display:flex; flex-direction:column; gap:5px; flex-shrink:0; position:relative; z-index:1; }
  #safetyGate {
    display:none; background:var(--danger-bg); border:1px solid var(--danger-b); border-radius:2px;
    padding:7px 12px; align-items:center; justify-content:space-between; gap:10px; animation:gReveal var(--med) var(--ease);
  }
  #safetyGate.active { display:flex; }
  @keyframes gReveal { from{opacity:0;transform:translateY(-4px);} to{opacity:1;transform:translateY(0);} }
  .safety-text { color:var(--ink); font-size:12px; font-weight:600; line-height:1.4; }
  .safety-actions { display:flex; gap:5px; flex-shrink:0; }
  .btn-approve { background:var(--ok); color:var(--ok-ink); border:none; border-radius:2px; padding:5px 12px; font-size:11px; font-weight:700; cursor:pointer; }
  .btn-approve:hover { filter:brightness(1.09); }
  .btn-cancel { background:transparent; color:var(--ink); border:1px solid rgba(148,163,184,0.3); border-radius:2px; padding:5px 12px; font-size:11px; font-weight:600; cursor:pointer; }
  .btn-cancel:hover { background:rgba(255,255,255,0.05); }
  .cmd-shell {
    display:flex; gap:5px; align-items:center; padding:5px 7px;
    background:var(--panel); border:1px solid var(--border); border-radius:2px;
    transition:border-color var(--fast) var(--ease);
  }
  .cmd-shell:focus-within { border-color:rgba(56,189,248,0.5); box-shadow:0 0 0 3px rgba(56,189,248,0.1); }
  input[type="text"] { flex:1; background:transparent; border:none; padding:7px 9px; font-size:13px; color:var(--ink); outline:none; min-width:0; }
  input[type="text"]::placeholder { color:var(--ink3); }
  .meter-wrap { width:90px; height:5px; background:var(--panel-hi); border:1px solid var(--border); border-radius:1px; overflow:hidden; display:none; flex-shrink:0; }
  .meter-wrap.active { display:block; }
  .meter-bar { height:100%; width:0%; background:linear-gradient(90deg,var(--cyan),var(--ok)); transition:width 80ms linear; }
  .mic-btn {
    background:transparent; color:var(--ink); border:1px solid var(--border); border-radius:2px;
    padding:7px 12px; font-size:12px; font-weight:600; cursor:pointer; display:flex; align-items:center; gap:5px;
    font-family:var(--mono); letter-spacing:0.06em;
    transition:color var(--fast) var(--ease),border-color var(--fast) var(--ease);
  }
  .mic-btn:hover { border-color:var(--border-hi); }
  .mic-btn:active,.run-btn:active:not(:disabled) { transform:translateY(1px); }
  .mic-btn.recording { background:var(--danger-bg); border-color:var(--danger-b); color:var(--danger); animation:novaPulse 1.5s infinite var(--ease); }
  @keyframes novaPulse { 0%,100%{box-shadow:0 0 0 0 rgba(251,113,133,0.35);} 50%{box-shadow:0 0 0 5px rgba(251,113,133,0);} }
  .run-btn {
    background:var(--cyan); color:#04090F; border:1px solid transparent; border-radius:2px;
    padding:7px 16px; font-size:12px; font-weight:700; cursor:pointer; font-family:var(--mono); letter-spacing:0.08em;
    transition:background var(--fast) var(--ease);
  }
  .run-btn:hover:not(:disabled) { background:#7DD3FC; }
  .run-btn:disabled { opacity:0.42; cursor:not-allowed; }
  @media (prefers-reduced-motion:reduce) { *,*::before,*::after { animation-duration:0.01ms !important; transition-duration:0.01ms !important; } }
</style>
</head>
<body>

<!-- TOP NAV BAR -->
<nav class="nav-bar" id="hudHeader">
  <div class="nav-brand">
    <span class="status-dot"></span>
    <span class="brand-name">N.O.V.A. OS</span>
  </div>
  <div class="nav-tabs">
    <button class="nav-tab active" type="button">OVERVIEW</button>
    <button class="nav-tab" type="button">APPROVALS</button>
    <button class="nav-tab" type="button">MISSION LOG</button>
    <button class="nav-tab" type="button">SCHEDULES</button>
  </div>
  <div class="nav-right">
    <span id="statusLbl">SYS ONLINE</span>
    <button id="autoStopBtn" type="button" class="ctrl-btn active">Auto-Stop: ON</button>
    <button id="ttsBtn" type="button" class="ctrl-btn active">Voice: ON</button>
    <select id="langSelect" class="lang-select" aria-label="Reply Language">
      <option value="auto" selected>Lang: Auto</option>
      <option value="hinglish">Hinglish</option>
      <option value="en">English</option>
      <option value="hi">Hindi</option>
    </select>
    <button id="purgeBtn" type="button" class="ctrl-btn">Purge</button>
    <span class="nav-clock" id="hudClock">00:00:00</span>
  </div>
</nav>

<!-- 3-COLUMN MISSION GRID -->
<div class="mission-grid">

  <!-- LEFT: Subsystem Telemetry + Tactical Directives -->
  <aside class="panel" id="leftWing">
    <div class="section-label">Subsystem Telemetry</div>
    <div class="telem-block">
      <div class="telem-row">
        <span class="telem-label">Neural Core</span>
        <div class="seg-bar"><div class="seg-fill" style="width:85%"></div></div>
        <span class="telem-status"></span>
      </div>
      <div class="telem-row">
        <span class="telem-label">Optic Sensor</span>
        <div class="seg-bar"><div class="seg-fill" style="width:92%"></div></div>
        <span class="telem-status"></span>
      </div>
      <div class="telem-row">
        <span class="telem-label">Audio Array</span>
        <div class="seg-bar"><div class="seg-fill" style="width:78%"></div></div>
        <span class="telem-status"></span>
      </div>
      <div class="telem-row">
        <span class="telem-label">Win32 Bridge</span>
        <div class="seg-bar"><div class="seg-fill" style="width:100%"></div></div>
        <span class="telem-status"></span>
      </div>
    </div>
    <div class="section-label">Tactical Directives</div>
    <div class="directive-block">
      <div class="dir-row" onclick="triggerCmd('look at screen')">
        <span class="dir-icon"><i data-lucide="scan-eye" width="13" height="13" stroke-width="1.8"></i></span>
        <div class="dir-info"><div class="dir-name">Optic Scan</div><div class="dir-cmd">look at screen</div></div>
      </div>
      <div class="dir-row" onclick="triggerCmd('look at screen and open notepad')">
        <span class="dir-icon"><i data-lucide="app-window" width="13" height="13" stroke-width="1.8"></i></span>
        <div class="dir-info"><div class="dir-name">Scan + Notepad</div><div class="dir-cmd">screen &rarr; notepad</div></div>
      </div>
      <div class="dir-row" onclick="triggerCmd('check battery')">
        <span class="dir-icon"><i data-lucide="battery-charging" width="13" height="13" stroke-width="1.8"></i></span>
        <div class="dir-info"><div class="dir-name">Power Matrix</div><div class="dir-cmd">check battery</div></div>
      </div>
      <div class="dir-row" onclick="triggerCmd('check wifi')">
        <span class="dir-icon"><i data-lucide="wifi" width="13" height="13" stroke-width="1.8"></i></span>
        <div class="dir-info"><div class="dir-name">Comm Link</div><div class="dir-cmd">check wifi</div></div>
      </div>
      <div class="dir-row" onclick="triggerCmd('read clipboard')">
        <span class="dir-icon"><i data-lucide="clipboard-list" width="13" height="13" stroke-width="1.8"></i></span>
        <div class="dir-info"><div class="dir-name">Clipboard Buffer</div><div class="dir-cmd">read clipboard</div></div>
      </div>
      <div class="dir-row" onclick="triggerCmd('take a screenshot')">
        <span class="dir-icon"><i data-lucide="camera" width="13" height="13" stroke-width="1.8"></i></span>
        <div class="dir-info"><div class="dir-name">Capture HUD</div><div class="dir-cmd">screenshot</div></div>
      </div>
    </div>
    <div class="diag-row">
      <button class="diag-btn" onclick="triggerCmd('system status')"><i data-lucide="activity" width="11" height="11" stroke-width="1.8"></i> SYS HEALTH</button>
      <button class="diag-btn" onclick="triggerCmd('reminders')"><i data-lucide="bell" width="11" height="11" stroke-width="1.8"></i> REMINDERS</button>
      <button class="diag-btn" onclick="triggerCmd('memory')"><i data-lucide="database" width="11" height="11" stroke-width="1.8"></i> MEMORY BANK</button>
    </div>
  </aside>

  <!-- CENTER: Radar Core + Chat -->
  <main class="panel" id="centerStage">
    <div class="greeting-bar">
      <span class="greeting-title">Tactical Mission Control</span>
      <span class="greeting-sub" id="greetSub">OPERATOR ONLINE</span>
    </div>
    <div class="radar-wrap">
      <svg id="radarSvg" viewBox="0 0 280 280" width="280" height="280" aria-hidden="true">
        <defs>
          <radialGradient id="sweepGrad" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stop-color="#38BDF8" stop-opacity="0.5"/>
            <stop offset="100%" stop-color="#38BDF8" stop-opacity="0"/>
          </radialGradient>
          <clipPath id="radarClip"><circle cx="140" cy="140" r="128"/></clipPath>
        </defs>
        <circle class="radar-ring" cx="140" cy="140" r="126" stroke="#1C2733" stroke-width="1" fill="none"/>
        <circle class="radar-ring" cx="140" cy="140" r="98"  stroke="#1C2733" stroke-width="1" fill="none"/>
        <circle class="radar-ring" cx="140" cy="140" r="70"  stroke="#1C2733" stroke-width="1" fill="none"/>
        <circle class="radar-ring" cx="140" cy="140" r="42"  stroke="#1C2733" stroke-width="1" fill="none"/>
        <g id="radarTicks" stroke="#38BDF8" stroke-width="1" opacity="0.4">
          <line x1="140" y1="12" x2="140" y2="24"/>
          <line x1="203" y1="31" x2="196" y2="43"/>
          <line x1="249" y1="77" x2="237" y2="84"/>
          <line x1="268" y1="140" x2="256" y2="140"/>
          <line x1="249" y1="203" x2="237" y2="196"/>
          <line x1="203" y1="249" x2="196" y2="237"/>
          <line x1="140" y1="268" x2="140" y2="256"/>
          <line x1="77"  y1="249" x2="84"  y2="237"/>
          <line x1="31"  y1="203" x2="43"  y2="196"/>
          <line x1="12"  y1="140" x2="24"  y2="140"/>
          <line x1="31"  y1="77"  x2="43"  y2="84"/>
          <line x1="77"  y1="31"  x2="84"  y2="43"/>
        </g>
        <line class="radar-cross" x1="140" y1="14"  x2="140" y2="266" stroke="#38BDF8" stroke-width="0.5" opacity="0.25"/>
        <line class="radar-cross" x1="14"  y1="140" x2="266" y2="140" stroke="#38BDF8" stroke-width="0.5" opacity="0.25"/>
        <line class="radar-cross" x1="50"  y1="50"  x2="230" y2="230" stroke="#38BDF8" stroke-width="0.5" opacity="0.1"/>
        <line class="radar-cross" x1="230" y1="50"  x2="50"  y2="230" stroke="#38BDF8" stroke-width="0.5" opacity="0.1"/>
        <g id="radarSweep" style="transform-origin:140px 140px">
          <path d="M140,140 L266,140 A126,126 0 0,1 203,249 Z" fill="url(#sweepGrad)" clip-path="url(#radarClip)"/>
        </g>
        <circle id="radarPulse" cx="140" cy="140" r="42" stroke="#38BDF8" stroke-width="1" fill="none" opacity="0.4"/>
      </svg>
      <canvas id="waveCanvas"></canvas>
      <div id="orbiterStage">
        <img id="orbiterImg" src="/static/Orbiter.png" alt="NOVA Neural Core" />
      </div>
      <div id="canvasFallback"></div>
    </div>
    <div class="chat-label">Mission Log</div>
    <div id="chatStream"></div>
  </main>

  <!-- RIGHT: Active Protocols + Recent Activity -->
  <aside class="panel" id="rightWing">
    <div class="section-label">Active Protocols</div>
    <div class="proto-matrix">
      <div class="proto-row">
        <span class="proto-dot ok"></span>
        <span class="proto-name">LLM Router</span>
        <span class="proto-status ok">ONLINE</span>
      </div>
      <div class="proto-row">
        <span class="proto-dot ok"></span>
        <span class="proto-name">Screen OCR</span>
        <span class="proto-status ok">ACTIVE</span>
      </div>
      <div class="proto-row">
        <span class="proto-dot ok"></span>
        <span class="proto-name">STT Engine</span>
        <span class="proto-status ok">STANDBY</span>
      </div>
      <div class="proto-row">
        <span class="proto-dot ok"></span>
        <span class="proto-name">TTS Synth</span>
        <span class="proto-status ok">ACTIVE</span>
      </div>
      <div class="proto-row">
        <span class="proto-dot ok"></span>
        <span class="proto-name">Win32 Bridge</span>
        <span class="proto-status ok">LINKED</span>
      </div>
      <div class="proto-row">
        <span class="proto-dot warn"></span>
        <span class="proto-name">Safety Gate</span>
        <span class="proto-status warn">ARMED</span>
      </div>
    </div>
    <div class="section-label">Recent Activity</div>
    <div class="activity-block" id="activityLog">
      <div class="act-row"><span class="act-ts">--:--:--</span><span class="act-msg">System initialized</span></div>
    </div>
  </aside>

</div>

<!-- COMMAND DECK -->
<div class="cmd-deck" id="cmdDeck">
  <div id="safetyGate" role="alert">
    <span id="safetyText" class="safety-text">Safety Gate: Approve action?</span>
    <div class="safety-actions">
      <button id="approveBtn" type="button" class="btn-approve">Approve</button>
      <button id="cancelBtn" type="button" class="btn-cancel">Cancel</button>
    </div>
  </div>
  <div class="cmd-shell">
    <input id="cmdInput" type="text" placeholder="Directive: look at screen, check battery, open notepad, read clipboard" autofocus />
    <div id="meterWrap" class="meter-wrap"><div id="meterBar" class="meter-bar"></div></div>
    <button id="micBtn" type="button" class="mic-btn"><i data-lucide="mic" width="13" height="13" stroke-width="2"></i> MIC</button>
    <button id="runBtn" type="button" class="run-btn">EXECUTE</button>
  </div>
</div>

<script>
  const HUD_TOKEN = "__NOVA_HUD_TOKEN__";
  let currentGateId = "", langMode = "auto", ttsEnabled = true, autoStopEnabled = true, pollTimer = null, hudState = "idle";

  function setHudState(s) { hudState = s; if (window._novaSceneState) window._novaSceneState(s); }

  function tickClock() {
    const n = new Date(), p = x => String(x).padStart(2,"0");
    document.getElementById("hudClock").textContent = `${n.getFullYear()}-${p(n.getMonth()+1)}-${p(n.getDate())} // ${p(n.getHours())}:${p(n.getMinutes())}:${p(n.getSeconds())}`;
  }
  tickClock(); setInterval(tickClock, 1000);

  function novaFetch(url, options = {}) {
    return fetch(url, Object.assign({}, options, { headers: Object.assign({}, options.headers || {}, { "X-Nova-Token": HUD_TOKEN }) }));
  }

  const inputEl = document.getElementById("cmdInput");
  const chatStream = document.getElementById("chatStream");
  const statusEl = document.getElementById("statusLbl");
  const meterWrap = document.getElementById("meterWrap");
  const meterBar = document.getElementById("meterBar");
  const runBtn = document.getElementById("runBtn");
  const micBtn = document.getElementById("micBtn");
  const ttsBtn = document.getElementById("ttsBtn");
  const autoStopBtn = document.getElementById("autoStopBtn");
  const langSelect = document.getElementById("langSelect");
  const safetyGate = document.getElementById("safetyGate");
  const safetyText = document.getElementById("safetyText");

  inputEl.addEventListener("keydown", e => { if (e.key === "Enter") sendCommand(); });
  runBtn.addEventListener("click", sendCommand);
  micBtn.addEventListener("click", handleMicClick);
  ttsBtn.addEventListener("click", toggleTTS);
  autoStopBtn.addEventListener("click", toggleAutoStop);
  langSelect.addEventListener("change", changeLang);
  document.getElementById("approveBtn").addEventListener("click", () => decideSafety(true));
  document.getElementById("cancelBtn").addEventListener("click", () => decideSafety(false));
  document.getElementById("purgeBtn").addEventListener("click", () => { chatStream.innerHTML = ""; });

  if ("speechSynthesis" in window) { window.speechSynthesis.getVoices(); window.speechSynthesis.onvoiceschanged = () => window.speechSynthesis.getVoices(); }

  function renderMarkdown(text) {
    const frag = document.createDocumentFragment();
    const blocks = text.split(/(```[\s\S]*?```)/g);
    for (const block of blocks) {
      if (block.startsWith("```")) {
        const inner = block.slice(3, -3).replace(/^[a-z]*\n/, "");
        const wrap = document.createElement("div"); wrap.className = "code-block";
        const hdr = document.createElement("div"); hdr.className = "code-block-header";
        const cb = document.createElement("button"); cb.className = "code-copy-btn"; cb.textContent = "COPY";
        cb.addEventListener("click", () => { navigator.clipboard.writeText(inner).then(() => { cb.textContent = "COPIED"; setTimeout(() => { cb.textContent = "COPY"; }, 1600); }); });
        hdr.appendChild(cb);
        const pre = document.createElement("pre"); pre.textContent = inner;
        wrap.appendChild(hdr); wrap.appendChild(pre); frag.appendChild(wrap);
      } else {
        const p = document.createElement("div"); p.className = "msg-body";
        p.innerHTML = block.replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
          .replace(/\*\*(.+?)\*\*/g,"<strong>$1</strong>").replace(/`([^`]+)`/g,"<code>$1</code>")
          .replace(/^\* /gm,"• ");
        frag.appendChild(p);
      }
    }
    return frag;
  }

  function appendMessage(role, text) {
    const card = document.createElement("div"); card.className = "msg-card";
    const badge = document.createElement("div"); badge.className = "msg-badge " + role;
    badge.innerHTML = `<span>${role === "user" ? "[USER // DIRECTIVE]" : "[NOVA // RESPONSE]"}</span><span class="msg-ts">${new Date().toLocaleTimeString()}</span>`;
    card.appendChild(badge);
    const body = document.createElement("div"); body.className = "msg-body";
    body.appendChild(renderMarkdown(text));
    card.appendChild(body); chatStream.appendChild(card); chatStream.scrollTop = chatStream.scrollHeight;
  }

  let _streamBody = null, _streamText = "";

  function beginStream(cmd) {
    appendMessage("user", cmd);
    _streamText = "";
    const card = document.createElement("div"); card.className = "msg-card";
    const badge = document.createElement("div"); badge.className = "msg-badge nova";
    badge.innerHTML = `<span>[NOVA // RESPONSE]</span><span class="msg-ts">${new Date().toLocaleTimeString()}</span>`;
    card.appendChild(badge);
    _streamBody = document.createElement("div"); _streamBody.className = "msg-body";
    const cursor = document.createElement("span"); cursor.className = "stream-cursor"; cursor.id = "streamCursor";
    _streamBody.appendChild(cursor);
    card.appendChild(_streamBody); chatStream.appendChild(card); chatStream.scrollTop = chatStream.scrollHeight;
  }

  function appendStream(chunk) {
    _streamText += chunk;
    const cursor = document.getElementById("streamCursor");
    _streamBody.textContent = _streamText;
    if (cursor) _streamBody.appendChild(cursor);
    chatStream.scrollTop = chatStream.scrollHeight;
  }

  function finalizeStream() {
    if (!_streamBody) return;
    _streamBody.innerHTML = ""; _streamBody.appendChild(renderMarkdown(_streamText));
    _streamBody = null; _streamText = "";
  }

  setInterval(async () => {
    try {
      const r = await novaFetch("/api/alerts"); if (!r.ok) return;
      const data = await r.json();
      if (data.alerts && data.alerts.length) { for (const msg of data.alerts) { appendMessage("nova", msg); statusEl.textContent = "REMINDER ALERT!"; speakText(msg); } }
    } catch {}
  }, 3000);

  window.addEventListener("DOMContentLoaded", () => {
    const params = new URLSearchParams(window.location.search);
    if (params.get("autolisten") === "1") { window.history.replaceState({}, document.title, "/"); setTimeout(() => { if (!isRecording) handleMicClick(); }, 250); }
    if (window.lucide) lucide.createIcons();
    if (window.gsap) {
      gsap.set(["#hudHeader","#leftWing","#centerStage","#rightWing","#cmdDeck"], { opacity:0, y:14 });
      gsap.to("#hudHeader",   { opacity:1, y:0, duration:0.5, ease:"power3.out", delay:0.05 });
      gsap.to("#leftWing",    { opacity:1, y:0, duration:0.5, ease:"power3.out", delay:0.14 });
      gsap.to("#centerStage", { opacity:1, y:0, duration:0.5, ease:"power3.out", delay:0.21 });
      gsap.to("#rightWing",   { opacity:1, y:0, duration:0.5, ease:"power3.out", delay:0.28 });
      gsap.to("#cmdDeck",     { opacity:1, y:0, duration:0.5, ease:"power3.out", delay:0.35 });
    }
    initJarvisScene();
  });

  function triggerCmd(cmd) { inputEl.value = cmd; sendCommand(); }

  function detectSpeechLang(text) {
    if (langMode === "en") return "en-US";
    if (langMode === "hi" || langMode === "hinglish") return "hi-IN";
    if (/[\u0900-\u097F]/.test(text)) return "hi-IN";
    if (/\b(hai|hain|kya|kaun|kon|kaise|mujhe|batao|karo|nahi|haan|bhai|yaar|ke|ka|ki|mein|aur)\b/i.test(text)) return "hi-IN";
    return "en-US";
  }

  function speakText(text) {
    if (!ttsEnabled || !("speechSynthesis" in window)) return;
    window.speechSynthesis.cancel();
    const clean = text.replace(/[#*`]/g,"").replace(/(^|\n)\s*\d+[\.\:\)]\s*/g,"$1").replace(/\s+/g," ").trim().slice(0,750);
    if (!clean) return;
    const utter = new SpeechSynthesisUtterance(clean);
    const targetLang = detectSpeechLang(clean);
    const voices = window.speechSynthesis.getVoices();
    if (targetLang === "hi-IN") { const v = voices.find(v => v.lang.toLowerCase().includes("hi")) || voices.find(v => v.lang.toLowerCase().includes("en-in")); if (v) utter.voice = v; utter.lang = v ? v.lang : "en-IN"; }
    else { const v = voices.find(v => v.lang.toLowerCase().includes("en-us")) || voices.find(v => v.lang.toLowerCase().startsWith("en")); if (v) utter.voice = v; utter.lang = "en-US"; }
    utter.rate = 1.04;
    utter.onstart = () => setHudState("speaking");
    utter.onend   = () => setHudState("idle");
    window.speechSynthesis.speak(utter);
  }

  function toggleTTS() { ttsEnabled = !ttsEnabled; ttsBtn.textContent = ttsEnabled ? "Voice: ON" : "Voice: OFF"; ttsBtn.classList.toggle("active", ttsEnabled); if (!ttsEnabled && "speechSynthesis" in window) window.speechSynthesis.cancel(); }
  function toggleAutoStop() { autoStopEnabled = !autoStopEnabled; autoStopBtn.textContent = autoStopEnabled ? "Auto-Stop: ON" : "Auto-Stop: OFF"; autoStopBtn.classList.toggle("active", autoStopEnabled); }
  async function changeLang() { langMode = langSelect.value; await novaFetch("/api/lang", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({lang: langMode}) }); }

  function encodeWAV(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2), view = new DataView(buffer);
    const ws = (offset, str) => { for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i)); };
    ws(0,"RIFF"); view.setUint32(4, 36 + samples.length * 2, true); ws(8,"WAVE"); ws(12,"fmt ");
    view.setUint32(16,16,true); view.setUint16(20,1,true); view.setUint16(22,1,true);
    view.setUint32(24,sampleRate,true); view.setUint32(28,sampleRate*2,true); view.setUint16(32,2,true); view.setUint16(34,16,true);
    ws(36,"data"); view.setUint32(40, samples.length*2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i++, offset += 2) { let s = Math.max(-1, Math.min(1, samples[i])); view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7FFF, true); }
    return new Blob([view], { type: "audio/wav" });
  }

  async function blobTo16kWav(webmBlob) {
    const arrayBuf = await webmBlob.arrayBuffer();
    const decodeCtx = new (window.AudioContext || window.webkitAudioContext)();
    const audioBuf = await decodeCtx.decodeAudioData(arrayBuf);
    const offlineCtx = new OfflineAudioContext(1, Math.ceil(audioBuf.duration * 16000), 16000);
    const src = offlineCtx.createBufferSource(); src.buffer = audioBuf; src.connect(offlineCtx.destination); src.start(0);
    const rendered = await offlineCtx.startRendering(); await decodeCtx.close();
    const samples = rendered.getChannelData(0);
    let maxAmp = 0.0001;
    for (let i = 0; i < samples.length; i++) { const a = Math.abs(samples[i]); if (a > maxAmp) maxAmp = a; }
    if (maxAmp > 0.005 && maxAmp < 0.75) { const gain = Math.min(4.0, 0.75/maxAmp); for (let i = 0; i < samples.length; i++) samples[i] = Math.max(-1, Math.min(1, samples[i]*gain)); }
    return { wav: encodeWAV(samples, 16000), peak: maxAmp };
  }

  let isRecording = false, mediaRecorder = null, mediaStream = null, recordedBlobs = [], meterInterval = null, meterCtx = null;

  async function handleMicClick() {
    if (!isRecording) {
      statusEl.textContent = "REQUESTING MIC...";
      try {
        if ("speechSynthesis" in window) window.speechSynthesis.cancel();
        if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) { statusEl.textContent = "MIC API UNAVAILABLE"; return; }
        mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        recordedBlobs = []; mediaRecorder = new MediaRecorder(mediaStream);
        mediaRecorder.ondataavailable = e => { if (e.data && e.data.size > 0) recordedBlobs.push(e.data); };
        mediaRecorder.start(200);
        meterCtx = new (window.AudioContext || window.webkitAudioContext)();
        const src = meterCtx.createMediaStreamSource(mediaStream);
        const analyser = meterCtx.createAnalyser(); analyser.fftSize = 256; src.connect(analyser);
        const dataArr = new Uint8Array(analyser.frequencyBinCount);
        meterWrap.classList.add("active");
        let speechDetected = false, silenceStart = null; const recordStart = Date.now();
        setHudState("listening"); window._novaAnalyser = analyser; window._novaAnalyserData = dataArr;
        meterInterval = setInterval(() => {
          analyser.getByteTimeDomainData(dataArr);
          let maxDev = 0; for (let i = 0; i < dataArr.length; i++) { const d = Math.abs(dataArr[i]-128); if (d > maxDev) maxDev = d; }
          const level = Math.min(100, Math.round((maxDev/64)*100)); meterBar.style.width = level + "%";
          if (autoStopEnabled && isRecording) {
            if (level >= 14) { speechDetected = true; silenceStart = null; }
            else if (speechDetected) { if (!silenceStart) silenceStart = Date.now(); else if (Date.now()-silenceStart > 1550) handleMicClick(); }
            else if (Date.now()-recordStart > 9000) handleMicClick();
          }
        }, 80);
        isRecording = true; micBtn.innerHTML = '<i data-lucide="mic-off" width="13" height="13" stroke-width="2"></i> STOP';
        if (window.lucide) lucide.createIcons();
        micBtn.classList.add("recording"); statusEl.textContent = autoStopEnabled ? "LISTENING (AUTO-STOP)" : "LISTENING...";
      } catch (err) { statusEl.textContent = "MIC BLOCKED (" + err.name + ")"; setHudState("idle"); }
    } else {
      isRecording = false;
      micBtn.innerHTML = '<i data-lucide="mic" width="13" height="13" stroke-width="2"></i> MIC';
      if (window.lucide) lucide.createIcons();
      micBtn.classList.remove("recording");
      if (meterInterval) { clearInterval(meterInterval); meterInterval = null; }
      meterWrap.classList.remove("active"); meterBar.style.width = "0%";
      window._novaAnalyser = null; window._novaAnalyserData = null;
      setHudState("thinking"); statusEl.textContent = "TRANSCRIBING...";
      const stopPromise = new Promise(resolve => { mediaRecorder.onstop = resolve; });
      mediaRecorder.stop(); await stopPromise;
      if (mediaStream) mediaStream.getTracks().forEach(t => t.stop());
      if (meterCtx) await meterCtx.close();
      try {
        const rawBlob = new Blob(recordedBlobs, { type: mediaRecorder.mimeType || "audio/webm" });
        const { wav, peak } = await blobTo16kWav(rawBlob);
        if (peak < 0.002) { statusEl.textContent = "SILENCE DETECTED"; setHudState("idle"); return; }
        const resp = await novaFetch("/api/stt", { method: "POST", headers: {"Content-Type":"audio/wav"}, body: wav });
        const data = await resp.json();
        if (data.text && data.text.trim()) { inputEl.value = data.text.trim(); statusEl.textContent = "HEARD: " + data.text.trim(); sendCommand(); }
        else { statusEl.textContent = "UNRECOGNIZED — speak 2+ seconds clearly"; setHudState("idle"); }
      } catch (err) { statusEl.textContent = "AUDIO ERROR: " + err; setHudState("idle"); }
    }
  }

  function stopPolling() { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } }
  function startAgentPolling() {
    stopPolling();
    pollTimer = setInterval(async () => {
      try {
        const r = await novaFetch("/api/agent_status"); if (!r.ok) return;
        const st = await r.json();
        if (st.logs && st.logs.length) { if (_streamBody) appendStream(st.logs.join("\n")); chatStream.scrollTop = chatStream.scrollHeight; }
        if (st.state === "captcha") statusEl.textContent = "CAPTCHA DETECTED";
        else if (st.state === "done") { statusEl.textContent = "COMPLETED"; if (st.summary) speakText(st.summary); stopPolling(); setHudState("idle"); }
      } catch {}
    }, 800);
  }

  async function sendCommand() {
    const cmd = inputEl.value.trim(); if (!cmd) return;
    stopPolling(); inputEl.value = ""; currentGateId = "";
    safetyGate.classList.remove("active"); runBtn.disabled = true;
    statusEl.textContent = "PROCESSING..."; setHudState("thinking"); beginStream(cmd);
    try {
      const resp = await novaFetch("/api/run", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({cmd}) });
      const contentType = resp.headers.get("content-type") || "";
      if (!resp.ok) {
        let errText = "HTTP " + resp.status;
        if (contentType.includes("application/json")) { const e = await resp.json(); errText = e.error || e.text || errText; }
        finalizeStream(); appendMessage("nova", errText); statusEl.textContent = "ERROR (" + resp.status + ")"; setHudState("idle"); return;
      }
      if (contentType.includes("application/json")) {
        const data = await resp.json(); finalizeStream();
        if (data.type === "safety") {
          currentGateId = data.gate_id || "";
          if (data.text) appendMessage("nova", data.text);
          safetyText.textContent = data.message; safetyGate.classList.add("active");
          statusEl.textContent = "AWAITING APPROVAL"; speakText(data.text ? (data.text + ". " + data.message) : data.message);
        } else { if (data.text) appendMessage("nova", data.text); statusEl.textContent = data.status || "READY"; if (data.text) speakText(data.text); }
        setHudState("idle"); runBtn.disabled = false; return;
      }
      const reader = resp.body.getReader(), decoder = new TextDecoder();
      statusEl.textContent = "STREAMING..."; let fullReply = "";
      while (true) {
        const {done, value} = await reader.read(); if (done) break;
        const piece = decoder.decode(value, {stream: true}); fullReply += piece; appendStream(piece);
      }
      fullReply += decoder.decode(); finalizeStream();
      statusEl.textContent = "READY // CONTEXT SAVED"; speakText(fullReply); setHudState("idle");
      const gateResp = await novaFetch("/api/pending_gate");
      if (gateResp.ok) { const gd = await gateResp.json(); if (gd.message && gd.gate_id) { currentGateId = gd.gate_id; safetyText.textContent = gd.message; safetyGate.classList.add("active"); statusEl.textContent = "AWAITING APPROVAL"; } }
    } catch (err) { finalizeStream(); appendMessage("nova", "HUD Connection Error: " + err); statusEl.textContent = "ERROR"; setHudState("idle"); }
    finally { runBtn.disabled = false; inputEl.focus(); }
  }

  async function decideSafety(approved) {
    const gateId = currentGateId; currentGateId = ""; safetyGate.classList.remove("active");
    statusEl.textContent = approved ? "EXECUTING APPROVED ACTION..." : "CANCELLED SAFELY.";
    const resp = await novaFetch("/api/safety", { method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify({approved, gate_id: gateId}) });
    const data = await resp.json();
    if (data.text) appendMessage("nova", data.text);
    statusEl.textContent = data.status || (resp.ok ? "READY" : "REJECTED");
    if (resp.ok && data.poll) startAgentPolling(); else if (data.text) speakText(data.text);
    setHudState("idle");
  }

  function initJarvisScene() {
    const canvas = document.getElementById("waveCanvas");
    const stage  = document.getElementById("orbiterStage");
    const img    = document.getElementById("orbiterImg");
    if (!canvas) return;

    function resize() { const r = canvas.parentElement.getBoundingClientRect(); canvas.width = r.width; canvas.height = r.height; }
    resize(); new ResizeObserver(resize).observe(canvas.parentElement);
    const ctx = canvas.getContext("2d");

    const C = {
      idle:      { hex:"#38BDF8", rgb:"56,189,248",  imgHue:0,   sweepDur:"5s"  },
      listening: { hex:"#10B981", rgb:"16,185,129",  imgHue:148, sweepDur:"2.5s"},
      speaking:  { hex:"#00C8FF", rgb:"0,200,255",   imgHue:188, sweepDur:"4s"  },
      thinking:  { hex:"#F59E0B", rgb:"245,158,11",  imgHue:34,  sweepDur:"0.8s"},
    };

    const particles = Array.from({length:24}, (_, i) => ({
      angle: (i/24)*Math.PI*2 + Math.random()*0.3,
      speed: (0.18 + Math.random()*0.14) * (Math.random()<0.5 ? 1 : -1),
      r:     0.52 + (i%3)*0.13,
      size:  1.4 + Math.random()*1.2,
    }));

    let state = "idle", a1 = 0, a2 = 0, curHue = 0, mouseX = 0, mouseY = 0, lastTs = 0;
    const ripples = [];
    let nextRipple = 0;

    const sweepEl = document.getElementById("radarSweep");
    const radarRings = document.querySelectorAll(".radar-ring");
    const radarCross = document.querySelectorAll(".radar-cross");
    const radarTicks = document.getElementById("radarTicks");
    const radarPulse = document.getElementById("radarPulse");

    document.addEventListener("mousemove", e => { mouseX = (e.clientX/window.innerWidth-0.5)*2; mouseY = (e.clientY/window.innerHeight-0.5)*2; });

    window._novaSceneState = function(s) {
      state = s;
      const col = C[s] || C.idle;
      if (sweepEl) sweepEl.style.animationDuration = col.sweepDur;
      const dim = s === "idle" ? "#1C2733" : col.hex;
      radarRings.forEach(el => el.setAttribute("stroke", dim));
      if (radarTicks) radarTicks.setAttribute("stroke", col.hex);
      if (radarPulse) radarPulse.setAttribute("stroke", col.hex);
    };

    function draw(ts) {
      requestAnimationFrame(draw);
      const dt = Math.min((ts - lastTs)/1000, 0.1); lastTs = ts;
      const spd = state === "thinking" ? 3.2 : 0.55;
      a1 += spd * dt; a2 -= spd * 0.62 * dt;

      const W = canvas.width, H = canvas.height, cx = W/2, cy = H/2;
      const col = C[state] || C.idle;
      const baseR = Math.min(W,H) * 0.44;
      ctx.clearRect(0, 0, W, H);

      const grd = ctx.createRadialGradient(cx,cy,0,cx,cy,baseR*0.65);
      grd.addColorStop(0,   `rgba(${col.rgb},0.10)`);
      grd.addColorStop(0.5, `rgba(${col.rgb},0.04)`);
      grd.addColorStop(1,   `rgba(${col.rgb},0)`);
      ctx.fillStyle = grd; ctx.beginPath(); ctx.arc(cx,cy,baseR*0.65,0,Math.PI*2); ctx.fill();

      if (state === "listening" && window._novaAnalyser && window._novaAnalyserData) {
        window._novaAnalyser.getByteFrequencyData(window._novaAnalyserData);
        const BARS = 64, r0 = baseR*0.75;
        ctx.strokeStyle = col.hex; ctx.lineWidth = 2;
        for (let b = 0; b < BARS; b++) {
          const idx = Math.floor(b/BARS * window._novaAnalyserData.length);
          const mag = (window._novaAnalyserData[idx] || 0) / 255;
          const ang = (b/BARS)*Math.PI*2 - Math.PI/2;
          const r1 = r0, r2 = r0 + mag*baseR*0.32 + 2;
          ctx.globalAlpha = 0.55 + mag*0.45;
          ctx.beginPath(); ctx.moveTo(cx+Math.cos(ang)*r1, cy+Math.sin(ang)*r1); ctx.lineTo(cx+Math.cos(ang)*r2, cy+Math.sin(ang)*r2); ctx.stroke();
        }
        ctx.globalAlpha = 1;
      }

      if (state === "speaking" && ts > nextRipple) {
        ripples.push({ birth:ts, maxR: baseR*1.1 });
        nextRipple = ts + 380 + Math.random()*220;
      }
      for (let i = ripples.length-1; i >= 0; i--) {
        const rp = ripples[i], age = (ts - rp.birth)/1000;
        const rr = age * rp.maxR * 1.1;
        if (rr > rp.maxR) { ripples.splice(i,1); continue; }
        ctx.beginPath(); ctx.arc(cx,cy,rr,0,Math.PI*2);
        ctx.strokeStyle = col.hex; ctx.globalAlpha = (1 - rr/rp.maxR)*0.4; ctx.lineWidth = 1.5; ctx.stroke();
      }
      ctx.globalAlpha = 1;

      if (state === "thinking") {
        [baseR*0.78, baseR*0.95].forEach((r,i) => {
          const off = (i===0 ? a1 : a2) * 1.4;
          for (let t = 0; t < 12; t++) {
            const ang = off + (t/12)*Math.PI*2;
            const ix = cx+Math.cos(ang)*r, iy = cy+Math.sin(ang)*r;
            const ox = cx+Math.cos(ang)*(r+6), oy = cy+Math.sin(ang)*(r+6);
            ctx.strokeStyle = col.hex; ctx.globalAlpha = t%3===0 ? 0.8 : 0.3;
            ctx.lineWidth = t%3===0 ? 2 : 1;
            ctx.beginPath(); ctx.moveTo(ix,iy); ctx.lineTo(ox,oy); ctx.stroke();
          }
        });
        ctx.globalAlpha = 1;
      }

      if (state === "idle") {
        particles.forEach(p => {
          p.angle += p.speed * dt;
          const r = p.r * baseR;
          const nx = cx + Math.cos(p.angle)*r, ny = cy + Math.sin(p.angle)*r;
          ctx.beginPath(); ctx.arc(nx,ny,p.size,0,Math.PI*2);
          ctx.fillStyle = col.hex; ctx.globalAlpha = 0.6 + Math.sin(p.angle*3)*0.3; ctx.fill();
        });
        ctx.globalAlpha = 1;
      }

      if (stage) stage.style.transform = `translate(calc(-50% + ${(mouseX*8).toFixed(1)}px), calc(-50% + ${(mouseY*8).toFixed(1)}px))`;
      if (img) {
        curHue += (col.imgHue - curHue) * 0.05;
        const sat = state !== "idle" ? 1.25 : 1;
        const brt = state !== "idle" ? 1.1  : 1;
        img.style.filter = `hue-rotate(${curHue.toFixed(1)}deg) saturate(${sat}) brightness(${brt})`;
      }
    }
    requestAnimationFrame(draw);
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

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in ALLOWED_HOSTS:
            self.close_connection = True
            self._send_json({"error": "Forbidden: invalid Host header."}, status=403)
            return False
        return True

    def _check_api_security(self, require_origin: bool = False) -> bool:
        if not self._check_host():
            return False
        origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
        if require_origin:
            if not origin or origin not in ALLOWED_ORIGINS:
                self.close_connection = True
                self._send_json({"error": "Forbidden: invalid or missing Origin header."}, status=403)
                return False
        elif origin and origin not in ALLOWED_ORIGINS:
            self.close_connection = True
            self._send_json({"error": "Forbidden: untrusted Origin header."}, status=403)
            return False

        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            self.close_connection = True
            self._send_json({"error": "Forbidden: cross-site request blocked."}, status=403)
            return False

        token = (self.headers.get("X-Nova-Token") or "").strip()
        if not token or not secrets.compare_digest(token, HUD_TOKEN):
            self.close_connection = True
            self._send_json({"error": "Forbidden: invalid or missing X-Nova-Token."}, status=403)
            return False
        return True

    def do_OPTIONS(self):
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().rstrip("/").lower()
        if host not in ALLOWED_HOSTS or (origin and origin not in ALLOWED_ORIGINS):
            self.close_connection = True
            self._send_json({"error": "Forbidden CORS preflight."}, status=403)
            return
        try:
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if not self._check_host():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = HUD_HTML.replace("__NOVA_HUD_TOKEN__", HUD_TOKEN).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif parsed.path == "/api/alerts":
            if not self._check_api_security(require_origin=False):
                return
            with STATE_LOCK:
                alerts = list(STATE["due_alerts"])
                STATE["due_alerts"].clear()
            self._send_json({"alerts": alerts})
        elif parsed.path == "/api/pending_gate":
            if not self._check_api_security(require_origin=False):
                return
            with STATE_LOCK:
                pending = STATE["pending_action"]
                gate_id = STATE["pending_gate_id"] or ""
            if isinstance(pending, dict) and gate_id and pending.get("message"):
                self._send_json({
                    "message": pending["message"],
                    "gate_id": gate_id,
                })
            else:
                self._send_json({"message": "", "gate_id": ""})
        elif parsed.path == "/api/agent_status":
            if not self._check_api_security(require_origin=False):
                return
            if os.path.exists(STATUS_FILE):
                try:
                    with open(STATUS_FILE, "r", encoding="utf-8") as f:
                        self._send_json(json.load(f))
                    return
                except Exception:
                    pass
            self._send_json({"state": "idle", "logs": [], "summary": ""})
        elif parsed.path == "/static/Orbiter.png":
            img_path = (Path(__file__).resolve().parent / "static" / "Orbiter.png").resolve()
            if not img_path.is_file():
                self.send_error(404); return
            data = img_path.read_bytes()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
        elif parsed.path.startswith("/static/vendor/"):
            vendor_root = (Path(__file__).resolve().parent / "static" / "vendor").resolve()
            rel = parsed.path[len("/static/vendor/"):]
            try:
                target = (vendor_root / rel).resolve()
                if not str(target).startswith(str(vendor_root) + os.sep) and str(target) != str(vendor_root):
                    self.send_error(403)
                    return
                if not target.is_file():
                    self.send_error(404)
                    return
                data = target.read_bytes()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/javascript; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            except Exception:
                self.send_error(500)
        else:
            self.send_error(404)

    def do_POST(self):
        parsed_path = urlparse(self.path).path
        if not self._check_api_security(require_origin=True):
            return

        if parsed_path not in ("/api/stt", "/api/lang", "/api/safety", "/api/run"):
            self.close_connection = True
            self._send_json({"error": "Endpoint not found."}, status=404)
            return

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self.close_connection = True
            self._send_json({"error": "Missing Content-Length header."}, status=400)
            return
        try:
            length = int(raw_len)
        except ValueError:
            self.close_connection = True
            self._send_json({"error": "Invalid Content-Length header."}, status=400)
            return
        if length < 0:
            self.close_connection = True
            self._send_json({"error": "Negative Content-Length header."}, status=400)
            return

        max_bytes = MAX_STT_BYTES if parsed_path == "/api/stt" else MAX_JSON_BYTES
        if length > max_bytes:
            self.close_connection = True
            self._send_json(
                {"error": f"Payload too large ({length} bytes exceeds {max_bytes} byte limit)."},
                status=413,
            )
            return

        if parsed_path == "/api/stt":
            audio_bytes = self.rfile.read(length) if length else b""
            print(f"[STT] Received {len(audio_bytes)} bytes WAV", flush=True)
            if len(audio_bytes) <= 44:
                self._send_json({"text": ""})
                return
            try:
                audio_np = wav_bytes_to_float32(audio_bytes)
                with WHISPER_LOCK:
                    model = get_whisper_model()
                    try:
                        segments, _ = model.transcribe(
                            audio_np,
                            beam_size=1,
                            best_of=1,
                            vad_filter=True,
                            vad_parameters={"min_silence_duration_ms": 400},
                            condition_on_previous_text=False,
                            initial_prompt=(
                                "What is on my screen, look at screen and open notepad, battery percentage, volume up, "
                                "open chrome, open antigravity, open vs code, remind me in 10 minutes, read clipboard, system status, NOVA."
                            ),
                        )
                        raw_transcript = " ".join(seg.text.strip() for seg in segments).strip()
                    finally:
                        global WHISPER_LAST_USED
                        WHISPER_LAST_USED = time.time()
                transcript = clean_stt_transcript(raw_transcript)
                print(f"[STT] Raw: '{raw_transcript}' -> Cleaned: '{transcript}'", flush=True)
                self._send_json({"text": transcript})
            except Exception as exc:
                print(f"[STT] Error: {exc}", flush=True)
                self._send_json({"text": "", "error": str(exc)}, status=500)
            return

        try:
            raw_body = self.rfile.read(length).decode("utf-8") if length else "{}"
            data = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "Malformed JSON request body."}, status=400)
            return
        if not isinstance(data, dict):
            self._send_json({"error": "JSON request body must be an object."}, status=400)
            return

        if parsed_path == "/api/lang":
            with STATE_LOCK:
                STATE["lang"] = data.get("lang", "auto")
            self._send_json({"ok": True})
            return

        if parsed_path == "/api/safety":
            approved = bool(data.get("approved"))
            req_gate_id = str(data.get("gate_id") or "")
            with STATE_LOCK:
                expected_gate_id = STATE["pending_gate_id"]
                if (
                    isinstance(STATE["pending_action"], dict)
                    and expected_gate_id
                    and secrets.compare_digest(req_gate_id, expected_gate_id)
                ):
                    pending_payload = dict(STATE["pending_action"])
                    STATE["pending_action"] = None
                    STATE["pending_gate_id"] = None
                    valid_gate = True
                else:
                    pending_payload = None
                    valid_gate = False

            if not valid_gate:
                self._send_json(
                    {
                        "text": "Invalid or expired safety gate token — action rejected.",
                        "status": "Safety token rejected.",
                    },
                    status=403,
                )
                return

            if not approved or not pending_payload:
                self._send_json({
                    "text": "Cancelled safely — zero changes were made.",
                    "status": "Action cancelled safely."
                })
                return

            kind = pending_payload.get("kind")
            if kind == "browser":
                url_arg = pending_payload["url"]
                goal_arg = pending_payload["goal"]
                threading.Thread(target=run_multi_step_task, args=(url_arg, goal_arg), daemon=True).start()
                self._send_json({
                    "text": f"Launching Stealth Chrome on {url_arg}...",
                    "status": "Browser agent running...",
                    "poll": True,
                })
            elif kind == "open":
                result_msg = launch_resolved_target(
                    pending_payload["resolved_target"],
                    pending_payload["label"],
                )
                self._send_json({"text": result_msg, "status": "Windows action executed."})
            elif kind == "organize":
                raw_plan = pending_payload.get("plan") or []
                plan_paths = [(Path(src), Path(dst)) for src, dst in raw_plan]
                result_msg = execute_folder_organization(plan_paths)
                self._send_json({"text": result_msg, "status": "Folder organized safely."})
            else:
                self._send_json({"text": "Unknown safety action.", "status": "Rejected."}, status=400)
            return

        if parsed_path == "/api/run":
            _clear_pending_action()
            cmd = str(data.get("cmd") or "").strip()
            if not cmd:
                self._send_json({"text": "", "status": "Ready"})
                return
            lower = cmd.lower()
            brain = NovaMemoryBrain(DB_PATH)

            if lower.startswith(("teach ", "remember ")) and len(cmd.split(" ", 1)) > 1:
                rule = cmd.split(" ", 1)[1].strip()
                brain.remember_correction("User preference", rule)
                save_memorized_fact(rule)
                self._send_json({"text": f"Got it. Memorized permanently: {rule}", "status": "Memory updated."})
                return

            if lower.rstrip(".!?") in ("memory", "what do you remember", "show memory"):
                rules = brain.list_rules()
                facts = get_all_memorized_facts()
                lines = [f"• {f}" for f in facts] + [f"• [{r['category']}] {r['rule']}" for r in rules]
                txt = "Nothing memorized yet. Tell me any fact or preference!" if not lines else "Here is what I remember:\n" + "\n".join(lines)
                self._send_json({"text": txt, "status": "Memory loaded."})
                return

            clauses = parse_compound_or_single_intents(cmd)

            # LLM intent classifier fallback ONLY when desktop/tool keywords are present
            if clauses is None and not lower.startswith("search ") and should_invoke_llm_classifier(cmd):
                intent = classify_intent_with_llm(cmd)
                tool = intent.get("tool", "chat")
                if tool == "screen_ocr":
                    q = str(intent.get("query") or "").strip() or f"Examine the extracted screen text and answer: {cmd}"
                    clauses = [{"kind": "screen_ocr", "query": q}]
                elif tool == "system" and intent.get("action") in (
                    "battery", "wifi", "volume_up", "volume_down", "volume_mute", "screenshot"
                ):
                    clauses = [{"kind": "sys_ctrl", "action": intent["action"]}]
                elif tool == "open_app" and intent.get("target"):
                    cand_t = str(intent["target"]).strip()
                    if _is_plausible_app_target(cand_t):
                        clauses = [{"kind": "open", "target": cand_t}]
                elif tool == "clipboard":
                    q = str(intent.get("query") or "").strip() or "Summarize or explain the copied clipboard content clearly."
                    clauses = [{"kind": "clipboard", "query": q}]
                elif tool == "reminder":
                    try:
                        dur_sec = int(intent.get("duration_seconds") or 0)
                    except (TypeError, ValueError):
                        dur_sec = 0
                    rem_task = str(intent.get("task") or "").strip()
                    if dur_sec > 0 and rem_task:
                        clauses = [{"kind": "reminder", "seconds": dur_sec, "task": rem_task}]
                elif tool == "file_qa" and intent.get("target"):
                    cand_p = str(intent["target"]).strip().strip('"').strip("'")
                    if _looks_like_real_path_token(cand_p, was_quoted=False):
                        q = str(intent.get("query") or "").strip() or "Provide a clear, concise summary of this file or document and its key points."
                        clauses = [{"kind": "file_qa", "path": cand_p, "query": q}]

            immediate_outputs: list[str] = []
            grounded_blocks: list[str] = []
            grounded_queries: list[str] = []
            staged_gate: dict | None = None
            staged_gate_id = ""

            if clauses:
                for clause_item in clauses:
                    c_kind = clause_item["kind"]
                    if c_kind == "health":
                        immediate_outputs.append(get_system_health_summary())
                    elif c_kind == "list_reminders":
                        immediate_outputs.append(list_active_reminders())
                    elif c_kind == "alarm":
                        # Store in SQLite (same reminders table, watcher fires it in-process too)
                        with DB_LOCK, open_db(DB_PATH) as _conn:
                            _conn.execute(
                                "INSERT INTO reminders (task, due_epoch, due_label, fired) VALUES (?, ?, ?, 0)",
                                (clause_item["task"], clause_item["epoch"], clause_item["label"]),
                            )
                            _conn.commit()
                        win_note = register_windows_alarm(
                            clause_item["task"], clause_item["dt"], clause_item["task"]
                        )
                        immediate_outputs.append(
                            f"Alarm set for {clause_item['label']} — {clause_item['task']}\n{win_note}"
                        )
                    elif c_kind == "reminder":
                        immediate_outputs.append(
                            create_reminder_from_seconds(clause_item["seconds"], clause_item["task"])
                        )
                    elif c_kind == "sys_ctrl":
                        immediate_outputs.append(control_windows_system(clause_item["action"]))
                    elif c_kind == "files":
                        immediate_outputs.append(inspect_folder(clause_item["folder"]))
                    elif c_kind == "organize":
                        folder_p, plan, preview = plan_folder_organization(clause_item["folder"])
                        immediate_outputs.append(preview)
                        if plan and staged_gate is None:
                            gate_msg = f"Safety Gate: Approve organizing {len(plan)} file(s) in {folder_p}?"
                            staged_gate = {
                                "kind": "organize",
                                "folder": str(folder_p),
                                "plan": [(str(s), str(d)) for s, d in plan],
                                "message": gate_msg,
                            }
                            staged_gate_id = _stage_pending_action(staged_gate)
                    elif c_kind == "browser":
                        if staged_gate is None:
                            gate_msg = f"Safety Gate: Allow NOVA to open {clause_item['url']} and {clause_item['goal']}?"
                            staged_gate = {
                                "kind": "browser",
                                "url": clause_item["url"],
                                "goal": clause_item["goal"],
                                "message": gate_msg,
                            }
                            staged_gate_id = _stage_pending_action(staged_gate)
                    elif c_kind == "open":
                        resolved_target, label = resolve_windows_launch_target(clause_item["target"])
                        if label.startswith("BLOCKED:"):
                            reason = label.split(":", 1)[-1]
                            immediate_outputs.append(f"Blocked by security policy: {reason}")
                        elif not resolved_target or label.startswith("NOT_FOUND:"):
                            missing = label.split(":", 1)[-1]
                            immediate_outputs.append(
                                f"PC app '{missing}' not found in APP_ALIASES or Windows Start Menu."
                            )
                        elif staged_gate is None:
                            gate_msg = f"Safety Gate: Allow NOVA to launch {label} on Windows?"
                            staged_gate = {
                                "kind": "open",
                                "raw_target": clause_item["target"],
                                "resolved_target": resolved_target,
                                "label": label,
                                "message": gate_msg,
                            }
                            staged_gate_id = _stage_pending_action(staged_gate)
                    elif c_kind == "screen_ocr":
                        ocr_text, ocr_status = capture_screen_ocr()
                        if ocr_text:
                            grounded_blocks.append(
                                f"ACTIVE WINDOWS SCREEN OCR TEXT ({ocr_status}):\n```\n{ocr_text}\n```"
                            )
                            grounded_queries.append(clause_item["query"])
                        else:
                            immediate_outputs.append(ocr_status)
                    elif c_kind == "clipboard":
                        clip_text, clip_status = get_windows_clipboard()
                        if clip_text:
                            grounded_blocks.append(
                                f"WINDOWS CLIPBOARD CONTENT ({clip_status}):\n```\n{clip_text}\n```"
                            )
                            grounded_queries.append(clause_item["query"])
                        else:
                            immediate_outputs.append(clip_status)
                    elif c_kind == "file_qa":
                        ctx_text, status_msg = read_target_context(clause_item["path"])
                        if ctx_text:
                            grounded_blocks.append(
                                f"LOCAL DOCUMENT / CODEBASE CONTEXT ({status_msg}):\n{ctx_text}"
                            )
                            grounded_queries.append(clause_item["query"])
                        else:
                            immediate_outputs.append(status_msg)

                if not grounded_blocks:
                    if staged_gate is not None:
                        save_chat_turn("user", cmd)
                        self._send_json({
                            "type": "safety",
                            "gate_id": staged_gate_id,
                            "message": staged_gate["message"],
                            "text": "\n\n".join(immediate_outputs),
                        })
                        return
                    if immediate_outputs:
                        self._send_json({
                            "text": "\n\n".join(immediate_outputs),
                            "status": "Completed.",
                        })
                        return

            extra_context_block = "\n\n".join(grounded_blocks)
            effective_user_query = "\n".join(grounded_queries) if grounded_queries else cmd
            has_grounded_context = bool(grounded_blocks)

            recent_history = get_recent_chat(limit=6)
            is_explicit_search = (not has_grounded_context) and lower.startswith("search ")
            should_search = False
            if has_grounded_context:
                resolved_query = effective_user_query
            elif is_explicit_search:
                should_search = True
                raw_search_topic = cmd[7:].strip()
                resolved_query = resolve_pronouns_with_history(raw_search_topic, recent_history)
            elif needs_live_search(cmd):
                should_search = True
                resolved_query = resolve_pronouns_with_history(cmd, recent_history)
            else:
                resolved_query = cmd
            save_chat_turn("user", cmd)

            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            client_disconnected = False

            def send_chunk(text: str):
                nonlocal client_disconnected
                if client_disconnected or not text:
                    return
                try:
                    encoded = text.encode("utf-8")
                    if not encoded:
                        return
                    self.wfile.write(f"{len(encoded):X}\r\n".encode("utf-8") + encoded + b"\r\n")
                    self.wfile.flush()
                except OSError:
                    client_disconnected = True
                    self.close_connection = True

            full_assistant_reply = ""
            try:
                if immediate_outputs:
                    prefix_txt = "\n\n".join(immediate_outputs) + "\n\n"
                    send_chunk(prefix_txt)
                    full_assistant_reply += prefix_txt

                web_results = None
                if should_search:
                    q = resolved_query[7:].strip() if (is_explicit_search and resolved_query.lower().startswith("search ")) else resolved_query.strip()
                    web_results = free_web_search(q)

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
                    "You are NOVA, a local desktop AI assistant wired into the user's Windows + WSL2 PC.\n"
                    f"{lang_instruction}\n"
                    "You have real local tools for Screen OCR, Windows app launching, battery/wifi/volume controls, clipboard reading, reminders, and file Q&A. "
                    "Never say 'as a text-based assistant I cannot access your screen or system information'. "
                    "CRITICAL: Never claim you set a reminder, launched an app, changed system settings, or read a file unless the actual tool output or extracted text is provided in this prompt. "
                    "If a user asks for a reminder without a clear duration (e.g. 'remind me tomorrow') or a file read without a valid path, ask them to specify the exact duration or file path. "
                    "If the user greets you, respond briefly and naturally without bringing up past topics unprompted."
                )

                messages = [{"role": "system", "content": system_prompt}]
                if not is_greeting and not has_grounded_context:
                    for turn in recent_history[-4:]:
                        messages.append({"role": turn["role"], "content": turn["content"]})

                user_payload = "\n\n".join(memory_block + [f"USER: {resolved_query}"])
                messages.append({"role": "user", "content": user_payload})

                ctx_size = OLLAMA_GROUNDED_NUM_CTX if len(extra_context_block) > 3500 else OLLAMA_NUM_CTX
                payload = {
                    "model": BRAIN_MODEL,
                    "stream": True,
                    "keep_alive": OLLAMA_KEEP_ALIVE,
                    "options": {
                        "num_ctx": ctx_size,
                        "num_thread": OLLAMA_NUM_THREAD,
                        "num_predict": 450,
                        "temperature": 0.3,
                    },
                    "messages": messages,
                }

                with requests.post(OLLAMA_CHAT_URL, json=payload, stream=True, timeout=120) as resp:
                    resp.raise_for_status()
                    for line in resp.iter_lines():
                        if client_disconnected:
                            self.close_connection = True
                            break
                        if not line:
                            continue
                        chunk = json.loads(line.decode("utf-8"))
                        token = chunk.get("message", {}).get("content", "")
                        if token:
                            full_assistant_reply += token
                            send_chunk(token)
                            if client_disconnected:
                                self.close_connection = True
                                break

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
                if client_disconnected:
                    self.close_connection = True
                else:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    except OSError:
                        self.close_connection = True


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


def prewarm_models():
    """Pre-warm Whisper and Ollama in the background after boot so the first command has zero cold-start delay."""
    try:
        get_whisper_model()
    except Exception:
        pass
    try:
        requests.post(
            OLLAMA_GEN_URL,
            json={
                "model": BRAIN_MODEL,
                "prompt": "",
                "stream": False,
                "keep_alive": OLLAMA_KEEP_ALIVE,
                "options": {"num_ctx": OLLAMA_NUM_CTX, "num_thread": OLLAMA_NUM_THREAD},
            },
            timeout=30,
        )
        print("[Prewarm] Whisper 'base' + Ollama qwen2.5:3b warmed (num_ctx=2048, keep_alive=5m).", flush=True)
    except Exception:
        pass


def main():
    init_conversation_db()
    threading.Thread(target=reminder_watcher_loop, daemon=True).start()
    threading.Thread(target=idle_model_reaper_loop, daemon=True).start()
    threading.Timer(2.0, prewarm_models).start()
    server = ThreadingHTTPServer(("0.0.0.0", HUD_PORT), NovaHUDHandler)
    url = f"http://127.0.0.1:{HUD_PORT}"
    print(f"NOVA Phase 11.1 HUD live at {url} (Keep this terminal open while using HUD)")
    threading.Timer(0.4, launch_windows_app_window, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping NOVA HUD...")
        server.shutdown()


if __name__ == "__main__":
    main()