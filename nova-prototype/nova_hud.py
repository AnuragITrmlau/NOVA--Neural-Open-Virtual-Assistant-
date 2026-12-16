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
    r"screenshot|open|launch|start|khol\w*|chalu|clipboard|remind\w*|file|pdf|docx|folder)\b)",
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
        return f"Examine the extracted screen text and answer the user's request clearly: {cmd}"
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
      <div class="subtitle">Phase 11.1 · LLM Intent Router + RapidOCR Screen Reader + System Controls</div>
    </div>
    <div class="header-controls">
      <button id="autoStopBtn" type="button" class="toggle-btn active">Auto-Stop: ON</button>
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
    <input id="cmdInput" type="text" placeholder="Ask naturally: 'what is on my screen?', 'check battery', 'open notepad', 'read clipboard'" autofocus />
    <button id="micBtn" type="button" class="mic-btn">Mic</button>
    <button id="runBtn" type="button" class="run-btn">Run</button>
  </div>

  <div class="status-row">
    <div id="statusLbl" class="status">Ready · Phase 11.1 RapidOCR Screen Reader + Smart Intent Router</div>
    <div id="meterWrap" class="meter-wrap"><div id="meterBar" class="meter-bar"></div></div>
  </div>

  <div id="safetyGate" class="safety-gate">
    <span id="safetyText" class="safety-text">Safety Gate: Approve action?</span>
    <div class="safety-actions">
      <button id="approveBtn" type="button" class="btn-approve">Approve</button>
      <button id="cancelBtn" type="button" class="btn-cancel">Cancel</button>
    </div>
  </div>

  <div id="outputBox" class="output">NOVA Online (Phase 11.1).
• Live Screen Reader (RapidOCR): Say or type 'what is on my screen', 'look at screen', or 'screen pe kya error hai'.
• Natural System Controls: 'what is my battery percentage', 'check wifi', 'volume up/down/mute', 'screenshot'.
• App & Compound Actions: 'open notepad', 'open antigravity', or 'look at screen and open notepad'.
• Reminders & Q&A: 'remind me in 15 minutes to push code', 'read clipboard', or 'read <path.pdf / .docx / .py>'.</div>

<script>
  const HUD_TOKEN = "__NOVA_HUD_TOKEN__";
  let currentGateId = "";
  let langMode = "auto";
  let ttsEnabled = true;
  let autoStopEnabled = true;
  let pollTimer = null;

  function novaFetch(url, options = {}) {
    const headers = Object.assign({}, options.headers || {}, {
      "X-Nova-Token": HUD_TOKEN
    });
    return fetch(url, Object.assign({}, options, { headers }));
  }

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
  const autoStopBtn = document.getElementById("autoStopBtn");
  const langSelect = document.getElementById("langSelect");
  const safetyGate = document.getElementById("safetyGate");
  const safetyText = document.getElementById("safetyText");

  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") sendCommand();
  });
  runBtn.addEventListener("click", sendCommand);
  micBtn.addEventListener("click", handleMicClick);
  ttsBtn.addEventListener("click", toggleTTS);
  autoStopBtn.addEventListener("click", toggleAutoStop);
  langSelect.addEventListener("change", changeLang);
  document.getElementById("approveBtn").addEventListener("click", () => decideSafety(true));
  document.getElementById("cancelBtn").addEventListener("click", () => decideSafety(false));

  if ("speechSynthesis" in window) {
    window.speechSynthesis.getVoices();
    window.speechSynthesis.onvoiceschanged = () => window.speechSynthesis.getVoices();
  }

  setInterval(async () => {
    try {
      const r = await novaFetch("/api/alerts");
      if (!r.ok) return;
      const data = await r.json();
      if (data.alerts && data.alerts.length) {
        for (const msg of data.alerts) {
          outputEl.textContent = msg + "\n\n" + outputEl.textContent;
          statusEl.textContent = "Reminder Alert!";
          speakText(msg);
        }
      }
    } catch (e) {}
  }, 3000);

  window.addEventListener("DOMContentLoaded", () => {
    const params = new URLSearchParams(window.location.search);
    if (params.get("autolisten") === "1") {
      window.history.replaceState({}, document.title, "/");
      setTimeout(() => {
        if (!isRecording) handleMicClick();
      }, 250);
    }
  });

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

  function toggleAutoStop() {
    autoStopEnabled = !autoStopEnabled;
    autoStopBtn.textContent = autoStopEnabled ? "Auto-Stop: ON" : "Auto-Stop: OFF";
    autoStopBtn.classList.toggle("active", autoStopEnabled);
  }

  async function changeLang() {
    langMode = langSelect.value;
    await novaFetch("/api/lang", {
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

        let speechDetected = false;
        let silenceStart = null;
        const recordStart = Date.now();

        meterInterval = setInterval(() => {
          analyser.getByteTimeDomainData(dataArr);
          let maxDev = 0;
          for (let i = 0; i < dataArr.length; i++) {
            const dev = Math.abs(dataArr[i] - 128);
            if (dev > maxDev) maxDev = dev;
          }
          const level = Math.min(100, Math.round((maxDev / 64) * 100));
          meterBar.style.width = level + "%";

          if (autoStopEnabled && isRecording) {
            if (level >= 14) {
              speechDetected = true;
              silenceStart = null;
            } else if (speechDetected) {
              if (!silenceStart) silenceStart = Date.now();
              else if (Date.now() - silenceStart > 1550) {
                handleMicClick();
              }
            } else if (Date.now() - recordStart > 9000) {
              handleMicClick();
            }
          }
        }, 80);

        isRecording = true;
        micBtn.textContent = "Stop";
        micBtn.classList.add("recording");
        statusEl.textContent = autoStopEnabled
          ? "Listening (Auto-Stop ON)... Speak once and pause."
          : "Listening... Speak clearly, then click Stop.";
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
      statusEl.textContent = "Transcribing with Whisper base...";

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
        const resp = await novaFetch("/api/stt", {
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
        const r = await novaFetch("/api/agent_status");
        if (!r.ok) return;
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
    currentGateId = "";
    safetyGate.classList.remove("active");
    outputEl.textContent = "";
    runBtn.disabled = true;
    statusEl.textContent = "Thinking & processing context...";

    try {
      const resp = await novaFetch("/api/run", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({cmd})
      });

      const contentType = resp.headers.get("content-type") || "";
      if (!resp.ok) {
        let errText = "Request failed (HTTP " + resp.status + ")";
        if (contentType.includes("application/json")) {
          const errData = await resp.json();
          errText = errData.error || errData.text || errText;
        }
        outputEl.textContent = errText;
        statusEl.textContent = "Error (" + resp.status + ")";
        return;
      }

      if (contentType.includes("application/json")) {
        const data = await resp.json();
        if (data.type === "safety") {
          currentGateId = data.gate_id || "";
          if (data.text) {
            outputEl.textContent = data.text;
          }
          safetyText.textContent = data.message;
          safetyGate.classList.add("active");
          statusEl.textContent = "Waiting for explicit user approval...";
          speakText(data.text ? (data.text + ". " + data.message) : data.message);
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
      fullReply += decoder.decode();
      outputEl.textContent = fullReply;
      statusEl.textContent = "Ready · Memory & Context Saved";
      speakText(fullReply);

      const gateResp = await novaFetch("/api/pending_gate");
      if (gateResp.ok) {
        const gateData = await gateResp.json();
        if (gateData.message && gateData.gate_id) {
          currentGateId = gateData.gate_id;
          safetyText.textContent = gateData.message;
          safetyGate.classList.add("active");
          statusEl.textContent = "Waiting for explicit user approval...";
        }
      }
    } catch (err) {
      outputEl.textContent = "HUD Connection Error: " + err;
      statusEl.textContent = "Error";
    } finally {
      runBtn.disabled = false;
      inputEl.focus();
    }
  }

  async function decideSafety(approved) {
    const gateId = currentGateId;
    currentGateId = "";
    safetyGate.classList.remove("active");
    statusEl.textContent = approved ? "Executing approved action..." : "Cancelled safely.";
    const resp = await novaFetch("/api/safety", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({approved, gate_id: gateId})
    });
    const data = await resp.json();
    outputEl.textContent = data.text || data.error || "";
    statusEl.textContent = data.status || (resp.ok ? "Ready" : "Rejected");
    if (resp.ok && data.poll) {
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