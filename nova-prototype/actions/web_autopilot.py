"""
NOVA Phase B Action: Web Autopilot
Thin action_loader-compatible wrapper around agent_browser.run_multi_step_task.
"""
import re
from typing import Tuple

from agent_browser import run_multi_step_task

TOOL_NAME = "web_autopilot"
DESCRIPTION = "Autonomous multi-step browser autopilot wrapper around agent_browser.py."

PATTERNS = [
    re.compile(r"^\s*(?:autopilot|web\s+autopilot|browser\s+autopilot)\s+(.+)$", re.IGNORECASE),
]


def _extract_url_and_goal(text: str) -> Tuple[str, str]:
    cleaned = re.sub(r"^\s*(?:autopilot|web\s+autopilot|browser\s+autopilot)\s+", "", (text or "").strip(), flags=re.IGNORECASE)
    m_url = re.search(r"(https?://\S+)", cleaned)
    if m_url:
        url = m_url.group(1).rstrip(".,;")
        goal = cleaned.replace(m_url.group(1), "").strip() or "Inspect page"
        return url, goal

    m_dom = re.search(r"\b((?:www\.)?[a-zA-Z0-9.-]+\.(?:com|org|net|io|ai|in|edu|gov|dev))\b", cleaned, re.IGNORECASE)
    if m_dom:
        dom = m_dom.group(1)
        url = dom if dom.startswith(("http://", "https://")) else f"https://{dom}"
        goal = cleaned.replace(dom, "").strip() or f"Browse {dom}"
        return url, goal

    return "https://www.google.com", cleaned or "Search web"


def run(args: str) -> str:
    url, goal = _extract_url_and_goal(args)
    result = run_multi_step_task(url, goal)
    return f"[Web Autopilot] {url} -> {result}"
