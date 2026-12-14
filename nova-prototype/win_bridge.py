"""
NOVA Phase 8.2: Smart Windows Installed App & Clipboard Bridge (WSL2 -> Windows Host)
Normalizes STT punctuation/hyphens ('Anti-Gravity.' -> 'antigravity') and searches
StartApps, Desktop/Start Menu .lnk shortcuts, and Program Files.
"""
import json
import os
import re
import subprocess

POWERSHELL_EXE = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"

APP_ALIASES = {
    "vs code": "code",
    "vscode": "code",
    "code": "code",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "explorer": "explorer",
    "file explorer": "explorer",
    "terminal": "wt",
    "windows terminal": "wt",
    "cmd": "cmd",
    "powershell": "powershell",
    "task manager": "taskmgr",
    "settings": "ms-settings:",
}


def get_windows_clipboard() -> tuple[str, str]:
    """Reads current Windows clipboard text safely (read-only)."""
    if not os.path.exists(POWERSHELL_EXE):
        return "", "Windows PowerShell bridge not found."
    try:
        out = subprocess.check_output(
            [POWERSHELL_EXE, "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        cleaned = (out or "").strip()
        if not cleaned:
            return "", "Windows clipboard is currently empty (or contains an image/file)."
        return cleaned[:12000], f"Read {len(cleaned)} chars from Windows clipboard"
    except Exception as exc:
        return "", f"Clipboard read error: {exc}"


def _clean_app_query(raw: str) -> str:
    # Strip trailing punctuation from Whisper STT (e.g. 'Anti-Gravity.' -> 'Anti-Gravity')
    s = raw.strip().strip('"').strip("'").rstrip(".!?,;:")
    return s.strip()


def _find_installed_windows_app(query_name: str) -> tuple[str, str] | None:
    """
    Searches Windows StartApps, Desktop/Start Menu .lnk shortcuts, and Program folders
    using normalized alphanumeric matching (so 'Anti-Gravity.' matches 'Antigravity IDE').
    """
    if not os.path.exists(POWERSHELL_EXE):
        return None
    cleaned_q = _clean_app_query(query_name)
    # Compact alphanumeric key e.g. "Anti-Gravity" -> "antigravity"
    compact_q = re.sub(r"[^a-zA-Z0-9]", "", cleaned_q).lower()
    if not compact_q:
        return None

    safe_raw = cleaned_q.replace("'", "''")
    safe_compact = compact_q.replace("'", "''")

    ps_script = f"""
    $qRaw = '{safe_raw}'
    $qComp = '{safe_compact}'

    # 1. Check Get-StartApps with normalized name matching
    $allApps = Get-StartApps
    $match = $allApps | Where-Object {{
        ($_.Name -replace '[^a-zA-Z0-9]', '').ToLower() -like "*$qComp*"
    }} | Select-Object -First 1
    if ($match) {{
        @{{ name = $match.Name; target = "shell:AppsFolder\\" + $match.AppID }} | ConvertTo-Json -Compress
        exit 0
    }}

    # 2. Check Desktop, OneDrive Desktop & Start Menu .lnk shortcuts
    $shortcutDirs = @(
        [Environment]::GetFolderPath('Desktop'),
        "$env:USERPROFILE\\Desktop",
        "$env:PUBLIC\\Desktop",
        "$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs",
        "$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs"
    ) | Where-Object {{ $_ -and (Test-Path $_) }} | Select-Object -Unique

    foreach ($dir in $shortcutDirs) {{
        $lnk = Get-ChildItem -Path $dir -Filter "*.lnk" -Recurse -ErrorAction SilentlyContinue | Where-Object {{
            ($_.BaseName -replace '[^a-zA-Z0-9]', '').ToLower() -like "*$qComp*"
        }} | Select-Object -First 1
        if ($lnk) {{
            @{{ name = $lnk.BaseName; target = $lnk.FullName }} | ConvertTo-Json -Compress
            exit 0
        }}
    }}

    # 3. Check Program Files & LocalAppData\Programs executables
    $progDirs = @(
        "$env:LOCALAPPDATA\\Programs",
        "$env:ProgramFiles",
        "${{env:ProgramFiles(x86)}}"
    ) | Where-Object {{ $_ -and (Test-Path $_) }}

    foreach ($d in $progDirs) {{
        $exe = Get-ChildItem -Path $d -Filter "*.exe" -Recurse -Depth 3 -ErrorAction SilentlyContinue | Where-Object {{
            ($_.BaseName -replace '[^a-zA-Z0-9]', '').ToLower() -like "*$qComp*"
        }} | Select-Object -First 1
        if ($exe) {{
            @{{ name = $exe.BaseName; target = $exe.FullName }} | ConvertTo-Json -Compress
            exit 0
        }}
    }}
    """
    try:
        raw = subprocess.check_output(
            [POWERSHELL_EXE, "-NoProfile", "-Command", ps_script],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=7,
        ).strip()
        if not raw:
            return None
        info = json.loads(raw)
        if info.get("target"):
            return info["target"], f"PC App ({info['name']})"
    except Exception:
        pass
    return None


def resolve_windows_launch_target(raw_target: str) -> tuple[str, str]:
    t = _clean_app_query(raw_target)
    low = t.lower()

    # 1. Explicit Windows drive path e.g. C:\PROJECTS\NOVA
    if len(t) >= 2 and t[1] == ":":
        return t, f"Windows Path ({t})"

    # 2. Explicit website URL
    if low.startswith(("http://", "https://")) or (
        " " not in low
        and any(low.endswith(ext) or f"{ext}/" in low for ext in (".com", ".in", ".org", ".io", ".net", ".ai", ".dev", ".co"))
    ):
        url = t if low.startswith(("http://", "https://")) else f"https://{t}"
        return url, f"Website ({url})"

    # 3. Fast alias match
    if low in APP_ALIASES:
        return APP_ALIASES[low], f"PC App ({t})"

    # 4. Dynamic Windows app & shortcut lookup
    found_app = _find_installed_windows_app(t)
    if found_app:
        return found_app

    return "", f"NOT_FOUND:{t}"


def launch_on_windows(raw_target: str) -> str:
    if not os.path.exists(POWERSHELL_EXE):
        return "Windows PowerShell bridge unavailable."
    target, label = resolve_windows_launch_target(raw_target)
    if not target or label.startswith("NOT_FOUND:"):
        missing = label.split(":", 1)[-1]
        return f"PC app '{missing}' not found in Windows Start Menu, Desktop, or Program Files."
    safe_ps_arg = target.replace("'", "''")
    try:
        subprocess.Popen(
            [POWERSHELL_EXE, "-NoProfile", "-Command", f"Start-Process '{safe_ps_arg}'"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return f"Launched {label} on Windows."
    except Exception as exc:
        return f"Failed to launch {label}: {exc}"