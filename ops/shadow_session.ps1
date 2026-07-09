# shadow_session.ps1 -- ONE command to run a SHADOW-mode arb session.
#
# It (1) brings the whole stack up via stack.ps1 (odds_dashboard :8501 + a session-holding
# browser tab + edge_dashboard :8530), then (2) starts the shadow executor in its own window.
#
# The shadow executor detects arbs exactly as a real auto-bot would, re-confirms them at
# simulated click-time (0.5/1/2/3s), and logs whether each survived -- but it PLACES NOTHING
# and risks NOTHING. It answers: of the arbs we detect, how many are still catchable N sec later.
#
# After you run this:  open http://localhost:8501 (or :8530) -> pick the LIVE match -> walk away.
# The survival data lands in  data\processed\shadow\shadow_orders.jsonl  (+ shadow_stats.json).
#
# Pure ASCII on purpose -- Windows PowerShell 5.1 mis-parses UTF-8 files without a BOM.

$ErrorActionPreference = "SilentlyContinue"

$REPO   = Split-Path -Parent $PSScriptRoot        # ...\cricket
$EDGE   = Join-Path $REPO "apps\edge_dashboard"
$SYS_PY = "C:\Python314\python.exe"
$STAKE  = 500                                     # total capital the shadow would deploy per arb

function Proc-Running([string]$needle) {
    # Must be a PYTHON process whose command line mentions the script -- the same fix stack.ps1
    # already carries. The old predicate matched ANY process containing the needle, including the
    # powershell process running this very query and any editor with the file open. It reported a
    # DEAD shadow_exec as alive, so this script silently declined to start one and the match was
    # collected with no executor running at all.
    return [bool](Get-CimInstance Win32_Process |
        Where-Object { $_.Name -match 'python' -and $_.CommandLine -like "*$needle*" })
}

# ---- 1. bring the stack up (idempotent; starts only what is down) ----
Write-Host "[shadow_session] ensuring stack is up (odds :8501 + session tab + edge :8530)..."
& (Join-Path $PSScriptRoot "stack.ps1")

# ---- 2. shadow executor, in a VISIBLE window so you can watch the survival curve live ----
if (Proc-Running "shadow_exec.py") {
    Write-Host "[shadow_session] shadow_exec already running -- leaving it."
} else {
    Write-Host "[shadow_session] starting shadow_exec (--watch, stake $STAKE). It PLACES NOTHING."
    Start-Process -FilePath $SYS_PY `
        -ArgumentList 'shadow_exec.py','--watch','--stake',"$STAKE" `
        -WorkingDirectory $EDGE
}

Write-Host ""
Write-Host "[shadow_session] READY. Now:"
Write-Host "   1. open  http://localhost:8501   (or http://localhost:8530)"
Write-Host "   2. pick the LIVE match from the dropdown"
Write-Host "   3. walk away -- the shadow window prints a survival summary every 10s"
Write-Host ""
Write-Host "   Data:  data\processed\shadow\shadow_orders.jsonl  (+ shadow_stats.json)"
Write-Host "   Later: 'python shadow_exec.py --report' in apps\edge_dashboard for the survival curve."
Write-Host "   Stop:  close the shadow window. Nothing was ever placed."
