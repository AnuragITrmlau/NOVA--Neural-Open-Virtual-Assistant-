"""
NOVA Phase C Action: Sentry Protocol
Perimeter lockdown (Windows workstation lock) + optional webcam/breach check.
"""
import os
import re

import win_bridge
from actions.gesture_control import probe_camera

TOOL_NAME = "sentry_protocol"
DESCRIPTION = "Perimeter lockdown (workstation lock) and optional webcam breach status check."

PATTERNS = [
    re.compile(
        r"\b(?:sentry\s+protocol|perimeter\s+lockdown|lockdown\s+mode|lock\s+workstation|breach\s+check|sentry\s+status)\b",
        re.IGNORECASE,
    ),
]


def run(args: str) -> str:
    low = (args or "").lower()
    cam_ok, cam_msg = probe_camera()

    if any(k in low for k in ("status", "breach", "check")):
        return (
            "[Sentry Protocol // Perimeter Watch]\n"
            f"  • Optical Sensor : {'ARMED' if cam_ok else 'STANDBY'} ({cam_msg})\n"
            "  • Lockdown Ready : True (Win32 LockWorkStation)"
        )

    lock_msg = "Workstation lock skipped (PowerShell bridge unavailable)."
    if os.path.exists(win_bridge.POWERSHELL_EXE):
        try:
            rc, _, err = win_bridge._run_ps_encoded("rundll32.exe user32.dll,LockWorkStation", timeout=5)
            lock_msg = "Workstation locked via Win32 LockWorkStation." if rc == 0 else f"Lock returned rc={rc}: {err}"
        except Exception as exc:
            lock_msg = f"Lock error: {exc}"

    return (
        "[Sentry Protocol // LOCKDOWN ENGAGED]\n"
        f"  • Workstation : {lock_msg}\n"
        f"  • Optical Feed: {cam_msg}"
    )
