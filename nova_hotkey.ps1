# NOVA Global Hotkey Daemon (Ctrl+Shift+Space -> HUD Voice Wake)
# Enforces a single instance via Global\NovaHotkeyDaemonMutex.

$ErrorActionPreference = 'Stop'

$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, 'Global\NovaHotkeyDaemonMutex', [ref]$createdNew)
if (-not $createdNew) {
    $mutex.Dispose()
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -ReferencedAssemblies System.Windows.Forms -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Windows.Forms;

public class NovaHotkeyWindow : Form
{
    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool UnregisterHotKey(IntPtr hWnd, int id);

    private const int HOTKEY_ID = 0x4E56;
    private const int WM_HOTKEY = 0x0312;
    private const uint MOD_CONTROL = 0x0002;
    private const uint MOD_SHIFT = 0x0004;
    private const uint MOD_NOREPEAT = 0x4000;
    private const uint VK_SPACE = 0x20;

    public Action OnHotkeyPressed;
    private bool _registered = false;

    public NovaHotkeyWindow()
    {
        this.ShowInTaskbar = false;
        this.FormBorderStyle = FormBorderStyle.None;
        this.Opacity = 0;
        this.CreateHandle();
        _registered = RegisterHotKey(this.Handle, HOTKEY_ID, MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, VK_SPACE);
        if (!_registered)
        {
            _registered = RegisterHotKey(this.Handle, HOTKEY_ID, MOD_CONTROL | MOD_SHIFT, VK_SPACE);
        }
    }

    public bool IsRegistered
    {
        get { return _registered; }
    }

    protected override void SetVisibleCore(bool value)
    {
        if (!this.IsHandleCreated)
        {
            this.CreateHandle();
        }
        base.SetVisibleCore(false);
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == WM_HOTKEY && m.WParam.ToInt32() == HOTKEY_ID)
        {
            if (OnHotkeyPressed != null)
            {
                try { OnHotkeyPressed(); } catch { }
            }
        }
        base.WndProc(ref m);
    }

    protected override void Dispose(bool disposing)
    {
        if (_registered && this.Handle != IntPtr.Zero)
        {
            UnregisterHotKey(this.Handle, HOTKEY_ID);
            _registered = false;
        }
        base.Dispose(disposing);
    }
}
"@

function Open-NovaHudVoiceWake {
    $hudUrl = 'http://127.0.0.1:7860/?autolisten=1'
    $browserCandidates = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
        "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
        "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe"
    )

    foreach ($exe in $browserCandidates) {
        if ($exe -and (Test-Path -LiteralPath $exe)) {
            Start-Process -FilePath $exe -ArgumentList @("--app=$hudUrl", '--window-size=860,600') | Out-Null
            return
        }
    }

    Start-Process $hudUrl | Out-Null
}

$hotkeyForm = $null
try {
    $hotkeyForm = New-Object NovaHotkeyWindow
    if (-not $hotkeyForm.IsRegistered) {
        exit 1
    }
    $hotkeyForm.OnHotkeyPressed = [Action]{ Open-NovaHudVoiceWake }
    [System.Windows.Forms.Application]::Run($hotkeyForm)
}
finally {
    if ($hotkeyForm -ne $null) {
        $hotkeyForm.Dispose()
    }
    try { $mutex.ReleaseMutex() } catch { }
    $mutex.Dispose()
}
