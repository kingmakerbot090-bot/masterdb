# execbot_session.ps1 -- ONE command to run a GUARDED execbot session (RESOLVE mode).
#
# It (1) brings the whole stack up via stack.ps1 (odds_dashboard :8501 + a session-holding
# browser tab + edge_dashboard :8530), then (2) starts the execution bot in RESOLVE mode in
# its own window.
#
# RESOLVE mode is the guarded dry-run: the bot opens an AUTHENTICATED SkyExch page, resolves
# BOTH legs' real ids off live data, and BUILDS the exact requests it WOULD send -- logging
# each as ARB_BUILT so you can eyeball the actual bytes. It PLACES NOTHING and risks NOTHING.
# Real placement needs a separate, deliberate arm step (see the bottom of this script).
#
# After you run this:  open http://localhost:8530 -> pick the LIVE match -> watch the bot window
# (and state\execbot_orders.jsonl) for ARB_BUILT lines when an arb appears.
#
# Pure ASCII on purpose -- Windows PowerShell 5.1 mis-parses UTF-8 files without a BOM.

$ErrorActionPreference = "SilentlyContinue"

$REPO   = Split-Path -Parent $PSScriptRoot        # ...\cricket
$EDGE   = Join-Path $REPO "apps\edge_dashboard"
$STATE  = Join-Path $REPO "state"
$SYS_PY = "C:\Python314\python.exe"

function Proc-Running([string]$needle) {
    # Must be a PYTHON process whose command line mentions the module -- not the powershell
    # process running this query, nor an editor with the file open (the bug shadow_session fixed).
    return [bool](Get-CimInstance Win32_Process |
        Where-Object { $_.Name -match 'python' -and $_.CommandLine -like "*$needle*" })
}

# ---- SAFETY: this launcher is RESOLVE-only. Make sure no stale arm can turn it live. ----
# The bot only goes LIVE with BOTH state\execbot_ARMED AND EXECBOT_LIVE=1. We never set either
# here, and we clear any leftover KILL so the guarded run can actually loop. We do NOT touch a
# pre-existing ARMED file (that is the user's deliberate state) but we DO warn if one is present.
$armed = Join-Path $STATE "execbot_ARMED"
$kill  = Join-Path $STATE "execbot_KILL"
if (Test-Path $kill) { Remove-Item $kill -Force }
if (Test-Path $armed) {
    Write-Host "[execbot_session] NOTE: state\execbot_ARMED exists. This launcher does NOT set"
    Write-Host "                 EXECBOT_LIVE, so the bot still runs in RESOLVE (no-send) mode --"
    Write-Host "                 but delete that file if you did not mean to leave it armed."
}

# ---- 1. bring the stack up (idempotent; starts only what is down) ----
Write-Host "[execbot_session] ensuring stack is up (odds :8501 + session tab + edge :8530)..."
& (Join-Path $PSScriptRoot "stack.ps1")

# ---- 2. execbot in RESOLVE mode, in a VISIBLE window so you can watch it build ----
if (Proc-Running "execbot.run") {
    Write-Host "[execbot_session] execbot already running -- leaving it."
} else {
    Write-Host "[execbot_session] starting execbot in RESOLVE mode. It BUILDS real requests but PLACES NOTHING."
    # EXECBOT_RESOLVE=1 opens the authenticated page + builds both legs; no ARMED file + no
    # EXECBOT_LIVE => resolved_mode() stays DRY-RUN, so _send is never reached.
    Start-Process -FilePath "powershell" -ArgumentList @(
        '-NoExit','-Command',
        "`$env:EXECBOT_RESOLVE='1'; Set-Location '$EDGE'; & '$SYS_PY' -m execbot.run"
    )
}

Write-Host ""
Write-Host "[execbot_session] READY. Now:"
Write-Host "   1. open  http://localhost:8530"
Write-Host "   2. pick the LIVE match from the dropdown"
Write-Host "   3. watch the execbot window -- when an arb appears it logs ARB_BUILT with the exact"
Write-Host "      premium + session payloads it WOULD send. Nothing is placed."
Write-Host ""
Write-Host "   Audit:  state\execbot_orders.jsonl   (tail it:  Get-Content state\execbot_orders.jsonl -Wait -Tail 20)"
Write-Host "   Stop:   close the execbot window, or create  state\execbot_KILL"
Write-Host ""
Write-Host "   --------------------------------------------------------------------------------"
Write-Host "   TO GO LIVE (real money, only after you have eyeballed an ARB_BUILT and trust it):"
Write-Host "     1. close the RESOLVE window"
Write-Host "     2. New-Item -ItemType File state\execbot_ARMED -Force | Out-Null"
Write-Host "     3. in apps\edge_dashboard:   `$env:EXECBOT_LIVE='1'; python -m execbot.run"
Write-Host "   Kill live instantly:  New-Item -ItemType File state\execbot_KILL -Force"
Write-Host "   --------------------------------------------------------------------------------"
