"""
NOVA Unified Core Router (Single Source of Truth)
Routes all user commands from both nova_hud.py and nova_agent.py in strict deterministic order
before falling back to gated web search or context-injected LLM inference.

Strict Response Contract:
    {
        "ok": bool,
        "source": str,   # clock | alarm | reminder | os | browser | action | search | llm | memory
        "text": str,
        "data": dict,
        "requires_approval": bool,
    }
"""
import concurrent.futures
import difflib
import json
import os
import re
import subprocess
import sys
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import requests

from agent_browser import run_multi_step_task
from core.action_loader import get_loaded_actions, list_actions, match_and_run_action
from file_rag import normalize_to_wsl_path, read_target_context
from memory.cerebro_graph import CerebroGraph
from memory_brain import DB_LOCK, DB_PATH as DEFAULT_DB_PATH, NovaMemoryBrain, open_db
from tools_os import free_web_search, inspect_folder, plan_folder_organization
from win_bridge import (
    POWERSHELL_EXE,
    _run_ps_encoded,
    capture_screen_ocr,
    control_windows_system,
    get_windows_clipboard,
    launch_resolved_target,
    register_windows_alarm,
    resolve_windows_launch_target,
)

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
OLLAMA_GEN_URL = "http://localhost:11434/api/generate"
BRAIN_MODEL = "qwen2.5:3b"
OLLAMA_NUM_CTX = 2048
OLLAMA_GROUNDED_NUM_CTX = 3072
OLLAMA_NUM_THREAD = 4
OLLAMA_KEEP_ALIVE = "5m"
MAX_REMINDER_SECONDS = 365 * 24 * 3600


def _make_response(
    ok: bool,
    source: str,
    text: str,
    data: Optional[dict] = None,
    requires_approval: bool = False,
) -> dict:
    return {
        "ok": bool(ok),
        "source": source,
        "text": text,
        "data": data if data is not None else {},
        "requires_approval": bool(requires_approval),
    }


# ---------------------------------------------------------------------------
# 0. Fuzzy / Typo-Tolerant Fast-Path Normalizer
# ---------------------------------------------------------------------------
_FUZZY_CANONICAL_VOCAB = (
    "alarm",
    "timer",
    "reminder",
    "battery",
    "volume",
    "brightness",
    "screenshot",
    "clipboard",
    "wifi",
    "browser",
    "search",
)

_PROTECTED_VALID_WORDS = {
    "time", "date", "file", "files", "open", "start", "close", "check",
    "what", "whats", "when", "where", "which", "work", "window", "write",
    "read", "note", "notes", "code", "mail", "play", "stop", "help",
    "browse", "reach", "teach", "each", "march", "branch", "speech", "watch",
}

_EXACT_TYPO_REPAIRS = {
    "alam": "alarm",
    "alrm": "alarm",
    "alram": "alarm",
    "timr": "timer",
    "remndr": "reminder",
    "remnder": "reminder",
    "batry": "battery",
    "batery": "battery",
    "vol": "volume",
    "volum": "volume",
    "bright": "brightness",
    "brightnes": "brightness",
    "broswer": "browser",
    "brower": "browser",
    "browsr": "browser",
    "serch": "search",
    "seach": "search",
    "srch": "search",
}

CREATOR_PROFILE_PATH = Path(__file__).resolve().parent.parent / "config" / "creator_profile.json"
_CREATOR_CACHE: Dict[str, object] = {"mtime": -1.0, "data": {}}


def load_creator_profile() -> Dict[str, str]:
    """Load config/creator_profile.json with lightweight mtime caching."""
    try:
        if not CREATOR_PROFILE_PATH.is_file():
            return {}
        st_mtime = CREATOR_PROFILE_PATH.stat().st_mtime
        if _CREATOR_CACHE["mtime"] == st_mtime and isinstance(_CREATOR_CACHE["data"], dict):
            return dict(_CREATOR_CACHE["data"])  # type: ignore[arg-type]
        parsed = json.loads(CREATOR_PROFILE_PATH.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            clean = {str(k): str(v) for k, v in parsed.items() if v is not None}
            _CREATOR_CACHE["mtime"] = st_mtime
            _CREATOR_CACHE["data"] = clean
            return dict(clean)
    except Exception:
        pass
    return {}


def _normalize_fuzzy_typos(text: str) -> str:
    """Repair common single-word typos outside quotes for deterministic fast-path matching."""
    if not text:
        return ""
    tokens = re.split(r"(\s+)", text)
    in_quote = False
    out: List[str] = []
    for tok in tokens:
        if not tok or tok.isspace():
            out.append(tok)
            continue
        if tok.count('"') % 2 == 1 or tok.count("'") % 2 == 1:
            in_quote = not in_quote
            out.append(tok)
            continue
        if in_quote or "/" in tok or "\\" in tok or "." in tok:
            out.append(tok)
            continue

        m = re.match(r"^([^A-Za-z]*)([A-Za-z]+)([^A-Za-z]*)$", tok)
        if not m:
            out.append(tok)
            continue
        prefix, word, suffix = m.groups()
        low = word.lower()
        if low in _PROTECTED_VALID_WORDS or low in _FUZZY_CANONICAL_VOCAB:
            out.append(tok)
            continue
        if low in _EXACT_TYPO_REPAIRS:
            out.append(f"{prefix}{_EXACT_TYPO_REPAIRS[low]}{suffix}")
            continue
        if len(low) >= 4:
            matches = difflib.get_close_matches(low, _FUZZY_CANONICAL_VOCAB, n=1, cutoff=0.75)
            if matches:
                out.append(f"{prefix}{matches[0]}{suffix}")
                continue
        out.append(tok)
    return "".join(out)


# ---------------------------------------------------------------------------
# 1. Live Clock / Date (Deterministic)
# ---------------------------------------------------------------------------
_LIVE_TIME_RE = re.compile(
    r"^(?:(?:hey\s+nova|nova|please|can\s+you|tell\s+me)\s+)*"
    r"(?:"
    r"(?:time|date)"
    r"|(?:what(?:'s|s|\s+is)\s+(?:the\s+)?(?:current\s+)?(?:local\s+)?(?:time|date)(?:\s+(?:now|today|right\s+now))?)"
    r"|(?:what\s+time\s+is\s+it(?:\s+now|\s+right\s+now)?)"
    r"|(?:what\s+day\s+is\s+(?:it|today))"
    r"|(?:(?:current|local)\s+(?:time|date)(?:\s+now)?)"
    r"|(?:(?:time|date)\s+(?:now|today))"
    r"|(?:today(?:'s|s)?\s+date)"
    r"|(?:abhi\s+(?:kya\s+)?time\s+hai|kitne\s+baje\s+hai|aaj\s+(?:kya\s+|ki\s+)?(?:date|tarikh)\s*(?:kya\s*)?hai)"
    r")$",
    re.IGNORECASE,
)


def parse_live_datetime_query(cmd: str) -> Optional[str]:
    low = cmd.strip().lower().rstrip(".!?")
    if not _LIVE_TIME_RE.match(low):
        return None
    now = datetime.now()
    return f"Current local date & time: {now.strftime('%A, %B %d, %Y — %I:%M:%S %p')}"


# ---------------------------------------------------------------------------
# 2. Alarms & Reminders (Deterministic)
# ---------------------------------------------------------------------------
def parse_alarm_time_spec(cmd: str) -> Optional[dict]:
    s = cmd.strip()
    alarm_m = re.match(
        r"^(?:(?:please|can\s+you|could\s+you|nova)\s+)?"
        r"(?:(?:schedule|set|create|add)\s+(?:an?\s+)?)?"
        r"(?:alarm|alert|wake(?:\s+me)?(?:\s+up)?)"
        r"(?:\s+(?:for|at))?\s+(.+)$",
        s,
        re.IGNORECASE,
    )
    if not alarm_m:
        return None
    rest = alarm_m.group(1).strip()
    task_m = re.search(r"\s+(?:to|for|that)\s+(.+)$", rest, re.IGNORECASE)
    task = task_m.group(1).strip() if task_m else "Alarm"
    time_str = rest[:task_m.start()].strip() if task_m else rest
    is_tomorrow = bool(re.search(r"\btomorrow\b", time_str, re.IGNORECASE))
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
    if is_tomorrow or target <= now:
        target += timedelta(days=1)
    if target <= now:
        return None
    label = target.strftime("%I:%M %p, %a %b %d")
    return {"epoch": target.timestamp(), "label": label, "task": task, "dt": target}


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


def parse_reminder_spec(cmd: str) -> Optional[dict]:
    s = cmd.strip()
    patterns = [
        (
            r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?remind\s+me\s+in\s+(\d+)\s*"
            r"(sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days)\s+(?:to\s+|for\s+|that\s+)?(.+)$",
            (1, 2, 3),
        ),
        (
            r"^(?:please\s+|can\s+you\s+|could\s+you\s+)?remind\s+me\s+(?:to\s+|about\s+)(.+?)\s+in\s+(\d+)\s*"
            r"(sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days)[.!?]*$",
            (2, 3, 1),
        ),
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
            return {"seconds": _unit_to_seconds(amount, unit), "task": task}
    return None


def create_reminder_from_seconds(total_seconds: int, task: str, db_path: str | Path = DEFAULT_DB_PATH) -> str:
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
    with DB_LOCK, open_db(db_path) as conn:
        conn.execute(
            "INSERT INTO reminders (task, due_epoch, due_label, fired) VALUES (?, ?, ?, 0)",
            (clean_task, due_epoch, due_label),
        )
        conn.commit()
    return f"Reminder set for {due_label}: {clean_task}"


def list_active_reminders(db_path: str | Path = DEFAULT_DB_PATH) -> str:
    with DB_LOCK, open_db(db_path) as conn:
        rows = conn.execute(
            "SELECT task, due_label FROM reminders WHERE fired = 0 ORDER BY due_epoch ASC"
        ).fetchall()
    if not rows:
        return "No active reminders right now."
    return "Active Reminders:\n" + "\n".join(f"• {r[1]} — {r[0]}" for r in rows)


# ---------------------------------------------------------------------------
# 3. Explicit OS, System Controls, File/Screen/Clipboard & Process Helpers
# ---------------------------------------------------------------------------
_CONCEPTUAL_QUESTION_RE = re.compile(
    r"^(?:how\s+(?:to|do\s+i|can\s+i|does)|why\s+(?:does|do|is|are)|what\s+is\s+the\s+difference|"
    r"explain\s+(?:how|why|what)|write\s+(?:a\s+)?(?:python|js|javascript|bash|powershell|code|script|function)|"
    r"create\s+(?:a\s+)?(?:script|program|function))\b",
    re.IGNORECASE,
)

_NON_APP_OPEN_TARGETS = re.compile(
    r"^(?:what|why|how|who|when|where|kya|kaun|kaise|"
    r"source\b|closed\s+source|over$|up$|a\s+|an\s+|"
    r"pad\b|timer\b|port\b|pr\b|pull\s+request|issue\b|discussion\b|question\b|account\b)",
    re.IGNORECASE,
)


def _is_plausible_app_target(target: str) -> bool:
    t = target.strip()
    if not t or len(t.split()) > 4:
        return False
    if re.search(r"\b(?:and|then|aur)\b", t, re.IGNORECASE):
        return False
    if _NON_APP_OPEN_TARGETS.match(t):
        return False
    return True


def extract_windows_open_target(cmd: str) -> Optional[str]:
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
        if normalize_to_wsl_path(clean).exists():
            return True
    except Exception:
        pass
    return was_quoted and ("." in clean or "/" in clean or "\\" in clean)


def parse_file_qa_command(cmd: str) -> Optional[Tuple[str, str]]:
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


def parse_clipboard_command(cmd: str) -> Optional[str]:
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


def parse_screen_ocr_command(cmd: str) -> Optional[str]:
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


def parse_system_control_command(cmd: str) -> Optional[str]:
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


def get_system_health_summary() -> str:
    if sys.platform == "win32":
        try:
            import psutil  # type: ignore

            vm = psutil.virtual_memory()
            ram_info = f"Win11 RAM: {vm.used / (1024**3):.1f} GB used / {vm.total / (1024**3):.1f} GB total ({vm.percent}%)"
            up_sec = max(0, int(datetime.now().timestamp() - psutil.boot_time()))
            hrs, rem = divmod(up_sec, 3600)
            mins = rem // 60
            uptime_info = f"up {hrs}h {mins}m"
        except Exception:
            ram_info = "Win11 RAM info unavailable"
            uptime_info = "uptime unavailable"
        try:
            r = requests.get("http://127.0.0.1:11434/api/tags", timeout=1.5)
            ollama_ok = "Running" if r.status_code == 200 else "Stopped"
        except Exception:
            ollama_ok = "Stopped"
        return f"System Health:\n• {ram_info}\n• Uptime: {uptime_info}\n• Ollama Engine: {ollama_ok}\n• Active Model: {BRAIN_MODEL}"

    try:
        mem_out = subprocess.check_output(["free", "-h"], text=True).splitlines()
        ram_line = mem_out[1].split() if len(mem_out) > 1 else []
        ram_info = f"WSL2 RAM: {ram_line[2]} used / {ram_line[1]} total" if len(ram_line) >= 3 else "RAM info unavailable"
        uptime_info = subprocess.check_output(["uptime", "-p"], text=True).strip()
        ollama_ok = "Running" if subprocess.call(["pgrep", "-x", "ollama"], stdout=subprocess.DEVNULL) == 0 else "Stopped"
        return f"System Health:\n• {ram_info}\n• Uptime: {uptime_info}\n• Ollama Engine: {ollama_ok}\n• Active Model: {BRAIN_MODEL}"
    except Exception as exc:
        return f"System check error: {exc}"


def list_processes_summary() -> str:
    if sys.platform == "win32":
        try:
            import psutil  # type: ignore

            procs = []
            for p in psutil.process_iter(["pid", "name", "memory_percent"]):
                try:
                    procs.append((p.info["memory_percent"] or 0.0, p.info["pid"], p.info["name"] or ""))
                except Exception:
                    pass
            procs.sort(reverse=True)
            lines = [f"{pid:>7}  {mem:5.1f}%  {name}" for mem, pid, name in procs[:12]]
            return "Top Windows Processes:\n" + "\n".join(lines)
        except Exception as exc:
            return f"Process list error: {exc}"

    try:
        out = subprocess.check_output(["ps", "-eo", "pid,comm,%cpu,%mem", "--sort=-%mem"], text=True)
        lines = out.strip().splitlines()[:12]
        return "Top WSL2 Processes:\n" + "\n".join(lines)
    except Exception as exc:
        return f"Process list error: {exc}"


# ---------------------------------------------------------------------------
# 4. Browser Automation (_parse_browser_intent & _run_browser_safe)
# ---------------------------------------------------------------------------
_BROWSER_TRIGGER_RE = re.compile(
    r"\b(?:go\s+to|browse(?:\s+to)?|visit|navigate\s+to|click\s+on|fill\s+form\s+on)\b",
    re.IGNORECASE,
)


def parse_browser_web_search_command(cmd: str) -> Optional[str]:
    """Match natural 'search on browser about <query>' / 'search <query> on browser' commands."""
    s = cmd.strip().rstrip(".!?")
    if _CONCEPTUAL_QUESTION_RE.match(s):
        return None
    patterns = (
        # "search on browser about X", "search in chrome for X"
        r"^(?:(?:hey\s+nova|nova|please|kindly|can\s+you|could\s+you)\s+)*"
        r"(?:find|search|look\s+up)\s+(?:on|in)\s+(?:the\s+|my\s+)?(?:web\s+browser|browser|chrome|google\s+chrome|edge)(?:\s+(?:about|for))?\s+(.+)$",
        # "search X on browser", "search about X in browser"
        r"^(?:(?:hey\s+nova|nova|please|kindly|can\s+you|could\s+you)\s+)*"
        r"(?:find|search(?:\s+(?:for|about))?|look\s+up)\s+(.+?)\s+(?:on|in)\s+(?:the\s+|my\s+)?(?:web\s+browser|browser|chrome|google\s+chrome|edge)$",
        # "open browser and search about X"
        r"^(?:(?:hey\s+nova|nova|please|kindly|can\s+you|could\s+you)\s+)*"
        r"(?:open|launch|start)\s+(?:the\s+|my\s+)?(?:web\s+browser|browser|chrome|google\s+chrome|edge)\s+(?:and|to)\s+(?:find|search|look\s+up)(?:\s+(?:for|about))?\s+(.+)$",
        # Hinglish: "browser par X search karo", "browser me X ke baare me search karo"
        r"^(?:(?:hey\s+nova|nova|bhai|yaar|please)\s+)*"
        r"(?:web\s+browser|browser|chrome|edge)\s+(?:par|pe|mein|me|on|in)\s+(.+?)(?:\s+ke\s+baare\s+(?:mein|me))?\s+search\s*(?:karo|kar\s+do|kar|karein)?$",
    )
    for pat in patterns:
        m = re.match(pat, s, re.IGNORECASE)
        if m:
            q = m.group(1).strip().strip('"').strip("'")
            if q:
                return q
    return None


def _open_browser_search(query: str) -> Tuple[str, str]:
    url = f"https://www.google.com/search?q={quote_plus(query)}"
    opened = False
    if sys.platform == "win32":
        try:
            opened = bool(webbrowser.open(url))
        except Exception:
            opened = False
    if not opened:
        launch_resolved_target(url, f"Browser Search ({query})")
    return url, f"Opened browser search for '{query}' -> {url}"


def detect_natural_browser_command(cmd: str) -> Optional[Tuple[str, str]]:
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


def _parse_browser_intent(text: str) -> Tuple[Optional[str], Optional[str]]:
    """Return (url, goal) for natural-language browser phrases, else (None, None)."""
    m = re.search(r"https?://\S+", text)
    if m and _BROWSER_TRIGGER_RE.search(text):
        return m.group(0).rstrip(".,;"), text
    m2 = re.search(
        r"\b(?:go\s+to|browse(?:\s+to)?|visit|navigate\s+to)\s+((?:www\.)?[\w-]+\.[\w.]{2,}(?:/\S*)?)",
        text,
        re.IGNORECASE,
    )
    if m2:
        url = m2.group(1).rstrip(".,;")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return url, text
    return None, None


def _run_browser_safe(url: str, goal: str, timeout: int = 120) -> str:
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(run_multi_step_task, url, goal)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return f"Browser task timed out after {timeout}s."
        except Exception as exc:
            return f"Browser error: {str(exc).splitlines()[0]}"


# ---------------------------------------------------------------------------
# 6. Strictly Gated Web Search
# ---------------------------------------------------------------------------
_IMPERATIVE_ACTION_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+|nova\s+)?(?:set|schedule|open|check|remind|alarm|timer|run|kill|launch|start|activate|create|remember|forget|recall)\b",
    re.IGNORECASE,
)

_EXPLICIT_SEARCH_RE = re.compile(
    r"(?:^(?:search|google)\s+\S+"
    r"|\b(?:weather|price\s+of|who\s+is|kon\s+hai|kaun\s+hai|latest\s+news|breaking\s+news|current\s+price|release\s+date)\b)",
    re.IGNORECASE,
)


_SELF_OR_CREATOR_RE = re.compile(
    r"\b(?:your\s+(?:boss|creator|maker|owner|developer|author|founder|architect)|"
    r"who\s+(?:created|made|built|developed|coded|owns)\s+(?:you|nova)|"
    r"who\s+is\s+nova(?:'s)?\s+(?:boss|creator|maker|developer)|"
    r"mere\s+baare\s+me(?:in)?|mera\s+naam\s+kya|tumhara\s+(?:boss|creator|malik)|"
    r"tera\s+(?:boss|creator|malik)|tumhe\s+kisne\s+banaya|tujhe\s+kisne\s+banaya|"
    r"who\s+am\s+i|tell\s+me\s+about\s+myself)\b",
    re.IGNORECASE,
)


def parse_creator_identity_query(cmd: str, lang_mode: str = "auto") -> Optional[dict]:
    """Deterministically recall Creator / Boss identity from config/creator_profile.json + CerebroGraph."""
    s = (cmd or "").strip().rstrip(".!?")
    if not s or not _SELF_OR_CREATOR_RE.search(s):
        return None
    profile = load_creator_profile()
    if not profile:
        return None

    cerebro_hits: List[dict] = []
    try:
        g = CerebroGraph()
        cerebro_hits = g.recall(f"{profile.get('name', 'Anurag Mahendra Pasi')} Boss Creator NOVA Moraa Studios", top_k=3)
    except Exception:
        cerebro_hits = []

    name = profile.get("name", "Anurag Mahendra Pasi")
    title = profile.get("title", "Boss / Creator of NOVA")
    role = profile.get("role", "AI/ML Engineer & Senior Engineer at Moraa Studios")
    location = profile.get("location", "Mumbai / Virar, India")
    education = profile.get("education", "B.Tech IT, Dr. Ram Manohar Lohia Avadh University")

    eff_lang = detect_reply_language(s, lang_mode)
    is_self_ask = bool(re.search(r"\b(?:mere\s+baare|mera\s+naam|who\s+am\s+i|about\s+myself)\b", s, re.I))

    if eff_lang == "hinglish":
        if is_self_ask:
            reply = (
                f"Aap {name} ho — NOVA ke Boss aur Creator! "
                f"Aap Moraa Studios mein {role} ho, {location} se ho, "
                f"aur aapne {education} ki hai."
            )
        else:
            reply = (
                f"Mere Boss aur Creator {name} hain ({role}), "
                f"based in {location} (Education: {education})."
            )
    else:
        if is_self_ask:
            reply = (
                f"You are {name} ({title}) — {role}, based in {location}, "
                f"with a {education}."
            )
        else:
            reply = (
                f"My Boss and Creator is {name} — {role}, based in {location} "
                f"(Education: {education})."
            )

    return _make_response(
        True,
        "memory",
        reply,
        data={"creator_profile": profile, "cerebro_hits": cerebro_hits},
    )


def needs_live_search(query: str) -> bool:
    q = (query or "").strip()
    if len(q.split()) < 2:
        return False
    if _IMPERATIVE_ACTION_RE.match(q) or _SELF_OR_CREATOR_RE.search(q):
        return False
    code_hints = ("write a python", "write code", "fix this error", "traceback", "script for", "function to")
    if any(c in q.lower() for c in code_hints):
        return False
    return bool(_EXPLICIT_SEARCH_RE.search(q))


# ---------------------------------------------------------------------------
# 7. Dynamic Context-Injected LLM Prompt Builder & Helpers
# ---------------------------------------------------------------------------
def detect_reply_language(user_text: str, mode: str = "auto") -> str:
    if mode in ("en", "hi", "hinglish"):
        return mode
    if re.search(r"[\u0900-\u097F]", user_text):
        return "hi"
    hindi_markers = {
        "kya", "hai", "hain", "kon", "kaun", "kaise", "kaisa", "kaisi", "kyu", "kyun",
        "mujhe", "mera", "meri", "mere", "tum", "aap", "bata", "batao", "karo", "kar",
        "nahi", "haan", "achha", "accha", "bhai", "yaar", "ke", "ka", "ki", "ko", "mein",
        "par", "se", "aur", "lekin", "abhi", "uska", "unka", "iska", "baare",
    }
    words = set(re.findall(r"[a-zA-Z]+", user_text.lower()))
    if words & hindi_markers:
        return "hinglish"
    return "en"


def build_dynamic_system_prompt(user_text: str, lang_mode: str = "auto") -> str:
    now_str = datetime.now().strftime("%A, %B %d, %Y %I:%M:%S %p")
    effective_lang = detect_reply_language(user_text, lang_mode)
    user_has_devanagari = bool(re.search(r"[\u0900-\u097F]", user_text or ""))
    if effective_lang == "en":
        lang_instruction = (
            "Reply ONLY in clear, natural English using the Roman/Latin alphabet. "
            "NEVER switch to Devanagari script."
        )
    elif effective_lang == "hi" and (user_has_devanagari or lang_mode == "hi"):
        lang_instruction = "Reply in clear, natural Hindi (Devanagari script) without repeating phrases."
    else:
        lang_instruction = (
            "Reply ONLY in natural, conversational Romanized Hinglish (Hindi + English written strictly in the "
            "English/Roman alphabet, e.g. 'Haan boss, batao kya karna hai'). "
            "NEVER output Devanagari/Hindi script characters unless the user wrote in Devanagari, and never repeat phrases."
        )

    loaded_names = [a["tool"] for a in list_actions()]
    actions_str = ", ".join(loaded_names) if loaded_names else "none"
    env_str = "Native Windows 11" if sys.platform == "win32" else "Windows 11 + WSL2 Ubuntu"

    profile = load_creator_profile()
    creator_line = ""
    if profile.get("name"):
        creator_line = (
            f"Creator / Boss Identity: {profile.get('name')} ({profile.get('title', 'Boss / Creator of NOVA')}) — "
            f"{profile.get('role', '')}; Location: {profile.get('location', '')}; "
            f"Education: {profile.get('education', '')}.\n"
        )

    return (
        f"You are NOVA, a local desktop AI assistant running on {env_str}.\n"
        f"Current local date & time: {now_str}\n"
        f"Environment: {env_str}\n"
        f"{creator_line}"
        f"Loaded Actions: {actions_str}\n"
        f"{lang_instruction}\n"
        "You have real local tools for Live Clock, Alarms, Reminders, Screen OCR, Windows app launching, "
        "battery/wifi/volume controls, clipboard reading, file Q&A, browser automation, and action modules.\n"
        "CRITICAL RULES:\n"
        "- NEVER output placeholders like [insert current time here], [DATE], or [TIME].\n"
        "- Match the user's script: use English or Romanized Hinglish (Latin alphabet) by default; avoid Devanagari unless the user writes in Devanagari.\n"
        "- Never say 'as a text-based assistant I cannot access your screen or system information'.\n"
        "- NEVER pretend to open apps, websites, or browsers, or claim you set an alarm/reminder or read a file in plain text unless tool output is present."
    )


def _call_ollama_sync(messages: List[dict], num_ctx: int = OLLAMA_NUM_CTX) -> str:
    payload = {
        "model": BRAIN_MODEL,
        "stream": False,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {
            "num_ctx": num_ctx,
            "num_thread": OLLAMA_NUM_THREAD,
            "num_predict": 450,
            "temperature": 0.3,
            "repeat_penalty": 1.15,
        },
        "messages": messages,
    }
    resp = requests.post(OLLAMA_CHAT_URL, json=payload, timeout=120)
    resp.raise_for_status()
    return resp.json().get("message", {}).get("content", "").strip()


# ---------------------------------------------------------------------------
# Compound Clause Splitter & Unified Router Entrypoint
# ---------------------------------------------------------------------------
_COMPOUND_CONJ_RE = re.compile(r"\s+(?:and\s+then|and|then|aur)\s+", re.IGNORECASE)


def _find_conjunction_spans_outside_quotes(text: str) -> List[Tuple[int, int]]:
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
    return [m.span() for m in _COMPOUND_CONJ_RE.finditer("".join(masked))]


def _parse_single_deterministic(clause: str) -> Optional[dict]:
    c = clause.strip()
    if not c:
        return None
    low = c.lower().rstrip(".!?")

    # 1. Live Clock / Date
    dt_ans = parse_live_datetime_query(c)
    if dt_ans is not None:
        return {"kind": "clock", "answer": dt_ans}

    # 2. Alarms & Reminders
    alarm_spec = parse_alarm_time_spec(c)
    if alarm_spec:
        return {"kind": "alarm", **alarm_spec}

    rem_spec = parse_reminder_spec(c)
    if rem_spec:
        return {"kind": "reminder", "seconds": rem_spec["seconds"], "task": rem_spec["task"]}

    if low in ("reminders", "show reminders", "my reminders"):
        return {"kind": "list_reminders"}

    # 3. Explicit OS & System Controls
    if low in ("system status", "health", "check system", "ram status"):
        return {"kind": "health"}
    if low in ("list processes", "show processes", "processes", "ps"):
        return {"kind": "ps"}
    m_kill = re.match(r"^(?:kill\s+process|kill\s+pid)\s+(\S+)$", low)
    if m_kill:
        return {"kind": "kill_process", "target": m_kill.group(1)}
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

    cq = parse_clipboard_command(c)
    if cq is not None:
        return {"kind": "clipboard", "query": cq}

    fq = parse_file_qa_command(c)
    if fq is not None:
        return {"kind": "file_qa", "path": fq[0], "query": fq[1]}

    # 4. Browser Automation (check before generic `open` when URL/browse verb present)
    bw_search = parse_browser_web_search_command(c)
    if bw_search:
        return {"kind": "browser_search", "query": bw_search}

    b_url, b_goal = _parse_browser_intent(c)
    if b_url:
        return {"kind": "browser", "url": b_url, "goal": b_goal or c}

    nb = detect_natural_browser_command(c)
    if nb:
        return {"kind": "browser", "url": nb[0], "goal": nb[1]}

    if low.startswith("do "):
        parts = c.split(" ", 2)
        if len(parts) >= 3 and parts[1].strip() and parts[2].strip():
            raw_u = parts[1].strip()
            url_arg = raw_u if raw_u.startswith(("http://", "https://")) else f"https://{raw_u}"
            return {"kind": "browser", "url": url_arg, "goal": parts[2].strip()}

    ot = extract_windows_open_target(c)
    if ot is not None:
        return {"kind": "open", "target": ot}

    return None


def parse_compound_or_single_intents(cmd: str) -> Optional[List[dict]]:
    spans = _find_conjunction_spans_outside_quotes(cmd)
    if spans:
        parts = []
        last_idx = 0
        for start, end in spans:
            parts.append(cmd[last_idx:start].strip())
            last_idx = end
        parts.append(cmd[last_idx:].strip())

        if 2 <= len(parts) <= 4:
            parsed_all = [_parse_single_deterministic(p) for p in parts]
            if all(p is not None for p in parsed_all):
                return [p for p in parsed_all if p is not None]

        for start, end in reversed(spans):
            left_intent = _parse_single_deterministic(cmd[:start])
            right_intent = _parse_single_deterministic(cmd[end:])
            if left_intent is not None and right_intent is not None:
                return [left_intent, right_intent]

    single = _parse_single_deterministic(cmd)
    return [single] if single is not None else None


_DESTRUCTIVE_SHELL_RE = re.compile(
    r"(?:"
    # File / directory deletion & wiping (bash, cmd, PowerShell + aliases + slash-attached flags like del/f/q)
    r"\b(?:rm|ri|del|erase|rd|rmdir|unlink|shred)(?:\s+|/|$)"
    r"|\b(?:Remove-Item|Remove-ItemProperty|Clear-Content|Clear-Item|Clear-RecycleBin|clc|cli)\b"
    # Disk, partition, volume, boot, shadow-copy & encryption destructors
    r"|\b(?:format(?:\.com|\.exe)?(?:\s+|/|$)|Format-Volume|Clear-Disk|Initialize-Disk|diskpart|bcdedit|vssadmin|wbadmin|cipher\s+/w)"
    # Arbitrary / obfuscated code execution & download cradles
    r"|\b(?:iex|Invoke-Expression|icm|Invoke-Command|Start-BitsTransfer)\b"
    r"|(?:^|\s)-(?:e|ec|enc|encodedcommand)(?:\s+|$)"
    r"|FromBase64String|DownloadString|DownloadFile"
    r"|(?:^|[;|&\s])[&.]\s*\("
    # Process termination, power state, registry, services, tasks, accounts, ACLs & firewall/defender
    r"|\b(?:shutdown|restart|Stop-Computer|Restart-Computer|taskkill|Stop-Process|spps|kill)\b"
    r"|\b(?:reg(?:\.exe)?\s+(?:add|delete|import|restore|load|unload)|New-ItemProperty|Set-ItemProperty|Remove-ItemProperty)\b"
    r"|\b(?:sc(?:\.exe)?\s+(?:stop|delete|config|create)|New-Service|Stop-Service|Set-Service)\b"
    r"|\b(?:schtasks(?:\.exe)?\s+/(?:create|delete|change)|Register-ScheduledTask|Unregister-ScheduledTask)\b"
    r"|\b(?:net(?:\.exe)?\s+(?:user|localgroup|stop)|New-LocalUser|Remove-LocalUser|Add-LocalGroupMember)\b"
    r"|\b(?:chmod|chown|sudo|takeown|icacls|Set-ExecutionPolicy|Set-MpPreference|Remove-NetFirewallRule|Disable-NetAdapter)\b"
    r")",
    re.IGNORECASE,
)


def is_destructive_shell_command(command: str) -> bool:
    raw = (command or "").strip()
    if not raw:
        return False
    # Defeat PowerShell backtick (`R`e`m`o`v`e-Item) and quote-splitting ('de'+'l') obfuscation
    deobfuscated = raw.replace("`", "").replace("^", "")
    collapsed_quotes = re.sub(r"""(['"])\s*\+\s*\1""", "", deobfuscated)
    stripped_quotes = collapsed_quotes.replace("'", "").replace('"', "")
    return bool(
        _DESTRUCTIVE_SHELL_RE.search(raw)
        or _DESTRUCTIVE_SHELL_RE.search(deobfuscated)
        or _DESTRUCTIVE_SHELL_RE.search(stripped_quotes)
    )


def execute_shell_command(shell: str, command: str, timeout: int = 12) -> Tuple[bool, str]:
    default_shell = "powershell" if sys.platform == "win32" else "bash"
    sh = (shell or default_shell).strip().lower()
    cmd_str = (command or "").strip()
    if not cmd_str:
        return False, "Empty shell command."
    if sh == "cmd" and sys.platform == "win32":
        try:
            proc = subprocess.run(["cmd.exe", "/c", cmd_str], capture_output=True, text=True, timeout=timeout)
            text = (proc.stdout or "").strip() or (proc.stderr or "").strip() or f"cmd exited with code {proc.returncode}."
            return proc.returncode == 0, text[:6000]
        except Exception as exc:
            return False, f"CMD execution error: {exc}"
    if sh in ("powershell", "ps", "pwsh") or sys.platform == "win32":
        if not os.path.exists(POWERSHELL_EXE):
            return False, "Windows PowerShell unavailable."
        try:
            rc, out, err = _run_ps_encoded(cmd_str, timeout=timeout)
            text = out or err or f"PowerShell exited with code {rc}."
            return rc == 0, text[:6000]
        except Exception as exc:
            return False, f"PowerShell execution error: {exc}"
    try:
        proc = subprocess.run(
            ["bash", "-lc", cmd_str],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        text = out or err or f"Bash exited with code {proc.returncode}."
        return proc.returncode == 0, text[:6000]
    except Exception as exc:
        return False, f"Bash execution error: {exc}"


def _build_tool_registry_prompt() -> str:
    loaded = list_actions()
    actions_desc = ", ".join(f"{a['tool']} ({a['description']})" for a in loaded) or "none"
    env_label = "Native Windows 11" if sys.platform == "win32" else "Windows 11 + WSL2 Ubuntu"
    shell_hint = (
        "`powershell`: `Get-PSDrive C | Select-Object Name,Used,Free` for C: disk space, `Get-NetIPAddress` for IP"
        if sys.platform == "win32"
        else "`bash`: `df -h /mnt/c` for C: disk space, `ip addr` for IP; `powershell`: `Get-PSDrive C | Select-Object Name,Used,Free`"
    )
    return (
        f"You are NOVA's Autonomous Tool-Calling Executor on {env_label}.\n"
        f"Current local date & time: {datetime.now().strftime('%A, %B %d, %Y %I:%M:%S %p')}\n"
        "Select ONE tool from the registry below to fulfill the user's request and return ONLY valid JSON.\n\n"
        "AVAILABLE TOOLS:\n"
        '1. {"tool": "set_alarm", "args": {"time_str": "e.g. 4:20 pm", "message": "Alarm label"}}\n'
        '2. {"tool": "set_reminder", "args": {"text": "task", "seconds": 600}}\n'
        '3. {"tool": "open_app_or_file", "args": {"target": "app name, URL, or file path"}}\n'
        '4. {"tool": "os_control", "args": {"action": "volume_up|volume_down|volume_mute|battery|wifi|screenshot|ocr|clipboard", "value": ""}}\n'
        '5. {"tool": "browser_task", "args": {"url": "https://...", "goal": "task goal"}}\n'
        f'6. {{"tool": "run_action", "args": {{"tool_name": "<name>", "args": "<original command>"}}}} — loaded actions: {actions_desc}\n'
        '7. {"tool": "run_shell", "args": {"shell": "powershell", "command": "exact command"}}\n'
        '8. {"tool": "chat", "args": {"reply": "short helpful answer"}} — ONLY for pure conversation/knowledge.\n\n'
        "CRITICAL GUARDRAILS:\n"
        '- NEVER refuse device, OS, file, disk, network, or process orders with "I can\'t do that through this interface".\n'
        f"- For any PC/OS query or order not covered by tools 1-6 (e.g. disk space, IP address, uptime, installed packages, system info), "
        f"ALWAYS choose `run_shell` with a short, valid command ({shell_hint}). Keep quotes balanced and avoid complex WMI namespaces.\n"
        '- Return ONLY JSON: {"tool": "...", "args": {...}}.'
    )


def _dispatch_llm_tool_call(
    user_cmd: str,
    tool_llm_fn: Optional[Callable[[List[dict]], str]] = None,
) -> Optional[dict]:
    messages = [
        {"role": "system", "content": _build_tool_registry_prompt()},
        {"role": "user", "content": user_cmd},
    ]
    try:
        if tool_llm_fn is not None:
            raw_json = tool_llm_fn(messages)
        else:
            resp = requests.post(
                OLLAMA_CHAT_URL,
                json={
                    "model": BRAIN_MODEL,
                    "messages": messages,
                    "format": "json",
                    "stream": False,
                    "keep_alive": OLLAMA_KEEP_ALIVE,
                    "options": {
                        "temperature": 0.0,
                        "num_ctx": OLLAMA_NUM_CTX,
                        "num_thread": OLLAMA_NUM_THREAD,
                        "num_predict": 180,
                    },
                },
                timeout=35,
            )
            resp.raise_for_status()
            raw_json = resp.json().get("message", {}).get("content", "{}")
        parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
        if isinstance(parsed, dict) and parsed.get("tool"):
            return parsed
    except Exception:
        pass
    return None


def _execute_tool_call(
    tool_call: dict,
    raw_cmd: str,
    db_path: str | Path,
) -> Optional[dict]:
    tool = str(tool_call.get("tool") or "").strip().lower()
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else tool_call

    if tool == "set_alarm":
        time_str = str(args.get("time_str") or raw_cmd)
        msg = str(args.get("message") or "Alarm")
        spec = parse_alarm_time_spec(f"set alarm at {time_str} to {msg}") or parse_alarm_time_spec(raw_cmd)
        if not spec:
            return _make_response(False, "alarm", f"Could not parse alarm time from '{time_str}'.")
        with DB_LOCK, open_db(db_path) as conn:
            conn.execute(
                "INSERT INTO reminders (task, due_epoch, due_label, fired) VALUES (?, ?, ?, 0)",
                (spec["task"], spec["epoch"], spec["label"]),
            )
            conn.commit()
        win_note = register_windows_alarm(spec["task"], spec["dt"], spec["task"])
        return _make_response(True, "alarm", f"Alarm set for {spec['label']} — {spec['task']}\n{win_note}")

    if tool == "set_reminder":
        task = str(args.get("text") or args.get("task") or raw_cmd)
        try:
            secs = int(args.get("seconds") or 0)
        except (TypeError, ValueError):
            secs = 0
        if secs <= 0:
            return _make_response(False, "reminder", "Specify a positive reminder duration in seconds.")
        return _make_response(True, "reminder", create_reminder_from_seconds(secs, task, db_path=db_path))

    if tool == "open_app_or_file":
        target = str(args.get("target") or "").strip()
        if not target:
            return _make_response(False, "os", "No target specified to open.")
        resolved_target, label = resolve_windows_launch_target(target)
        if label.startswith("BLOCKED:"):
            return _make_response(False, "os", f"Blocked by security policy: {label.split(':', 1)[-1]}")
        if not resolved_target or label.startswith("NOT_FOUND:"):
            return _make_response(False, "os", f"PC app '{target}' not found in APP_ALIASES or Windows Start Menu.")
        gate = {
            "kind": "open",
            "raw_target": target,
            "resolved_target": resolved_target,
            "label": label,
            "message": f"Safety Gate: Allow NOVA to launch {label} on Windows?",
        }
        return _make_response(True, "os", gate["message"], data={"gate": gate}, requires_approval=True)

    if tool == "os_control":
        act = str(args.get("action") or "").strip().lower()
        if act in ("volume_up", "volume_down", "volume_mute", "battery", "wifi", "screenshot"):
            return _make_response(True, "os", control_windows_system(act), data={"action": act})
        if act == "ocr":
            ocr_txt, ocr_st = capture_screen_ocr()
            return _make_response(bool(ocr_txt), "os", ocr_txt or ocr_st, data={"status": ocr_st})
        if act == "clipboard":
            clip_txt, clip_st = get_windows_clipboard()
            return _make_response(bool(clip_txt), "os", clip_txt or clip_st, data={"status": clip_st})

    if tool == "browser_task":
        url = str(args.get("url") or "https://www.google.com").strip()
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        goal = str(args.get("goal") or raw_cmd).strip()
        gate = {
            "kind": "browser",
            "url": url,
            "goal": goal,
            "message": f"Safety Gate: Allow NOVA to open {url} and {goal}?",
        }
        return _make_response(True, "browser", gate["message"], data={"gate": gate}, requires_approval=True)

    if tool == "run_action":
        req_tool_name = str(args.get("tool_name") or "").strip()
        action_args = str(args.get("args") or raw_cmd)
        loaded_map = get_loaded_actions()
        if req_tool_name in loaded_map:
            try:
                out = str(loaded_map[req_tool_name].run(action_args))
                return _make_response(True, "action", out, data={"action_name": req_tool_name})
            except Exception as exc:
                return _make_response(False, "action", f"[{req_tool_name} error] {exc}", data={"action_name": req_tool_name})
        matched, action_name, action_out = match_and_run_action(action_args)
        if matched:
            return _make_response(True, "action", action_out or "", data={"action_name": action_name})
        return None

    if tool == "run_shell":
        shell = str(args.get("shell") or "bash").strip().lower()
        command = str(args.get("command") or "").strip()
        if not command:
            return _make_response(False, "os", "No shell command provided.")
        if is_destructive_shell_command(command):
            gate = {
                "kind": "run_shell",
                "shell": shell,
                "command": command,
                "message": f"Safety Gate: Allow NOVA to run {shell} command '{command}'?",
            }
            return _make_response(True, "os", gate["message"], data={"gate": gate}, requires_approval=True)
        ok, out = execute_shell_command(shell, command)
        return _make_response(ok, "os", out, data={"shell": shell, "command": command})

    return None


def route_command(
    cmd: str,
    *,
    db_path: str | Path = DEFAULT_DB_PATH,
    brain: Optional[NovaMemoryBrain] = None,
    recent_history: Optional[List[dict]] = None,
    facts: Optional[List[str]] = None,
    lang_mode: str = "auto",
    execute_llm: bool = True,
    llm_fn: Optional[Callable[[List[dict], int], str]] = None,
    tool_llm_fn: Optional[Callable[[List[dict]], str]] = None,
) -> dict:
    """
    Unified Universal Autonomous Tool-Calling Executor.
    Returns: {"ok": bool, "source": str, "text": str, "data": dict, "requires_approval": bool}
    """
    raw = (cmd or "").strip()
    if not raw:
        return _make_response(True, "clock", "", {})

    norm_cmd = _normalize_fuzzy_typos(raw)
    low = norm_cmd.lower()

    # Memory management commands (teach / show memory)
    if low.startswith("teach ") and len(raw.split(" ", 1)) > 1:
        rule = raw.split(" ", 1)[1].strip()
        b = brain or NovaMemoryBrain(db_path)
        b.remember_correction("User preference", rule)
        return _make_response(True, "memory", f"Got it. Memorized permanently: {rule}", {"rule": rule})

    if low.rstrip(".!?") in ("memory", "what do you remember", "show memory"):
        b = brain or NovaMemoryBrain(db_path)
        rules = b.list_rules()
        lines = [f"• [{r['category']}] {r['rule']}" for r in rules]
        txt = "Nothing memorized yet." if not lines else "Here is what I remember:\n" + "\n".join(lines)
        return _make_response(True, "memory", txt, {"rules": rules})

    # Creator / Boss identity fast-recall (config/creator_profile.json + memory/cerebro_graph.db)
    creator_res = parse_creator_identity_query(norm_cmd, lang_mode=lang_mode)
    if creator_res is not None:
        return creator_res

    # Pre-check full-sentence browser search ("open browser and search about X" / "serch on broswer about X")
    direct_bsearch = parse_browser_web_search_command(norm_cmd)
    if direct_bsearch:
        b_url, b_msg = _open_browser_search(direct_bsearch)
        return _make_response(True, "browser", b_msg, data={"url": b_url, "query": direct_bsearch}, requires_approval=False)

    # Steps 1-4: Deterministic + fuzzy-normalized intents (Clock -> Alarm/Reminder -> OS -> Browser)
    clauses = parse_compound_or_single_intents(norm_cmd)
    if clauses:
        immediate_outputs: List[str] = []
        grounded_blocks: List[str] = []
        grounded_queries: List[str] = []
        primary_source = "os"
        approval_gate: Optional[dict] = None

        for item in clauses:
            kind = item["kind"]
            if kind == "clock":
                primary_source = "clock"
                immediate_outputs.append(item["answer"])
            elif kind == "alarm":
                primary_source = "alarm"
                with DB_LOCK, open_db(db_path) as conn:
                    conn.execute(
                        "INSERT INTO reminders (task, due_epoch, due_label, fired) VALUES (?, ?, ?, 0)",
                        (item["task"], item["epoch"], item["label"]),
                    )
                    conn.commit()
                win_note = register_windows_alarm(item["task"], item["dt"], item["task"])
                immediate_outputs.append(f"Alarm set for {item['label']} — {item['task']}\n{win_note}")
            elif kind == "reminder":
                primary_source = "reminder"
                immediate_outputs.append(create_reminder_from_seconds(item["seconds"], item["task"], db_path=db_path))
            elif kind == "list_reminders":
                primary_source = "reminder"
                immediate_outputs.append(list_active_reminders(db_path=db_path))
            elif kind == "health":
                primary_source = "os"
                immediate_outputs.append(get_system_health_summary())
            elif kind == "ps":
                primary_source = "os"
                immediate_outputs.append(list_processes_summary())
            elif kind == "kill_process":
                primary_source = "os"
                if approval_gate is None:
                    approval_gate = {
                        "kind": "kill_process",
                        "target": item["target"],
                        "message": f"Safety Gate: Allow NOVA to terminate process '{item['target']}'?",
                    }
            elif kind == "sys_ctrl":
                primary_source = "os"
                immediate_outputs.append(control_windows_system(item["action"]))
            elif kind == "files":
                primary_source = "os"
                immediate_outputs.append(inspect_folder(item["folder"]))
            elif kind == "organize":
                primary_source = "os"
                folder_p, plan, preview = plan_folder_organization(item["folder"])
                immediate_outputs.append(preview)
                if plan and approval_gate is None:
                    approval_gate = {
                        "kind": "organize",
                        "folder": str(folder_p),
                        "plan": [(str(s), str(d)) for s, d in plan],
                        "message": f"Safety Gate: Approve organizing {len(plan)} file(s) in {folder_p}?",
                    }
            elif kind == "browser_search":
                primary_source = "browser"
                _, b_msg = _open_browser_search(item["query"])
                immediate_outputs.append(b_msg)
            elif kind == "browser":
                primary_source = "browser"
                if approval_gate is None:
                    approval_gate = {
                        "kind": "browser",
                        "url": item["url"],
                        "goal": item["goal"],
                        "message": f"Safety Gate: Allow NOVA to open {item['url']} and {item['goal']}?",
                    }
            elif kind == "open":
                primary_source = "os"
                resolved_target, label = resolve_windows_launch_target(item["target"])
                if label.startswith("BLOCKED:"):
                    reason = label.split(":", 1)[-1]
                    return _make_response(False, "os", f"Blocked by security policy: {reason}")
                if not resolved_target or label.startswith("NOT_FOUND:"):
                    missing = label.split(":", 1)[-1]
                    return _make_response(False, "os", f"PC app '{missing}' not found in APP_ALIASES or Windows Start Menu.")
                if approval_gate is None:
                    approval_gate = {
                        "kind": "open",
                        "raw_target": item["target"],
                        "resolved_target": resolved_target,
                        "label": label,
                        "message": f"Safety Gate: Allow NOVA to launch {label} on Windows?",
                    }
            elif kind == "screen_ocr":
                primary_source = "os"
                ocr_text, ocr_status = capture_screen_ocr()
                if ocr_text:
                    grounded_blocks.append(f"ACTIVE WINDOWS SCREEN OCR TEXT ({ocr_status}):\n```\n{ocr_text}\n```")
                    grounded_queries.append(item["query"])
                else:
                    immediate_outputs.append(ocr_status)
            elif kind == "clipboard":
                primary_source = "os"
                clip_text, clip_status = get_windows_clipboard()
                if clip_text:
                    grounded_blocks.append(f"WINDOWS CLIPBOARD CONTENT ({clip_status}):\n```\n{clip_text}\n```")
                    grounded_queries.append(item["query"])
                else:
                    immediate_outputs.append(clip_status)
            elif kind == "file_qa":
                primary_source = "os"
                ctx_text, status_msg = read_target_context(item["path"])
                if ctx_text:
                    grounded_blocks.append(f"LOCAL DOCUMENT / CODEBASE CONTEXT ({status_msg}):\n{ctx_text}")
                    grounded_queries.append(item["query"])
                else:
                    immediate_outputs.append(status_msg)

        if not grounded_blocks:
            combined_txt = "\n\n".join(immediate_outputs)
            if approval_gate is not None:
                return _make_response(
                    True,
                    primary_source,
                    combined_txt or approval_gate["message"],
                    data={"gate": approval_gate},
                    requires_approval=True,
                )
            return _make_response(True, primary_source, combined_txt, data={"outputs": immediate_outputs})

        # Grounded Screen/Clipboard/File QA needs LLM synthesis
        extra_context_block = "\n\n".join(grounded_blocks)
        effective_query = "\n".join(grounded_queries)
        sys_prompt = build_dynamic_system_prompt(raw, lang_mode)
        messages = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": f"{extra_context_block}\n\nUSER: {effective_query}"},
        ]
        num_ctx = OLLAMA_GROUNDED_NUM_CTX if len(extra_context_block) > 3500 else OLLAMA_NUM_CTX
        llm_data = {
            "messages": messages,
            "num_ctx": num_ctx,
            "immediate_outputs": immediate_outputs,
            "gate": approval_gate,
            "has_grounded_context": True,
        }
        if execute_llm:
            caller = llm_fn or _call_ollama_sync
            reply = caller(messages, num_ctx)
            full_txt = ("\n\n".join(immediate_outputs) + "\n\n" + reply).strip() if immediate_outputs else reply
            return _make_response(True, primary_source, full_txt, data=llm_data, requires_approval=bool(approval_gate))
        return _make_response(True, primary_source, "", data=llm_data, requires_approval=bool(approval_gate))

    # 5. Action & Plugin Loader (workspace_matrix, chronos_predictive, cerebro_memory, self_evolution, web_autopilot, drone_swarm)
    matched_action, action_name, action_out = match_and_run_action(norm_cmd)
    if matched_action:
        return _make_response(True, "action", action_out or "", data={"action_name": action_name})

    # 6. Strictly Gated Web Search
    web_results = None
    source_tag = "llm"
    if needs_live_search(raw):
        search_q = raw[7:].strip() if low.startswith("search ") else raw
        web_results = free_web_search(search_q)
        source_tag = "search"

    # 7. Autonomous LLM Tool-Calling Dispatcher (when not a simple greeting or web search)
    is_greeting = bool(
        re.match(r"^(hi|hello|hey|namaste|yo|good morning|good evening|hello nova|hi nova|hey nova)[!.?\s]*$", raw, re.I)
    )
    if not web_results and not is_greeting:
        tool_call = _dispatch_llm_tool_call(raw, tool_llm_fn=tool_llm_fn)
        if tool_call:
            chosen_tool = str(tool_call.get("tool") or "").strip().lower()
            if chosen_tool == "chat":
                direct_reply = str((tool_call.get("args") or {}).get("reply") or "").strip()
                if direct_reply and execute_llm and llm_fn is None:
                    return _make_response(True, "llm", direct_reply, data={"tool": "chat"})
            elif chosen_tool:
                tool_res = _execute_tool_call(tool_call, raw, db_path=db_path)
                if tool_res is not None:
                    return tool_res

    # 8. Context-Injected LLM Fallback
    sys_prompt = build_dynamic_system_prompt(raw, lang_mode)
    memory_parts: List[str] = []
    if facts:
        memory_parts.append("BACKGROUND USER FACTS:\n" + "\n".join(f"- {f}" for f in facts))
    if web_results:
        memory_parts.append("LIVE WEB SEARCH RESULTS (use these exact facts):\n" + web_results)

    messages = [{"role": "system", "content": sys_prompt}]
    for turn in (recent_history or [])[-4:]:
        messages.append({"role": turn["role"], "content": turn["content"]})
    user_payload = "\n\n".join(memory_parts + [f"USER: {raw}"])
    messages.append({"role": "user", "content": user_payload})

    llm_data = {
        "messages": messages,
        "num_ctx": OLLAMA_NUM_CTX,
        "web_results": web_results,
        "has_grounded_context": False,
    }
    if execute_llm:
        caller = llm_fn or _call_ollama_sync
        reply = caller(messages, OLLAMA_NUM_CTX)
        return _make_response(True, source_tag, reply, data=llm_data)

    return _make_response(True, source_tag, "", data=llm_data)
