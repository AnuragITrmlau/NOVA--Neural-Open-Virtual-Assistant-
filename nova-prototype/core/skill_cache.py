"""
NOVA procedural skill cache (memory/skills_cache.json).

When a multi-step directive finishes with every step successful, its tool calls are saved. Repeating the
same directive replays those calls instead of asking the LLM to plan again. Only the plan is stored, never
an approval: replayed steps go through the same safety gates as new ones.
"""
import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

CACHE_PATH = Path(__file__).resolve().parent.parent / "memory" / "skills_cache.json"
MAX_SKILLS = 100
_LOCK = threading.Lock()


def _key(command: str) -> str:
    return re.sub(r"\s+", " ", (command or "").strip().lower()).rstrip(".!? ")


def _load() -> Dict[str, dict]:
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _store(skills: Dict[str, dict]) -> None:
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(skills, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CACHE_PATH)


def _has_stale_date(command: str, steps: List[dict]) -> bool:
    """True if the plan hard-codes today's year although the user didn't say it."""
    year = str(datetime.now().year)
    return year in json.dumps(steps) and year not in command


def save_skill(command: str, steps: List[dict]) -> bool:
    """Save a verified sequence of {"tool", "args"} calls. Returns False if it isn't worth caching."""
    plan = [{"tool": s["tool"], "args": s["args"]} for s in steps]
    if len(plan) < 2 or not _key(command) or _has_stale_date(command, plan):
        return False
    with _LOCK:
        skills = _load()
        skills.pop(_key(command), None)
        skills[_key(command)] = {"steps": plan, "saved_at": datetime.now().isoformat(timespec="seconds")}
        while len(skills) > MAX_SKILLS:
            skills.pop(next(iter(skills)))
        _store(skills)
    return True


def find_skill(command: str) -> Optional[List[dict]]:
    with _LOCK:
        skill = _load().get(_key(command))
    steps = skill.get("steps") if isinstance(skill, dict) else None
    if isinstance(steps, list) and all(isinstance(s, dict) and s.get("tool") for s in steps):
        return steps or None
    return None


def list_skills() -> Dict[str, dict]:
    with _LOCK:
        return _load()


def forget_skill(command: str) -> bool:
    with _LOCK:
        skills = _load()
        if skills.pop(_key(command), None) is None:
            return False
        _store(skills)
    return True
