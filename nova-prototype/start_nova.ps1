# NOVA Native Windows 11 Launcher
$ErrorActionPreference = 'Stop'
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

Write-Host '========================================================' -ForegroundColor Cyan
Write-Host '  NOVA - Neural Open Virtual Assistant (Native Win11)' -ForegroundColor Cyan
Write-Host '========================================================' -ForegroundColor Cyan

# 1. Stop any stale nova_hud.py process or port 7860 Python listener cleanly
$staleProcs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -and $_.CommandLine -match 'nova_hud\.py' -and $_.ProcessId -ne $PID
}
foreach ($proc in $staleProcs) {
    Write-Host "[NOVA] Stopping stale nova_hud.py (PID $($proc.ProcessId))..."
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
}
$portListeners = Get-NetTCPConnection -LocalPort 7860 -State Listen -ErrorAction SilentlyContinue
foreach ($conn in $portListeners) {
    $ownerProc = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
    if ($ownerProc -and $ownerProc.ProcessName -match '^python') {
        Write-Host "[NOVA] Releasing port 7860 from stale Python listener (PID $($ownerProc.Id))..."
        Stop-Process -Id $ownerProc.Id -Force -ErrorAction SilentlyContinue
    } elseif ($ownerProc) {
        Write-Warning "[NOVA] Port 7860 is currently in use by $($ownerProc.ProcessName) (PID $($ownerProc.Id))."
    }
}
Start-Sleep -Milliseconds 400

# 2. Check Ollama API (start native Windows Ollama if installed and not running)
$ollamaReady = $false
try {
    $null = Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 2
    $ollamaReady = $true
} catch {
    $ollamaExe = Get-Command ollama -ErrorAction SilentlyContinue
    if ($ollamaExe) {
        Write-Host '[NOVA] Starting local Ollama service...'
        $env:OLLAMA_MAX_LOADED_MODELS = '1'
        $env:OLLAMA_NUM_PARALLEL = '1'
        $env:OLLAMA_KEEP_ALIVE = '5m'
        Start-Process -FilePath $ollamaExe.Source -ArgumentList 'serve' -WindowStyle Hidden
        for ($i = 0; $i -lt 20; $i++) {
            Start-Sleep -Milliseconds 500
            try {
                $null = Invoke-RestMethod -Uri 'http://127.0.0.1:11434/api/tags' -TimeoutSec 1
                $ollamaReady = $true
                break
            } catch { }
        }
    }
}
if (-not $ollamaReady) {
    Write-Warning '[NOVA] Ollama not detected at http://127.0.0.1:11434. Local LLM features require Ollama running.'
}

# 3. Activate .venv_win and launch nova_hud.py directly on Windows
$venvActivate = Join-Path $ProjectDir '.venv_win\Scripts\Activate.ps1'
$venvPython = Join-Path $ProjectDir '.venv_win\Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
    Write-Error "Missing .venv_win at $venvPython. Run: py -3.12 -m venv .venv_win"
    exit 1
}

& $venvActivate
Write-Host '[NOVA] Launching Native Windows Tactical HUD...' -ForegroundColor Green
& $venvPython (Join-Path $ProjectDir 'nova_hud.py')
