"""
NOVA Action: Workspace Matrix
English + Hinglish mode switcher for coding, gaming, research, cyber_audit, chill, and creative workspaces.
Launches curated apps/URLs, tunes volume/brightness via win_bridge, and switches Windows power plans.
"""
import os
import re
from typing import Dict, List

import win_bridge

TOOL_NAME = "workspace_matrix"
DESCRIPTION = "Switch desktop workspace modes (coding, gaming, research, cyber_audit, chill, creative) with English & Hinglish triggers."

PATTERNS = [
    re.compile(
        r"\b(?:activate|enable|enter|switch\s+to|start|launch|set|karo|lagao|chalu\s+karo|on\s+karo)\s+"
        r"(?:the\s+)?(?:coding|dev|developer|gaming|game|research|study|padhai|cyber[\s_-]?audit|security|chill|relax|music|creative|design)\s*"
        r"(?:mode|workspace|matrix|setup)?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:coding|gaming|research|cyber[\s_-]?audit|chill|creative)\s+(?:mode|workspace|matrix|setup)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:kaam\s+karna\s+hai|code\s+karna\s+hai|game\s+khelna\s+hai|padhai\s+karni\s+hai|chill\s+karna\s+hai)\b",
        re.IGNORECASE,
    ),
]

POWER_PLANS: Dict[str, str] = {
    "high_performance": "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c",
    "balanced": "381b4222-f694-41f0-9685-ff5bb260df2e",
    "power_saver": "a1841308-3541-4fab-bc81-f71556f20b4a",
}

MODES: Dict[str, dict] = {
    "coding": {
        "aliases": ("coding", "code", "dev", "developer", "kaam karna hai", "code karna hai"),
        "apps": ["vs code", "terminal"],
        "urls": ["https://github.com"],
        "volume": "volume_down",
        "brightness": 85,
        "power": "high_performance",
    },
    "gaming": {
        "aliases": ("gaming", "game", "game khelna hai"),
        "apps": [],
        "urls": [],
        "volume": "volume_up",
        "brightness": 100,
        "power": "high_performance",
    },
    "research": {
        "aliases": ("research", "study", "padhai", "padhai karni hai"),
        "apps": ["chrome"],
        "urls": ["https://scholar.google.com", "https://arxiv.org"],
        "volume": "volume_mute",
        "brightness": 80,
        "power": "balanced",
    },
    "cyber_audit": {
        "aliases": ("cyber_audit", "cyber audit", "cyber-audit", "security", "audit"),
        "apps": ["terminal", "powershell"],
        "urls": [],
        "volume": None,
        "brightness": 90,
        "power": "high_performance",
    },
    "chill": {
        "aliases": ("chill", "relax", "music", "chill karna hai"),
        "apps": [],
        "urls": ["https://music.youtube.com"],
        "volume": "volume_down",
        "brightness": 55,
        "power": "power_saver",
    },
    "creative": {
        "aliases": ("creative", "design", "art"),
        "apps": ["chrome"],
        "urls": ["https://excalidraw.com"],
        "volume": None,
        "brightness": 95,
        "power": "balanced",
    },
}


def _set_windows_brightness(level: int) -> str:
    if not os.path.exists(win_bridge.POWERSHELL_EXE):
        return "Brightness skipped (Windows PowerShell bridge unavailable)."
    clamped = max(10, min(100, int(level)))
    ps_cmd = (
        f"$m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction SilentlyContinue | Select-Object -First 1; "
        f"if ($m) {{ $m.WmiSetBrightness(1, {clamped}); 'Brightness set to {clamped}%.' }} "
        f"else {{ 'Brightness control unsupported on this display.' }}"
    )
    try:
        _, out, _ = win_bridge._run_ps_encoded(ps_cmd, timeout=5)
        return out or f"Brightness adjusted ({clamped}%)."
    except Exception as exc:
        return f"Brightness adjustment skipped: {exc}"


def _set_windows_power_plan(plan_key: str) -> str:
    guid = POWER_PLANS.get(plan_key)
    if not guid:
        return f"Unknown power plan '{plan_key}'."
    if not os.path.exists(win_bridge.POWERSHELL_EXE):
        return f"Power plan '{plan_key}' skipped (Windows PowerShell bridge unavailable)."
    try:
        rc, _, err = win_bridge._run_ps_encoded(f"powercfg /setactive {guid}", timeout=5)
        if rc == 0:
            return f"Power plan -> {plan_key.replace('_', ' ').title()} ({guid})."
        return f"Power plan switch returned rc={rc}: {err or 'unavailable'}"
    except Exception as exc:
        return f"Power plan switch failed: {exc}"


def _detect_mode(args: str) -> str:
    low = (args or "").lower()
    for mode_name, cfg in MODES.items():
        for alias in cfg["aliases"]:
            if re.search(rf"\b{re.escape(alias)}\b", low):
                return mode_name
    return "coding"


def run(args: str) -> str:
    mode = _detect_mode(args)
    cfg = MODES[mode]
    steps: List[str] = [f"[Workspace Matrix] Activating '{mode.upper()}' mode:"]

    for app in cfg["apps"]:
        steps.append(f"  • {win_bridge.launch_on_windows(app)}")

    for url in cfg["urls"]:
        steps.append(f"  • {win_bridge.launch_on_windows(url)}")

    if cfg["volume"]:
        steps.append(f"  • {win_bridge.control_windows_system(cfg['volume'])}")

    if cfg["brightness"] is not None:
        steps.append(f"  • {_set_windows_brightness(cfg['brightness'])}")

    if cfg["power"]:
        steps.append(f"  • {_set_windows_power_plan(cfg['power'])}")

    return "\n".join(steps)
