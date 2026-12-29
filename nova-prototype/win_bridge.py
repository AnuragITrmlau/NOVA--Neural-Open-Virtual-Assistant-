"""
NOVA Phase 11: Windows Native App Launcher, Clipboard Bridge, RapidOCR Screen Reader & System Controls
"""
import base64
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime

POWERSHELL_EXE = (
    r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    if sys.platform == "win32"
    else "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
)

BLOCKED_EXEC_PATTERN = re.compile(
    r"\.(?:exe|bat|cmd|ps1|vbs|msi)(?:$|[\s\"'/\\:?#])",
    re.IGNORECASE,
)

_OCR_ENGINE = None
_OCR_LAST_USED: float = 0.0
_OCR_LOCK = threading.RLock()
_OCR_MAX_WIDTH = 1600
_TEMP_DIR_LOCK = threading.Lock()
_WIN_TEMP_DIR: str | None = None
_WSL_TEMP_DIR: str | None = None
_START_APPS_CACHE_TTL = 300.0  # 5 minutes
_START_APPS_CACHE_LOCK = threading.Lock()
_START_APPS_CACHE: dict = {"ts": 0.0, "items": []}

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


def _get_ocr_engine():
    global _OCR_ENGINE, _OCR_LAST_USED
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR
            _OCR_ENGINE = RapidOCR()
        _OCR_LAST_USED = time.time()
        return _OCR_ENGINE


def unload_idle_ocr(max_idle_sec: float = 90.0) -> bool:
    """Unload RapidOCR ONNX sessions if idle for >= max_idle_sec."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        return False
    if not _OCR_LOCK.acquire(blocking=False):
        return False
    try:
        if _OCR_ENGINE is not None and (time.time() - _OCR_LAST_USED) >= max_idle_sec:
            _OCR_ENGINE = None
            return True
        return False
    finally:
        _OCR_LOCK.release()


def _win_to_local_path(win_path: str) -> str:
    p = win_path.strip()
    if os.name != "nt" and len(p) >= 2 and p[1] == ":":
        drive = p[0].lower()
        rest = p[2:].replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}"
    return p


def _get_local_temp_dirs() -> tuple[str, str]:
    global _WIN_TEMP_DIR, _WSL_TEMP_DIR
    if _WIN_TEMP_DIR and _WSL_TEMP_DIR:
        return _WIN_TEMP_DIR, _WSL_TEMP_DIR
    with _TEMP_DIR_LOCK:
        if _WIN_TEMP_DIR and _WSL_TEMP_DIR:
            return _WIN_TEMP_DIR, _WSL_TEMP_DIR
        if sys.platform == "win32":
            win_dir = os.path.join(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()), "Temp")
            os.makedirs(win_dir, exist_ok=True)
            _WIN_TEMP_DIR = win_dir
            _WSL_TEMP_DIR = win_dir
            return win_dir, win_dir
        rc, out, err = _run_ps_encoded(
            "$d = Join-Path $env:LOCALAPPDATA 'Temp'; "
            "if (-not $d) { $d = [System.IO.Path]::GetTempPath() }; "
            "New-Item -ItemType Directory -Force -Path $d | Out-Null; "
            "Write-Output $d.TrimEnd('\\')",
            timeout=5,
        )
        if rc != 0 or not out:
            raise RuntimeError(f"Unable to resolve %LOCALAPPDATA%\\Temp: {err or 'empty path'}")
        win_dir = out.splitlines()[-1].strip()
        wsl_dir = _win_to_local_path(win_dir)
        _WIN_TEMP_DIR = win_dir
        _WSL_TEMP_DIR = wsl_dir
        return win_dir, wsl_dir


def _run_ps_encoded(ps_script: str, timeout: int = 12) -> tuple[int, str, str]:
    full_script = "$ProgressPreference = 'SilentlyContinue'\n" + ps_script
    encoded = base64.b64encode(full_script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        [POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    # PowerShell wraps redirected errors in CLIXML: keep the error text, drop the wrapper.
    errors = "".join(re.findall(r'<S S="Error">(.*?)</S>', proc.stderr or "", flags=re.S))
    errors = html.unescape(re.sub(r"(?:_x000D_)?_x000A_", "\n", errors)).strip()
    clean_err = re.sub(r"#<\s*CLIXML\s*<Objs.*?</Objs>", "", proc.stderr or "", flags=re.S).strip()
    clean_err = "\n".join(part for part in (errors, clean_err) if part)
    return proc.returncode, (proc.stdout or "").strip(), clean_err


def get_windows_clipboard() -> tuple[str, str]:
    if not os.path.exists(POWERSHELL_EXE):
        return "", "Windows PowerShell bridge not found."
    try:
        rc, out, err = _run_ps_encoded("Get-Clipboard -Raw", timeout=5)
        if rc != 0:
            return "", f"Clipboard read error: {err or 'PowerShell failed'}"
        if not out:
            return "", "Windows clipboard is currently empty (or contains an image/file)."
        return out[:12000], f"Read {len(out)} chars from Windows clipboard"
    except Exception as exc:
        return "", f"Clipboard read error: {exc}"


_PS_DPI_PREAMBLE = (
    "Add-Type -MemberDefinition '[DllImport(\"user32.dll\")] public static extern bool SetProcessDPIAware();' "
    "-Name Win32Dpi -Namespace Nova -ErrorAction SilentlyContinue; "
    "[Nova.Win32Dpi]::SetProcessDPIAware() | Out-Null; "
)


def capture_screen_ocr() -> tuple[str, str]:
    """
    Takes a clean Windows desktop screenshot into %LOCALAPPDATA%\\Temp via .NET System.Drawing,
    extracts text locally in WSL2 via thread-locked RapidOCR, and always removes the temp PNG.
    """
    if not os.path.exists(POWERSHELL_EXE):
        return "", "Windows PowerShell bridge not found."

    wsl_snap_path = ""
    try:
        win_temp_dir, wsl_temp_dir = _get_local_temp_dirs()
        snap_name = f"nova_screen_{uuid.uuid4().hex}.png"
        win_snap_path = f"{win_temp_dir}\\{snap_name}"
        wsl_snap_path = os.path.join(wsl_temp_dir, snap_name)
        snap_b64 = base64.b64encode(win_snap_path.encode("utf-8")).decode("ascii")

        ps_snap = f"""
$ErrorActionPreference = 'Stop'
{_PS_DPI_PREAMBLE}
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$outPath = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{snap_b64}'))
$bounds = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
$bmp = New-Object System.Drawing.Bitmap($bounds.Width, $bounds.Height)
$gfx = [System.Drawing.Graphics]::FromImage($bmp)
try {{
    $gfx.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
    $bmp.Save($outPath, [System.Drawing.Imaging.ImageFormat]::Png)
}} finally {{
    $gfx.Dispose()
    $bmp.Dispose()
}}
Write-Output 'OK'
"""
        rc, _, err = _run_ps_encoded(ps_snap, timeout=8)
        if rc != 0 or not os.path.exists(wsl_snap_path):
            return "", f"Screen capture failed: {err[:250]}"

        ocr_input: object = wsl_snap_path
        try:
            from PIL import Image
            import numpy as np

            with Image.open(wsl_snap_path) as im:
                if im.width > _OCR_MAX_WIDTH:
                    new_h = max(1, int(round(im.height * (_OCR_MAX_WIDTH / float(im.width)))))
                    im_resized = im.convert("RGB").resize((_OCR_MAX_WIDTH, new_h), Image.Resampling.BILINEAR)
                    ocr_input = np.array(im_resized)
        except Exception:
            ocr_input = wsl_snap_path

        with _OCR_LOCK:
            engine = _get_ocr_engine()
            try:
                result, _ = engine(ocr_input)
            finally:
                global _OCR_LAST_USED
                _OCR_LAST_USED = time.time()

        if not result:
            return "", "Screen captured, but no readable text was detected on screen."

        # Sort lines top-to-bottom, left-to-right for natural reading order
        sorted_items = sorted(result, key=lambda item: (round(item[0][0][1] / 18), item[0][0][0]))
        lines = [item[1].strip() for item in sorted_items if item[1].strip()]
        extracted = "\n".join(lines)
        return extracted[:12000], f"Read {len(lines)} lines ({len(extracted)} chars) from live screen"
    except ImportError:
        return "", "RapidOCR missing. Run: pip install rapidocr-onnxruntime"
    except Exception as exc:
        return "", f"Screen OCR error: {exc}"
    finally:
        if wsl_snap_path:
            try:
                if os.path.exists(wsl_snap_path):
                    os.remove(wsl_snap_path)
            except OSError:
                pass


def control_windows_system(action: str) -> str:
    if not os.path.exists(POWERSHELL_EXE):
        return "Windows PowerShell bridge unavailable."

    try:
        if action in ("volume_up", "volume_down", "volume_mute"):
            key_code = {"volume_mute": 173, "volume_down": 174, "volume_up": 175}[action]
            repeats = 1 if action == "volume_mute" else 5
            ps_cmd = (
                "$w = New-Object -ComObject WScript.Shell; "
                f"1..{repeats} | ForEach-Object {{ $w.SendKeys([char]{key_code}) }}"
            )
            _run_ps_encoded(ps_cmd, timeout=5)
            label = {"volume_mute": "toggled mute", "volume_down": "decreased volume", "volume_up": "increased volume"}[action]
            return f"Windows audio: {label}."

        if action == "battery":
            ps_cmd = (
                "$b = Get-CimInstance Win32_Battery | Select-Object -First 1; "
                "if (-not $b) { 'No battery detected (AC desktop).' } else { "
                "$st = if ($b.BatteryStatus -eq 2) { 'Charging' } else { 'On Battery' }; "
                "\"Battery: $($b.EstimatedChargeRemaining)% ($st)\" }"
            )
            _, out, _ = _run_ps_encoded(ps_cmd, timeout=5)
            return out or "Battery status unavailable."

        if action == "wifi":
            ps_cmd = (
                "$wlan = netsh wlan show interfaces 2>$null; "
                "$ssidMatch = $wlan | Select-String '^\\s*SSID\\s*:\\s*(.+)$' | Select-Object -First 1; "
                "$sigMatch  = $wlan | Select-String '^\\s*Signal\\s*:\\s*(.+)$' | Select-Object -First 1; "
                "if ($ssidMatch) { "
                "  $s = $ssidMatch.Matches[0].Groups[1].Value.Trim(); "
                "  $g = if ($sigMatch) { $sigMatch.Matches[0].Groups[1].Value.Trim() } else { 'N/A' }; "
                "  \"Wi-Fi Connected: SSID '$s' | Signal: $g\" "
                "} else { "
                "  $eth = Get-NetAdapter -Physical -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'Up' } | Select-Object -First 1; "
                "  if ($eth) { \"Ethernet Connected: $($eth.Name) ($($eth.InterfaceDescription), $($eth.LinkSpeed))\" } "
                "  else { 'No active Wi-Fi or Ethernet connection.' } "
                "}"
            )
            _, out, _ = _run_ps_encoded(ps_cmd, timeout=5)
            return f"Network Status:\n{out or 'Network status unavailable.'}"

        if action == "screenshot":
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            ps_cmd = (
                _PS_DPI_PREAMBLE +
                "Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
                "$dir = [Environment]::GetFolderPath('MyPictures') + '\\NOVA_Screenshots'; "
                "New-Item -ItemType Directory -Force -Path $dir | Out-Null; "
                f"$file = \"$dir\\NOVA_{ts}.png\"; "
                "$b = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
                "$bmp = New-Object System.Drawing.Bitmap($b.Width, $b.Height); "
                "$g = [System.Drawing.Graphics]::FromImage($bmp); "
                "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size); "
                "$bmp.Save($file, [System.Drawing.Imaging.ImageFormat]::Png); "
                "$g.Dispose(); $bmp.Dispose(); Write-Output $file"
            )
            _, saved_path, _ = _run_ps_encoded(ps_cmd, timeout=8)
            return f"Screenshot saved to: {saved_path}"

    except Exception as exc:
        return f"System control error ({action}): {exc}"

    return "Unknown system control action."


def register_windows_alarm(task_name: str, trigger_dt: datetime, message: str) -> str:
    """Register a Windows Scheduled Task that fires an audible balloon alert at trigger_dt."""
    if not os.path.exists(POWERSHELL_EXE):
        return "Windows PowerShell bridge unavailable — alarm stored in NOVA reminders only."
    safe_name = re.sub(r"[^a-zA-Z0-9]", "_", task_name)[:40]
    task_full_name = f"NOVA_Alarm_{safe_name}"
    dt_str = trigger_dt.strftime("%Y-%m-%dT%H:%M:%S")
    # Encode the alarm action PS separately to avoid nested-quote hell
    msg_b64 = base64.b64encode(message.encode("utf-8")).decode("ascii")
    alarm_ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "Add-Type -AssemblyName System.Drawing; "
        "[console]::Beep(880,400); [console]::Beep(1100,400); "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Exclamation; "
        "$n.Visible = $true; "
        f"$m = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{msg_b64}')); "
        "$n.ShowBalloonTip(10000, 'N.O.V.A. Alarm', $m, [System.Windows.Forms.ToolTipIcon]::Warning); "
        "Start-Sleep -Seconds 10; $n.Dispose()"
    )
    alarm_enc = base64.b64encode(alarm_ps.encode("utf-16le")).decode("ascii")
    ps_cmd = (
        "$ErrorActionPreference = 'SilentlyContinue'; "
        f"$name = {json.dumps(task_full_name)}; "
        f"$trigger = New-ScheduledTaskTrigger -Once -At '{dt_str}'; "
        "$exe = \"$env:SystemRoot\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\"; "
        f"$arg = '-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand {alarm_enc}'; "
        "$action = New-ScheduledTaskAction -Execute $exe -Argument $arg; "
        "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -DeleteExpiredTaskAfter (New-TimeSpan -Hours 1); "
        "Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force -RunLevel Limited | Out-Null; "
        "Write-Output 'OK'"
    )
    encoded = base64.b64encode(ps_cmd.encode("utf-16le")).decode("ascii")
    try:
        result = subprocess.run(
            [POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True, text=True, timeout=15,
        )
        if "OK" in result.stdout or result.returncode == 0:
            return f"Windows Scheduled Task registered for {trigger_dt.strftime('%I:%M %p, %a %b %d')}."
        return f"Alarm stored in NOVA; Windows Task note: {(result.stderr or '').strip()[:120]}"
    except Exception as exc:
        return f"Alarm stored in NOVA; Windows Task skipped: {exc}"


def _clean_app_query(raw: str) -> str:
    s = raw.strip().strip('"').strip("'").rstrip(".!?,;:")
    return s.strip()


def _get_cached_start_apps() -> list[dict]:
    """Fetch and cache Windows Get-StartApps + Start Menu .lnk entries for 5 minutes."""
    now = time.time()
    with _START_APPS_CACHE_LOCK:
        if _START_APPS_CACHE["items"] and (now - _START_APPS_CACHE["ts"]) < _START_APPS_CACHE_TTL:
            return _START_APPS_CACHE["items"]

    ps_script = """
    $items = New-Object System.Collections.Generic.List[object]
    foreach ($app in (Get-StartApps)) {
        if ($app.Name -and $app.AppID) {
            $items.Add([PSCustomObject]@{
                source = 0
                name = $app.Name
                target = "shell:AppsFolder\\" + $app.AppID
            })
        }
    }
    $shortcutDirs = @(
        "$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs",
        "$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs"
    ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -Unique

    foreach ($dir in $shortcutDirs) {
        $lnks = Get-ChildItem -Path $dir -Filter "*.lnk" -Recurse -ErrorAction SilentlyContinue
        foreach ($lnk in $lnks) {
            $items.Add([PSCustomObject]@{
                source = 1
                name = $lnk.BaseName
                target = $lnk.FullName
            })
        }
    }
    $items | ConvertTo-Json -Compress
    """
    try:
        rc, raw, _ = _run_ps_encoded(ps_script, timeout=8)
        if rc != 0 or not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        items = []
        for entry in parsed:
            name = str(entry.get("name") or "").strip()
            target_val = str(entry.get("target") or "").strip()
            if not name or not target_val or target_val.startswith(("\\\\", "//")):
                continue
            norm = re.sub(r"[^a-zA-Z0-9]", "", name).lower()
            if norm:
                items.append({
                    "name": name,
                    "norm": norm,
                    "target": target_val,
                    "source": int(entry.get("source", 1)),
                })
        with _START_APPS_CACHE_LOCK:
            _START_APPS_CACHE["ts"] = time.time()
            _START_APPS_CACHE["items"] = items
        return items
    except Exception:
        return []


def _find_installed_windows_app(query_name: str) -> tuple[str, str] | None:
    if not os.path.exists(POWERSHELL_EXE):
        return None
    cleaned_q = _clean_app_query(query_name)
    compact_q = re.sub(r"[^a-zA-Z0-9]", "", cleaned_q).lower()
    if not compact_q:
        return None

    items = _get_cached_start_apps()
    if not items:
        return None

    best_key = None
    best_item = None
    for item in items:
        norm = item["norm"]
        if norm == compact_q:
            rank = 0
        elif norm.startswith(compact_q):
            rank = 1
        elif compact_q in norm:
            rank = 2
        else:
            continue
        key = (rank, item["source"], len(norm))
        if best_key is None or key < best_key:
            best_key = key
            best_item = item

    if best_item:
        return best_item["target"], f"PC App ({best_item['name']})"
    return None


def resolve_windows_launch_target(raw_target: str) -> tuple[str, str]:
    t = _clean_app_query(raw_target)
    low = t.lower()

    if low in APP_ALIASES:
        return APP_ALIASES[low], f"PC App ({t})"

    if t.startswith(("\\\\", "//")) or low.startswith("file:"):
        return "", f"BLOCKED:UNC and file:// paths are not permitted ({t})."

    if BLOCKED_EXEC_PATTERN.search(low):
        return "", f"BLOCKED:Direct executable/script paths (.exe/.bat/.cmd/.ps1/.vbs/.msi) are not permitted ({t})."

    if len(t) >= 2 and t[1] == ":":
        return t, f"Windows Path ({t})"

    if low.startswith(("http://", "https://")) or (
        " " not in low
        and any(low.endswith(ext) or f"{ext}/" in low for ext in (".com", ".in", ".org", ".io", ".net", ".ai", ".dev", ".co"))
    ):
        url = t if low.startswith(("http://", "https://")) else f"https://{t}"
        return url, f"Website ({url})"

    found_app = _find_installed_windows_app(t)
    if found_app:
        return found_app

    return "", f"NOT_FOUND:{t}"


def launch_resolved_target(target: str, label: str) -> str:
    """Launch an already-validated and pre-resolved target without redundant Start Menu scans."""
    if not target or label.startswith(("NOT_FOUND:", "BLOCKED:")):
        return f"Cannot launch invalid target: {label}"
    if sys.platform == "win32":
        try:
            os.startfile(target)  # type: ignore[attr-defined]
            return f"Launched {label} on Windows."
        except OSError:
            pass
    if not os.path.exists(POWERSHELL_EXE):
        return "Windows PowerShell bridge unavailable."
    target_b64 = base64.b64encode(target.encode("utf-8")).decode("ascii")
    ps_launch = (
        f"$t = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{target_b64}')); "
        "Start-Process -FilePath $t"
    )
    try:
        encoded = base64.b64encode(ps_launch.encode("utf-16le")).decode("ascii")
        subprocess.Popen(
            [POWERSHELL_EXE, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return f"Launched {label} on Windows."
    except Exception as exc:
        return f"Failed to launch {label}: {exc}"


def launch_on_windows(raw_target: str) -> str:
    if not os.path.exists(POWERSHELL_EXE):
        return "Windows PowerShell bridge unavailable."
    target, label = resolve_windows_launch_target(raw_target)
    if label.startswith("BLOCKED:"):
        reason = label.split(":", 1)[-1]
        return f"Blocked by security policy: {reason}"
    if not target or label.startswith("NOT_FOUND:"):
        missing = label.split(":", 1)[-1]
        return f"PC app '{missing}' not found in APP_ALIASES or Windows Start Menu."
    return launch_resolved_target(target, label)