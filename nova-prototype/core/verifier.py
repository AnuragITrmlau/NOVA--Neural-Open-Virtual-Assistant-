"""
NOVA closed-loop verification: Sense -> Act -> Verify.

NOVA only says "opened" or "done" when there is evidence for it: a matching process or window for app
launches, no launch error for browser searches, and the real exit code for shell commands.
"""
import re
import sys
import time
from pathlib import PureWindowsPath
from typing import Callable, Dict, Optional, Tuple

import win_bridge

# Executables that prove an APP_ALIASES target is running (its launch name often differs).
_EXPECTED_EXES = {
    "code": ("code.exe",),
    "chrome": ("chrome.exe",),
    "msedge": ("msedge.exe",),
    "notepad": ("notepad.exe",),
    "calc": ("calculatorapp.exe", "calculator.exe", "win32calc.exe"),  # calc.exe is only a stub
    "explorer": ("explorer.exe",),
    "wt": ("windowsterminal.exe",),
    "cmd": ("cmd.exe",),
    "powershell": ("powershell.exe",),
    "taskmgr": ("taskmgr.exe",),
    "ms-settings:": ("systemsettings.exe",),
}
_BROWSER_EXES = ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe")
# These run in the background all the time, so only a new window proves anything.
_ALWAYS_RUNNING = {"explorer.exe"}


def _visible_windows() -> Dict[int, Tuple[str, int]]:
    """Map window handle -> (title, pid) for visible, titled top-level windows."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    found: Dict[int, Tuple[str, int]] = {}

    def on_window(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title, 256)
            if title.value:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                found[hwnd] = (title.value, pid.value)
        return True

    user32.EnumWindows(enum_proc_type(on_window), 0)
    return found


def snapshot() -> dict:
    """Sense: every process name by pid, plus every visible titled window."""
    import psutil

    procs = {p.pid: (p.info["name"] or "").lower() for p in psutil.process_iter(["name"])}
    return {"procs": procs, "windows": _visible_windows()}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _find_evidence(
    before: dict, previous: dict, after: dict, exes: Tuple[str, ...], name: str, allow_existing: bool
) -> Optional[str]:
    def is_match(title: str, exe: str) -> bool:
        return exe in exes or (len(name) >= 3 and (name in _norm(title) or name in _norm(exe.removesuffix(".exe"))))

    for hwnd, (title, pid) in after["windows"].items():
        if hwnd not in before["windows"] and is_match(title, after["procs"].get(pid, "")):
            return f"window '{title}' opened"
    for pid, exe in after["procs"].items():
        # It must survive two polls: launcher stubs and crashing apps start and exit straight away.
        is_new = pid not in before["procs"] and pid in previous["procs"]
        if is_new and exe not in _ALWAYS_RUNNING and is_match("", exe):
            return f"{exe} started (PID {pid})"
    if allow_existing:
        for title, pid in after["windows"].values():
            exe = after["procs"].get(pid, "")
            if exe not in _ALWAYS_RUNNING and is_match("", exe):
                return f"{exe} was already running and has a window open"
    return None


def launch_and_verify(
    target: str,
    label: str,
    launcher: Optional[Callable[[str, str], str]] = None,
    timeout: float = 8.0,
) -> dict:
    """Launch a resolved target, then confirm it. Returns {"ok", "verified", "text"}."""
    launch = launcher or win_bridge.launch_resolved_target
    if sys.platform != "win32":
        text = launch(target, label)
        return {"ok": text.startswith("Launched"), "verified": False, "text": text}

    is_url = target.lower().startswith(("http://", "https://"))
    if is_url:
        exes, name = _BROWSER_EXES, ""
    elif target.lower() in _EXPECTED_EXES:
        exes, name = _EXPECTED_EXES[target.lower()], ""
    elif len(target) >= 2 and target[1] == ":":
        exes, name = (), _norm(PureWindowsPath(target).stem or target[0])
    else:
        shown = re.search(r"\((.+)\)$", label)
        exes, name = (), _norm(shown.group(1) if shown else label)

    before = previous = snapshot()
    text = launch(target, label)
    if not text.startswith("Launched"):
        return {"ok": False, "verified": False, "text": text}

    start = time.monotonic()
    while True:
        elapsed = time.monotonic() - start
        # Give a new window a moment to appear before settling for one that was already open.
        current = snapshot()
        evidence = _find_evidence(before, previous, current, exes, name, allow_existing=elapsed > 2.5)
        previous = current
        if evidence:
            note = " The page itself wasn't checked." if is_url else ""
            return {"ok": True, "verified": True, "text": f"Opened {label}. Verified: {evidence}.{note}"}
        if elapsed >= timeout:
            return {
                "ok": False,
                "verified": False,
                "text": f"I sent the launch command for {label}, but no matching process or window "
                        f"appeared within {int(timeout)}s, so I can't confirm it opened.",
            }
        time.sleep(0.4)


def open_url_checked(url: str, opener: Callable[[str], bool]) -> Tuple[bool, str]:
    """Open a URL and report any immediate launch error. Returns (ok, error)."""
    error = "no browser accepted the link"
    if sys.platform == "win32":
        try:
            if opener(url):
                return True, ""
        except Exception as exc:
            error = str(exc)
    text = win_bridge.launch_resolved_target(url, "Browser")
    return (True, "") if text.startswith("Launched") else (False, f"{error}; {text}")


def format_shell_result(returncode: int, stdout: str, stderr: str) -> Tuple[bool, str]:
    """Report a finished command with its real exit code and both output streams."""
    out, err = (stdout or "").strip()[:5000], (stderr or "").strip()[:2000]
    ok = returncode == 0
    parts = [] if ok else [f"Command failed (exit code {returncode})."]
    if out:
        parts.append(out)
    if err:
        parts.append(f"stderr:\n{err}")
    if ok:
        parts.append("[exit code 0]" if parts else "Command finished with no output. [exit code 0]")
    return ok, "\n".join(parts)
