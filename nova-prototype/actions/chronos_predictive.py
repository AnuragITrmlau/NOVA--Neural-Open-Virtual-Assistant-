"""
NOVA Action: Chronos Predictive Watchdog
Tracks active window, CPU/RAM telemetry, work-session duration, fatigue alerts,
and provides an 'overdrive mode' (High Performance power scheme + working-set trim).
"""
import ctypes
import gc
import os
import re
import sys
import threading
import time
from typing import Dict

import win_bridge

TOOL_NAME = "chronos_predictive"
DESCRIPTION = "Predictive context watchdog: active window, CPU/RAM, session duration, fatigue warning, and overdrive mode."

PATTERNS = [
    re.compile(
        r"\b(?:chronos|session\s+status|work\s+session|fatigue\s+check|active\s+window|"
        r"productivity\s+status|overdrive(?:\s+mode)?|boost\s+performance|trim\s+ram)\b",
        re.IGNORECASE,
    ),
]

HIGH_PERF_GUID = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
FATIGUE_THRESHOLD_MIN = 90.0

_SESSION_START = time.time()
_WATCHDOG_STARTED = False
_WATCHDOG_LOCK = threading.Lock()
_TELEMETRY: Dict[str, object] = {
    "active_window": "Unknown",
    "cpu_load_1m": 0.0,
    "ram_used_mb": 0.0,
    "ram_total_mb": 0.0,
    "ram_pct": 0.0,
    "last_poll_ts": 0.0,
}


def _read_linux_mem_and_cpu() -> tuple[float, float, float, float]:
    if sys.platform == "win32":
        cpu_pct = 0.0
        used_mb = 0.0
        total_mb = 0.0
        ram_pct = 0.0
        try:
            import psutil  # type: ignore

            cpu_pct = round(float(psutil.cpu_percent(interval=0.1)), 1)
            vm = psutil.virtual_memory()
            total_mb = round(vm.total / (1024.0 * 1024.0), 1)
            used_mb = round(vm.used / (1024.0 * 1024.0), 1)
            ram_pct = round(float(vm.percent), 1)
        except Exception:
            pass
        return cpu_pct, used_mb, total_mb, ram_pct

    cpu_1m = 0.0
    try:
        cpu_1m = round(os.getloadavg()[0], 2)
    except Exception:
        pass

    total_kb = 0
    avail_kb = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    total_kb = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail_kb = int(line.split()[1])
                if total_kb and avail_kb:
                    break
    except Exception:
        pass

    total_mb = round(total_kb / 1024.0, 1) if total_kb else 0.0
    used_mb = round(max(0, total_kb - avail_kb) / 1024.0, 1) if total_kb else 0.0
    ram_pct = round((used_mb / total_mb) * 100.0, 1) if total_mb else 0.0
    return cpu_1m, used_mb, total_mb, ram_pct


def _get_windows_active_window() -> str:
    if not os.path.exists(win_bridge.POWERSHELL_EXE):
        return "WSL2 Terminal"
    ps_cmd = (
        "Add-Type -MemberDefinition '"
        "[DllImport(\"user32.dll\")] public static extern IntPtr GetForegroundWindow(); "
        "[DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h, System.Text.StringBuilder s, int n);' "
        "-Name Win32Fg -Namespace NovaChronos -ErrorAction SilentlyContinue; "
        "$h = [NovaChronos.Win32Fg]::GetForegroundWindow(); "
        "$sb = New-Object System.Text.StringBuilder 256; "
        "[void][NovaChronos.Win32Fg]::GetWindowText($h, $sb, 256); "
        "$t = $sb.ToString().Trim(); if ($t) { $t } else { 'Desktop' }"
    )
    try:
        rc, out, _ = win_bridge._run_ps_encoded(ps_cmd, timeout=4)
        return out if rc == 0 and out else "Desktop"
    except Exception:
        return "Desktop"


def _poll_once() -> None:
    cpu_1m, used_mb, total_mb, ram_pct = _read_linux_mem_and_cpu()
    win_title = _get_windows_active_window()
    with _WATCHDOG_LOCK:
        _TELEMETRY["active_window"] = win_title
        _TELEMETRY["cpu_load_1m"] = cpu_1m
        _TELEMETRY["ram_used_mb"] = used_mb
        _TELEMETRY["ram_total_mb"] = total_mb
        _TELEMETRY["ram_pct"] = ram_pct
        _TELEMETRY["last_poll_ts"] = time.time()


def _watchdog_loop() -> None:
    while True:
        try:
            _poll_once()
        except Exception:
            pass
        time.sleep(60)


def start_watchdog() -> None:
    global _WATCHDOG_STARTED
    with _WATCHDOG_LOCK:
        if _WATCHDOG_STARTED:
            return
        _WATCHDOG_STARTED = True
    threading.Thread(target=_watchdog_loop, daemon=True).start()


def trigger_overdrive() -> str:
    notes = []
    if os.path.exists(win_bridge.POWERSHELL_EXE):
        try:
            rc, _, err = win_bridge._run_ps_encoded(
                f"powercfg /setactive {HIGH_PERF_GUID}; [System.GC]::Collect()",
                timeout=6,
            )
            notes.append(
                f"Windows High Performance plan active ({HIGH_PERF_GUID})."
                if rc == 0
                else f"Power scheme warning: {err or rc}"
            )
        except Exception as exc:
            notes.append(f"Windows overdrive skipped: {exc}")
    else:
        notes.append("Windows power scheme skipped (PowerShell bridge unavailable).")

    gc.collect()
    trimmed = False
    if sys.platform == "win32":
        try:
            h_proc = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
            ctypes.windll.psapi.EmptyWorkingSet(h_proc)  # type: ignore[attr-defined]
            trimmed = True
        except Exception:
            pass
        notes.append(f"Windows working-set trim executed (EmptyWorkingSet={trimmed}).")
    else:
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
            trimmed = True
        except Exception:
            pass
        notes.append(f"WSL2 working-set trim executed (malloc_trim={trimmed}).")
    return "[Chronos // OVERDRIVE MODE]\n" + "\n".join(f"  • {n}" for n in notes)


def get_status() -> str:
    _poll_once()
    with _WATCHDOG_LOCK:
        win_title = str(_TELEMETRY["active_window"])
        cpu_1m = _TELEMETRY["cpu_load_1m"]
        used_mb = _TELEMETRY["ram_used_mb"]
        total_mb = _TELEMETRY["ram_total_mb"]
        ram_pct = _TELEMETRY["ram_pct"]

    elapsed_min = round((time.time() - _SESSION_START) / 60.0, 1)
    fatigue_msg = (
        f"WARNING: {elapsed_min} min continuous session — take a 5-min eye & hydration break."
        if elapsed_min >= FATIGUE_THRESHOLD_MIN
        else f"Nominal ({elapsed_min} min elapsed; break advised at {int(FATIGUE_THRESHOLD_MIN)} min)."
    )
    env_label = "Win11 CPU Load" if sys.platform == "win32" else "WSL2 CPU Load"
    ram_label = "Win11 RAM     " if sys.platform == "win32" else "WSL2 RAM      "
    return (
        "[Chronos Predictive Watchdog]\n"
        f"  • Active Window : {win_title}\n"
        f"  • {env_label} : {cpu_1m}{'%' if sys.platform == 'win32' else ' (1m avg)'}\n"
        f"  • {ram_label} : {used_mb} MB / {total_mb} MB ({ram_pct}%)\n"
        f"  • Session Time  : {elapsed_min} min\n"
        f"  • Fatigue Check : {fatigue_msg}"
    )


start_watchdog()


def run(args: str) -> str:
    low = (args or "").lower()
    if re.search(r"\b(?:overdrive|boost\s+performance|trim\s+ram)\b", low):
        return trigger_overdrive() + "\n\n" + get_status()
    return get_status()
